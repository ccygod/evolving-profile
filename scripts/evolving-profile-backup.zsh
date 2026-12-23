#!/bin/zsh
set -euo pipefail

export PATH="${EVOLVING_PROFILE_PG_BIN:-/usr/local/bin}:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"

STATE_ROOT="${EVOLVING_PROFILE_STATE_ROOT:-$HOME/.evolving-profile}"
PY="${EVOLVING_PROFILE_PYTHON:-$STATE_ROOT/runtime/python-3.11/bin/python}"; [[ -x "$PY" ]] || PY="$(command -v python3)"
utc_now() { "$PY" -c 'from datetime import datetime, timezone; print(datetime.now(timezone.utc).isoformat())'; }
PROFILE_ENV="$STATE_ROOT/profiles/evolving-profile-api.env"
BACKUP_ROOT="${EVOLVING_PROFILE_BACKUP_ROOT:-$STATE_ROOT/backups/managed}"
SETTINGS_PATH="$STATE_ROOT/config/backup-settings.json"
KEYCHAIN_SERVICE="evolving-profile-backup-key-v1"
KEYCHAIN_ACCOUNT="$USER"
MODE="${1:-daily}"
DRY_RUN=0
[[ "${2:-}" == "--dry-run" || "$MODE" == "--dry-run" ]] && DRY_RUN=1
[[ "$MODE" == "--dry-run" ]] && MODE="daily"
# catchup = the daily backup, but only when no complete set is younger than CATCHUP_WINDOW_MINUTES. A second schedule
# entry running this mode several hours after the daily slot makes a failed or missed daily run repair itself the same day.
SKIPPED=0; CATCHUP=0; CATCHUP_WINDOW_MINUTES="${EVOLVING_PROFILE_BACKUP_CATCHUP_WINDOW_MINUTES:-1200}"
[[ "$MODE" == "catchup" ]] && { MODE="daily"; CATCHUP=1; }
[[ "$MODE" == "daily" || "$MODE" == "weekly" || "$MODE" == "monthly" || "$MODE" == "interval" ]] || { print -u2 "mode must be daily, catchup, weekly, monthly, or interval"; exit 2; }

RETENTION_DAYS=14
MAX_SETS=14
MIN_SUCCESSFUL_SETS=2
AUTO_CLEANUP=1
INTERVAL_DAYS=1
INCLUDE_DATABASE=1
INCLUDE_CONFIG=1  # Compatibility setting: data sidecars only; never programs/configuration.
INCLUDE_CAPTURE=1
VERIFY_CHECKSUM=1
SIDECAR_FORMAT=tar  # tar = classic encrypted tar.gz; cas = deduplicated content-addressed store (settings: local.sidecar_format)
if [[ -r "$SETTINGS_PATH" ]]; then
  BACKUP_ROOT="$(jq -r '.local.root // empty' "$SETTINGS_PATH")"
  RETENTION_DAYS="$(jq -r '.local.retention_days // 14' "$SETTINGS_PATH")"
  MAX_SETS="$(jq -r '.local.max_sets // 14' "$SETTINGS_PATH")"
  MIN_SUCCESSFUL_SETS="$(jq -r '.local.min_successful_sets // 2' "$SETTINGS_PATH")"
  AUTO_CLEANUP="$(jq -r 'if .local.auto_cleanup == false then 0 else 1 end' "$SETTINGS_PATH")"
  INTERVAL_DAYS="$(jq -r '.schedule.interval_days // 1' "$SETTINGS_PATH")"
  INCLUDE_DATABASE="$(jq -r 'if .local.database == false then 0 else 1 end' "$SETTINGS_PATH")"
  INCLUDE_CONFIG="$(jq -r 'if .local.config == false then 0 else 1 end' "$SETTINGS_PATH")"
  INCLUDE_CAPTURE="$(jq -r 'if .local.capture == false then 0 else 1 end' "$SETTINGS_PATH")"
  VERIFY_CHECKSUM="$(jq -r 'if .local.verify_checksum == false then 0 else 1 end' "$SETTINGS_PATH")"
  SIDECAR_FORMAT="$(jq -r '.local.sidecar_format // "tar"' "$SETTINGS_PATH")"
  [[ -n "$BACKUP_ROOT" ]] || BACKUP_ROOT="$STATE_ROOT/backups/managed"
fi

[[ -r "$PROFILE_ENV" ]] || { print -u2 "Evolving Profile profile missing"; exit 1; }
set -a
source "$PROFILE_ENV"
set +a

db_url="${EVOLVING_PROFILE_API_DATABASE_URL:?database URL missing}"
timestamp=$(date '+%Y%m%d-%H%M%S')
target="$BACKUP_ROOT/${MODE}"
[[ "$MODE" == "interval" ]] && target="$BACKUP_ROOT/daily"
lock_dir="$STATE_ROOT/codex/state/backup-$MODE.lock"
mkdir -p "$target" "${lock_dir:h}"
chmod 700 "$BACKUP_ROOT" "$target"
if ! mkdir "$lock_dir" 2>/dev/null; then
  # After a power cut or kill -9 the lock stays behind; without this every later run would stop here for good.
  lock_owner=$(cat "$lock_dir/pid" 2>/dev/null || true)
  if [[ -n "$lock_owner" ]] && ! ps -p "$lock_owner" -o command= 2>/dev/null | grep -q 'evolving-profile-backup'; then
    print -u2 "taking over the lock of backup process $lock_owner, which is gone"
  elif [[ -z "$lock_owner" ]] && find "$lock_dir" -maxdepth 0 -mmin +360 -print | grep -q .; then
    print -u2 "taking over a backup lock without an owner"
  else
    print -r -- '{"status":"already-running"}'; exit 0
  fi
fi
print -r -- $$ > "$lock_dir/pid"
key_file=""
skipped_parts=()  # steps that failed without failing the backup; they go into its receipt
cleanup() {
  [[ -z "$key_file" ]] || rm -f "$key_file"
  for scratch in "${db_partial:-}" "${capture_partial:-}" "${capture_compressed:-}" "${capture_restore:-}" "${capture_check:-}" "${config_archive:-}" "${restored:-}"; do
    [[ -z "$scratch" ]] || rm -f "$scratch"
  done
  [[ -z "${core_stage:-}" ]] || rm -rf "$core_stage"
  rm -f "$lock_dir/pid"; rmdir "$lock_dir" 2>/dev/null || true
}
backup_receipt() {
  local code=$?
  if (( ! DRY_RUN && ! SKIPPED )); then
    local state="completed" reason="backup_ok" detail="本地备份完成"
    if (( ${#skipped_parts} )); then reason="backup_ok_with_skips"; detail="本地备份完成，但跳过了：${(j:、:)skipped_parts}"; fi
    if (( code != 0 )); then state="failed"; reason="backup_exit_$code"; detail="备份流程退出码 $code，详情请核对备份任务日志"; fi
    jq -cn --arg at "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" --arg status "$state" --arg code "$reason" --arg detail "$detail" --arg skipped "${(j:,:)skipped_parts}" \
      '{at:$at,status:$status,code:$code,detail:$detail} + (if $skipped == "" then {} else {skipped:($skipped|split(","))} end)' >> "$STATE_ROOT/logs/backup-run-receipts.jsonl" 2>/dev/null || true
  fi
  cleanup
}
trap backup_receipt EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if (( DRY_RUN )); then
  # Do not expose credentials embedded in a database URL through launchd logs.
  jq -n --arg mode "$MODE" --arg target "$target" --argjson database "$INCLUDE_DATABASE" --argjson config "$INCLUDE_CONFIG" --argjson capture "$INCLUDE_CAPTURE" --argjson checksum "$VERIFY_CHECKSUM" '{status:"dry-run",mode:$mode,target:$target,backup_scope:"data_only",content_kind:"data_only_sidecars",artifacts:{database:($database==1),config:($config==1),data_sidecars:($config==1),capture:($capture==1),verify_checksum:($checksum==1)}}'
  exit 0
fi

if (( CATCHUP )); then
  latest_complete=$(find "$target" -maxdepth 1 -type f -name 'evolving-profile-complete-*.ok' -print | sort -r | head -1)
  if [[ -n "$latest_complete" ]] && find "$latest_complete" -mmin "-$CATCHUP_WINDOW_MINUTES" -print | grep -q .; then
    jq -n --arg target "$target" '{status:"not_due",reason:"a complete set is recent",target:$target}'
    SKIPPED=1  # a skipped run is not a backup: no receipt, so the health check keeps measuring the real last set
    exit 0
  fi
fi

if [[ "$MODE" == "interval" ]] && (( INTERVAL_DAYS > 1 )); then
  latest_complete=$(find "$target" -maxdepth 1 -type f -name 'SHA256SUMS-*' -print | sort -r | head -1)
  if [[ -n "$latest_complete" ]] && find "$latest_complete" -mmin "-$((INTERVAL_DAYS * 1440))" -print | grep -q .; then
    jq -n --arg target "$target" --argjson interval_days "$INTERVAL_DAYS" '{status:"not_due",target:$target,interval_days:$interval_days}'
    exit 0
  fi
fi

key_status=0
security find-generic-password -a "$KEYCHAIN_ACCOUNT" -s "$KEYCHAIN_SERVICE" -w >/dev/null 2>&1 || key_status=$?
if (( key_status == 44 )); then
  # 44 = no such item. Existing encrypted sets were made with a key that is now gone: a new one would hide that.
  if [[ -n "$(find "$target" -maxdepth 1 -type f -name 'evolving-profile-*.enc' -print -quit)" ]]; then
    print -u2 -- "backup key is missing from the keychain but encrypted backups exist; restore the key first"
    exit 1
  fi
  # No -U: never overwrite a key.
  security add-generic-password -a "$KEYCHAIN_ACCOUNT" -s "$KEYCHAIN_SERVICE" -w "$(openssl rand -base64 48)" >/dev/null
elif (( key_status != 0 )); then
  # A locked keychain or a refused read says nothing about the key: stop, do not replace it.
  print -u2 -- "backup key could not be read (security exit $key_status); nothing was changed"
  exit 1
fi
key_file=$(mktemp "${TMPDIR:-/tmp}/evolving-profile-backup-key.XXXXXX")
chmod 600 "$key_file"
security find-generic-password -a "$KEYCHAIN_ACCOUNT" -s "$KEYCHAIN_SERVICE" -w > "$key_file"

db_partial="$target/evolving-profile-db-${timestamp}.partial.dump"
db_final="$target/evolving-profile-db-${timestamp}.dump"
config_archive="$target/evolving-profile-config-${timestamp}.tar.gz"
cas_set="$target/evolving-profile-config-${timestamp}.cas-set.enc"
data_report="$target/evolving-profile-config-${timestamp}.data-manifest.json"
db_started_at=""; db_finished_at=""; db_sha256=""; capture_started_at=""; capture_finished_at=""
capture_db="$STATE_ROOT/memory-os/capture/capture.sqlite3"
capture_partial="$target/evolving-profile-capture-${timestamp}.partial.sqlite"
capture_compressed="$target/evolving-profile-capture-${timestamp}.sqlite.gz"
capture_encrypted="$target/evolving-profile-capture-${timestamp}.sqlite.gz.enc"
core_stage=""
if (( INCLUDE_CONFIG )); then
  # Knowledge repos -> git bundles under knowledge-plane/bundles (collected by the sidecar step); never fails the backup.
  "$PY" "$STATE_ROOT/bin/backup-kb-bundles.py" --state-root "$STATE_ROOT" >/dev/null || { print -u2 "kb bundles skipped"; skipped_parts+=(kb_bundles); }
  # Queue/cursor state must precede the PostgreSQL snapshot. Later capture
  # delivery markers are reconciled against this baseline during restore.
  core_stage=$(mktemp -d "$target/.data-core-${timestamp}.XXXXXX")
  "$PY" "$STATE_ROOT/bin/backup-data-sidecars.py" \
    --state-root "$STATE_ROOT" --freeze-core "$core_stage" >/dev/null
fi
if [[ -z "$core_stage" ]]; then
  core_stage=$(mktemp -d "$target/.data-core-${timestamp}.XXXXXX")
fi
pg_report="$core_stage/pg-component.json"
pg_locators="$core_stage/pg-source-dependencies.json"
if (( INCLUDE_DATABASE )); then
  # Keep one read-only exported snapshot open until pg_dump finishes. Export
  # only structured source locators from that exact snapshot, not document text.
  "$PY" "$STATE_ROOT/bin/backup-data-sidecars.py" \
    --postgres-dump "$db_partial" --pg-source-locators "$pg_locators" > "$pg_report"
  db_started_at=$(jq -r '.started_at' "$pg_report")
  db_finished_at=$(jq -r '.finished_at' "$pg_report")
  db_sha256=$(jq -r '.artifact_sha256' "$pg_report")
  (( ! VERIFY_CHECKSUM )) || pg_restore --list "$db_partial" >/dev/null
  mv "$db_partial" "$db_final"
else
  print -r -- '{"included":false}' > "$pg_report"
fi

# SQLite's online backup API produces a consistent copy even when Hooks append
# new evidence. The compressed encrypted snapshot is intentionally separate
# from the configuration tar so it can be restored and integrity-checked alone.
if (( INCLUDE_CAPTURE )) && [[ -f "$capture_db" ]]; then
  capture_started_at=$(utc_now)
  sqlite3 "$capture_db" ".backup '$capture_partial'"
  [[ "$(sqlite3 "$capture_partial" 'PRAGMA integrity_check;')" == "ok" ]]
  capture_finished_at=$(utc_now)
  gzip -c "$capture_partial" > "$capture_compressed"
  openssl enc -aes-256-cbc -salt -pbkdf2 -iter 600000 -md sha256 -in "$capture_compressed" -out "$capture_encrypted" -pass "file:$key_file"
  capture_restore=$(mktemp "${TMPDIR:-/tmp}/evolving-profile-capture-restore.XXXXXX.gz")
  openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 -md sha256 -in "$capture_encrypted" -out "$capture_restore" -pass "file:$key_file"
  capture_check=$(mktemp "${TMPDIR:-/tmp}/evolving-profile-capture-check.XXXXXX.sqlite")
  gzip -dc "$capture_restore" > "$capture_check"
  [[ "$(sqlite3 "$capture_check" 'PRAGMA integrity_check;')" == "ok" ]]
  rm -f "$capture_compressed" "$capture_restore" "$capture_check"
fi

# The legacy config lane now contains only explicit allowlisted EP DATA.
# Its filename remains compatible with cloud upload and retention tooling.
if (( INCLUDE_CONFIG )); then
  sidecar_output="$config_archive"
  sidecar_args=(--state-root "$STATE_ROOT" --home-root "$HOME" --report "$data_report" --core-snapshot "$core_stage")
  if [[ "$SIDECAR_FORMAT" == "cas" ]]; then
    sidecar_output="$cas_set"
    sidecar_args+=(--cas-root "$BACKUP_ROOT/cas" --cas-key-file "$key_file")
  fi
  sidecar_args+=(--output "$sidecar_output")
  [[ ! -f "$capture_partial" ]] || sidecar_args+=(--capture-snapshot "$capture_partial")
  if [[ -f "$pg_locators" ]]; then
    [[ "$(shasum -a 256 "$pg_locators" | awk '{print $1}')" == "$(jq -r '.source_dependency_sha256' "$pg_report")" ]]
    sidecar_args+=(--pg-source-locators "$pg_locators")
  fi
  "$PY" "$STATE_ROOT/bin/backup-data-sidecars.py" "${sidecar_args[@]}" >/dev/null
  metadata_tmp=$(mktemp "$target/.data-manifest.XXXXXX")
  jq --arg stamp "$timestamp" --arg db_start "$db_started_at" --arg db_end "$db_finished_at" \
    --arg capture_start "$capture_started_at" --arg capture_end "$capture_finished_at" --arg db_sha "$db_sha256" --slurpfile pg "$pg_report" \
    '. + {backup_set_stamp:$stamp, component_snapshots:{postgresql:($pg[0] + {generation_kind:"pg_export_snapshot_and_artifact_sha256"}),capture:{started_at:$capture_start,finished_at:$capture_end,method:"sqlite_online_backup",generation_kind:"snapshot_sha256",snapshot_sha256:.capture_snapshot_sha256}},cross_component_atomic_snapshot:false,restore_replay_baseline_required:true}' \
    "$data_report" > "$metadata_tmp"
  chmod 600 "$metadata_tmp"; mv "$metadata_tmp" "$data_report"
fi
rm -f "$capture_partial"

encrypted="$target/evolving-profile-config-${timestamp}.tar.gz.enc"
[[ "$SIDECAR_FORMAT" != "cas" ]] || encrypted="$cas_set"
if (( INCLUDE_CONFIG )) && [[ "$SIDECAR_FORMAT" != "cas" ]]; then
  openssl enc -aes-256-cbc -salt -pbkdf2 -iter 600000 -md sha256 -in "$config_archive" -out "$encrypted" -pass "file:$key_file"
  if (( VERIFY_CHECKSUM )); then
    restored=$(mktemp "${TMPDIR:-/tmp}/evolving-profile-restore-verify.XXXXXX")
    openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 -md sha256 -in "$encrypted" -out "$restored" -pass "file:$key_file"
    cmp -s "$config_archive" "$restored"
    rm -f "$restored"
  fi
  rm -f "$config_archive"
fi
# Launchers, env files, switches, host hooks and unpushed commits: excluded from the data sidecars, and nothing can
# rebuild them after a disk loss. Contains secrets, so the plaintext only ever goes through a pipe.
kit_encrypted="$target/evolving-profile-config-${timestamp}.rebuild-kit.enc"
if [[ -r "$STATE_ROOT/bin/ep-rebuild-kit.py" ]]; then
  if ! "$PY" "$STATE_ROOT/bin/ep-rebuild-kit.py" --output - \
      | openssl enc -aes-256-cbc -salt -pbkdf2 -iter 600000 -md sha256 -out "$kit_encrypted" -pass "file:$key_file"; then
    rm -f "$kit_encrypted"; print -u2 "rebuild kit skipped"; skipped_parts+=(rebuild_kit)
  fi
fi
backup_outputs=()
[[ ! -f "$kit_encrypted" ]] || backup_outputs+=("$kit_encrypted")
(( ! INCLUDE_DATABASE )) || backup_outputs+=("$db_final")
(( ! INCLUDE_CONFIG )) || backup_outputs+=("$encrypted" "$data_report")
[[ -f "$capture_encrypted" ]] && backup_outputs+=("$capture_encrypted")
(( ${#backup_outputs} )) || { print -u2 "selected backup artifacts produced no files"; exit 1; }
if (( VERIFY_CHECKSUM )); then
  chmod 600 "${backup_outputs[@]}"
  (cd "$target" && shasum -a 256 ${backup_outputs:t} > "SHA256SUMS-${timestamp}")
else
  chmod 600 "${backup_outputs[@]}"
fi
printf '%s\n' "backup_set_complete $timestamp" > "$target/evolving-profile-complete-${timestamp}.ok"
chmod 600 "$target/evolving-profile-complete-${timestamp}.ok"

if (( AUTO_CLEANUP )); then
  "$PY" "$STATE_ROOT/bin/backup-retention.py" "$target" \
    --days "$RETENTION_DAYS" --max-sets "$MAX_SETS" --min-successful "$MIN_SUCCESSFUL_SETS"
  if [[ "$SIDECAR_FORMAT" == "cas" ]]; then
    # Drop chunks no retained set references. Refuses (deletes nothing) if any retained set cannot be read.
    "$PY" "$STATE_ROOT/bin/ep_cas.py" gc \
      --cas-root "$BACKUP_ROOT/cas" --key-file "$key_file" --sets-dir "$target" >> "$STATE_ROOT/logs/backup-cas-gc.jsonl" || { print -u2 "cas gc skipped (nothing deleted)"; skipped_parts+=(cas_gc); }
  fi
fi
if [[ -r "$SETTINGS_PATH" ]] && [[ "$(jq -r '.cloud.enabled // false' "$SETTINGS_PATH")" == "true" ]]; then
  # Local backup success and remote upload are separate outcomes. Never treat a
  # local WPS cache write as a successful cloud backup or fail the local backup.
  cloud_receipt="$STATE_ROOT/backups/cloud-outbox-latest.json"
  cloud_tmp=$(mktemp "$STATE_ROOT/backups/.cloud-outbox-receipt.XXXXXX")
  if /bin/zsh "$STATE_ROOT/bin/evolving-profile-cloud-backup.zsh" > "$cloud_tmp"; then
    mv "$cloud_tmp" "$cloud_receipt"
  else
    rm -f "$cloud_tmp"
    skipped_parts+=(cloud_copy)
    jq -n --arg at "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" '{status:"preparation_failed",at:$at,cloud_readback:"pending"}' > "$cloud_receipt"
  fi
fi
# A second physical disk, when config/backup-second-disk.json names one. A disconnected disk (exit 3) is not a failed
# backup; the health check reports the copy once it is too old.
if [[ -r "$STATE_ROOT/bin/backup-second-disk.py" ]]; then
  second_code=0
  "$PY" "$STATE_ROOT/bin/backup-second-disk.py" --state-root "$STATE_ROOT" >> "$STATE_ROOT/logs/backup-second-disk.jsonl" || second_code=$?
  (( second_code == 0 || second_code == 3 )) || { print -u2 "second disk copy failed"; skipped_parts+=(second_disk); }
fi
jq -n --arg mode "$MODE" --arg db "$db_final" --arg encrypted "$encrypted" --arg capture "$capture_encrypted" '{status:"completed",mode:$mode,database_backup:$db,encrypted_config_backup:$encrypted,encrypted_data_sidecars_backup:$encrypted,backup_scope:"data_only",content_kind:"data_only_sidecars",capture_backup:($capture|select(length>0)),encryption:"AES-256-CBC+PBKDF2-SHA256(iter=600000)",model_called:false}'
