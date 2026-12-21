# Deployment: from source to a connected host

[简体中文](DEPLOYMENT-中文.md) · [Host-specific setup](HOST-SETUP.md) · [Agent requests](AGENT-SETUP.md)

This guide targets a new **local macOS installation**. Linux needs platform
prerequisites checked; native Windows and cloud-host access are not certified.
The product version is read from [VERSION](../VERSION), which is `7.0.0` in this
checkout. The actual state of each release stage (branch, PR, tag, GitHub Release) is
what the [release ledger](RELEASE-LEDGER.md) says; the old `v5.1.x` tags are historical
baselines only. No private Bank, provider account, transcript or model weights are bundled.

Use the source at the same commit as this document, or a named verified archive (the historical 5.1.4 candidate steps are in [candidate setup](CANDIDATE-SETUP.md)); read VERSION
and the release manifest before starting. Do not silently substitute the older tag.
After setup, the Agent also needs [daily operating guidance](AGENT-USAGE.md).
After verifying the actual running candidate directory, complete the explicit
[runtime version projection](CANDIDATE-SETUP.md#project-verified-version-metadata-into-the-selected-runtime);
build-only setup does not overwrite an existing installation's release metadata.

## Choose the level you need

| Level | What is running | What it does not establish |
| --- | --- | --- |
| A: API + Console | Database-backed memory API and browser UI | Host tools, automatic capture or preferences |
| B: explicit MCP tools | A + Controller + host MCP registration | Prompt hooks or background extraction |
| C: automatic lifecycle | B + reviewed hooks + configured workers | Every turn benefiting, all historical sources covered |

Start with A, then B. Enable C only after a fresh natural task proves the host's
event format, source identity, write policy and receipts. Claude Code CLI, the
desktop **Code** tab and ordinary Claude Desktop **Chat/Cowork** are different surfaces.
**Claude Desktop is not Claude Code; do not copy one product's settings into the other.**
One-command **build** is available; one-command complete host onboarding is not.

## 1. Requirements and download

Install Git, Python3.11+, `uv`, Node20.9+ and npm through their official channels.
Prepare PostgreSQL with pgvector and your own chat/embedding services. A coding
subscription's chat key may not support embeddings. CPU/local models require
their own dependencies, memory and load tests; they are not downloaded here.

```bash
cd /path/to/extracted-evolving-profile
./scripts/install-ep51.sh --mode local --no-launch
```

The script installs base dependencies, builds the SDK before Console, and
creates `.env` only if absent. It does not install system prerequisites, create a
database, start services, register hosts or enable RAG/JEV/cloud. `--dry-run`
previews without writes; `--skip-deps` is not for a fresh install. The script name
tracks the 5.1 line; read VERSION for the patch. See [upgrade/rollback](LOCAL-SETUP.md).

## 2. Set credentials locally and choose one Bank

Edit the generated `.env` in a local editor, never in public chat or Git:

| Setting | Meaning |
| --- | --- |
| `EVOLVING_PROFILE_API_DATABASE_URL` | Your PostgreSQL/pgvector URL |
| `EVOLVING_PROFILE_API_LLM_PROVIDER`, `_MODEL`, `_BASE_URL`, `_API_KEY` | Backend extraction/chat provider; not the host's own account |
| `EVOLVING_PROFILE_API_EMBEDDINGS_PROVIDER` and matching provider fields | A separately verified embedding route |
| `EVOLVING_PROFILE_API_RERANKER_PROVIDER=rrf` | Rank fusion without downloading a learned reranker; not a cross-encoder |
| `EP_BANK_ID=personal-memory` | Installation convention, not a universal environment override |

Use [API configuration](../api/README.md) for provider-specific fields and database
extras. The embedded route requires `uv sync --project api --extra embedded-db`
and an explicitly configured database URL, not just a blank PostgreSQL setting.
Do not install every ML extra by default.

**For the copyable route use `personal-memory`.** Create/select that Bank in the
Console after API startup. This release's stdio adapter still has a fixed Bank
constant; changing `EP_BANK_ID` or the UI selector alone does not rebind it.
Custom-Bank deployments must align adapter, access policy, Guidance config,
workers and Console and verify actual receipt Bank IDs. Do not claim an arbitrary
Bank is selected because an environment label changed.

Keep secrets out of registration commands. A masked key in the UI is not proof
the API loaded it. Existing installations must preserve their own state/config;
the examples below are for a new installation only.

## 3. Prepare Controller and Guidance configuration

The minimal public Controller inputs are
[`install-controller-contract.example.json`](../config/install-controller-contract.example.json)
and [`install-access-policy.example.json`](../config/install-access-policy.example.json).
They enable ordinary governed routing without the optional experimental memory-OS
or an author's old fast-recall snapshot. They contain no personal data.

For first use, create the empty Guidance registry configuration with an absolute
path. Run from the checkout; this refuses to replace an existing configuration:

```bash
python3 - <<'PY'
import json
from pathlib import Path
root = Path.home() / '.evolving-profile/guidance-v1'
root.mkdir(parents=True, exist_ok=True)
config = root / 'guidance-v1.json'
with config.open('x', encoding='utf-8') as stream:
    json.dump({'registry': str(root / 'guidance.sqlite3'),
               'bank_id': 'personal-memory'}, stream, indent=2)
PY
```

If it reports `FileExistsError`, inspect/reuse the existing configuration; do
not delete it or overwrite its Bank. An empty registry is normal: the user's
preferences have not been extracted yet. Copying the author's preferences is not
an installation step. Replace `.env`'s relative Guidance paths with your absolute
checkout `/guidance` and the configuration above if those fields are used by
workers. MCP commands below pass absolute overrides independently.

## 4. Start backend and web UI

Use three separate terminals, each at the checkout root. The terminals own these
foreground processes; closing them stops their services. Do not run a second
copy if a port is already occupied. Inspect the listener, choose free ports and
change every related URL rather than terminating unrelated processes.

**Terminal1 — API:**

```bash
uv run --project api --env-file .env evolving-profile-api --host 127.0.0.1 --port 8888 --workers 1
```

**Terminal2 — QueryController:**

```bash
HAM_OS_STATE_ROOT="$HOME/.evolving-profile/memory-os" \
uv run --project api --env-file .env python controller/controller.py \
  --host 127.0.0.1 --port 12079 --upstream http://127.0.0.1:8888 \
  --contract config/install-controller-contract.example.json \
  --policy config/install-access-policy.example.json
```

The Controller forwards the existing API and adds governed query routes. It is
not a second memory database. Your private, reviewed Controller configuration
can replace the two example paths after testing; never overwrite an existing
contract with the minimal example to silence a failure.

**Terminal3 — production Console:**

```bash
EVOLVING_PROFILE_RECOVERY_SCRIPT="$(pwd -P)/host-adapter/memory_recovery.py" \
EVOLVING_PROFILE_PYTHON="$(pwd -P)/api/.venv/bin/python" \
node --env-file=.env console/bin/cli.js --hostname 127.0.0.1 --port 9999 --api-url http://127.0.0.1:8888
```

Open [English UI](http://127.0.0.1:9999/en) or
[简体中文 UI](http://127.0.0.1:9999/zh-CN). On macOS, `open
http://127.0.0.1:9999/en` opens the browser; on Linux use the desktop's browser
opener. Browser access, API health and model validity are separate checks:

```bash
curl --fail http://127.0.0.1:8888/health
curl --fail http://127.0.0.1:12079/v1/status
```

Only after both respond, continue to [host registration](HOST-SETUP.md).
An API `/mcp` endpoint is not the same as the EP Controller's stdio tools.
Bind to loopback. Do not publish ports or disable host permissions to make setup work.

The two Console environment prefixes bind the web recovery runner to this
checkout's actual interpreter/script. Without them a fresh production standalone
may not resolve those paths. They do not authorize jobs or make every legacy
managed-service control portable to a manual installation.

## 5. Configuration recommendations in the web UI

Select your Bank → **Memory bank configuration**. Labels follow the UI language;
recommended choices are not a claim that every control applies to every startup mode.

| Area | Start here | Verify before relying on it |
| --- | --- | --- |
| Providers | One working primary, then an independently tested fallback | Backend's effective model/base URL and masked credential state after save/reload |
| User / agent memory | Retain intended modules; turn off only what you do not use | `record`, `retrieve` and `inject` are distinct; switch-on does not start a missing worker |
| Retrieval relevance | Start with the configured weak-related/background-friendly policy | Entirely unrelated content stays excluded; weak candidates are not facts |
| Embedding / rerank models | Verify online embedding first, or test a local model's actual load | Same model/dimensions as the active index; change requires rebuild, not silent reuse |
| Scenario summaries | Keep layered navigation; bounded source readback when insufficient | Published source revision, scope and coverage; no all-history processing by default |
| External RAG | Off until a specific folder/collection is needed | Index state, model binding and source isolation; read-only source selection is not EP fact import |
| JEV | Off initially; optional assist after a successful connection test | Selected stages actually produce judgments; rule fallback on errors; risk gate stays separately opt-in |
| Backups | Local first, choose retention and inspect restore evidence | A scheduled task is not a verified backup; cloud remains opt-in |

**Configuration ownership matters.** The manual API command reads the checkout
`.env`. Console's managed Provider profile normally targets
`~/.evolving-profile/profiles/evolving-profile-api.env`; they are not automatically
the same file. Saving in the web UI must not be called “applied” until the process
uses that intended effective profile and has been reloaded through its supported
apply flow. For a manual install, explicitly update the owned local `.env` and
restart only its API after a backup, or configure and verify the supported managed
profile path. Never copy displayed mask characters into a real key.

State files and managed service controls are operator-local. An alternate
`EVOLVING_PROFILE_STATE_ROOT` is a separate installation, not permission to
control the default installation's daemons. Several host readers remain home-
scoped, so changing that variable alone does not create full multi-instance isolation.

### Cloud backup is deliberately opt-in

A fresh install creates a local backup policy with `cloud.enabled: false`. That is
intentional: EP must not upload private memories to an unknown destination, no provider
credential or bucket is bundled, and a local encrypted artifact should be verified first.
The built-in backup worker creates encrypted local configuration/capture artifacts and
checksum manifests; a cloud toggle or a scheduled job is not proof that an upload or
restore is complete.

If you need an external mirror, use a private provider/bucket and an operator-owned
encrypted sync job after the local job succeeds. Then verify all of the following separately:

1. the effective `~/.evolving-profile/config/backup-settings.json` has the intended
   schedule, retention and cloud policy;
2. the local receipt in `~/.evolving-profile/logs/backup-run-receipts.jsonl` is `completed`;
3. the remote object exists with the expected size and SHA-256/checksum;
4. a fresh download can be decrypted and restored into a disposable database/state root.

Keep cloud disabled when no destination, credential, encryption key and restore test are
ready. “Planned”, “uploaded”, “checksum verified” and “restore rehearsed” are different
states; report the weakest observed state. On macOS, install the local scheduler only after
configuration and run a dry run first:

```bash
./scripts/install-backup-macos.sh
launchctl print "gui/$(id -u)/com.evolving-profile.backup"
"$HOME/.evolving-profile/bin/evolving-profile-backup.zsh" daily --dry-run
```

The installed schedule runs the script in `catchup` mode at 03:25, 11:25 and 19:25: the first slot makes the daily backup, the later slots exit with `{"status":"not_due"}` (and write no receipt) while a complete set younger than 20 hours exists (`EVOLVING_PROFILE_BACKUP_CATCHUP_WINDOW_MINUTES`, default 1200), so a failed or missed run repairs itself the same day. The health watch reports a failed last run as critical until a later run succeeds.

**Flow layout:** use the chain page's gear → Save layout. Geometry is shared in
this installation's `config/topology-layout.json` under its state root; the badge
shows the shared revision. Browser origins/ports do not own separate saved
geometry anymore. Existing v7 browser settings are preserved as an explicit
unsaved recovery draft; loading a draft does not publish it. A conflicting tab
cannot overwrite newer settings. Text overrides are separated by language.
If a save lock survives a process crash, the UI reports busy rather than breaks
another writer's lock: verify the owning process has exited before operator
recovery, and preserve the current file and `.previous`. Do not delete state to
make the diagram look green. A different state root is a different installation,
not a shared layout server across unrelated machines.

## 6. Automatic capture, extraction and optional workers

MCP explicit reads work separately from automation. [Host setup](HOST-SETUP.md)
describes reviewed Codex hooks and the limits of Claude lifecycle reuse.
After capture is verified, the retention dispatcher consumes its queue:

```bash
uv run --project api --env-file .env python host-adapter/retention_worker.py --once
```

This entry runs **one dispatch cycle**, even without `--once`; it is not a
permanent daemon. Configure a scheduler only for this installation, preserve
failures/quarantine and inspect completed operation receipts. It reads the
operator's `~/.evolving-profile/codex.json`; do not assume a Bank UI switch or
`EP_BANK_ID` supplies its API connection and queue configuration.

Codex raw-session discovery can be inspected without model extraction:

```bash
uv run --project api --env-file .env python host-adapter/context-incremental-worker.py --status
```

For a deliberately selected recent Codex session, first run `--discover-only`
with `--session-root`, `--session-id` and `--bank-id`; review its source scope.
Only then opt into `--process --max-jobs 1 --provider-env /absolute/local/provider.env`
with the same scope. `--process` can use provider tokens. Do not point the Codex
scanner at a Claude transcript tree and assume its source format is supported.

Other workers have separate ownership and are not started by the installer.
Run the following only from the checkout and only for the capabilities you chose:

| Entry | Inputs / behavior |
| --- | --- |
| Guidance | Home `guidance-v1/guidance-v1.json`, source API, selected Bank and `EVOLVING_PROFILE_PROFILE_ENV` file; one cycle can process **all changed observations**, not a scoped `--limit` batch |
| Topic catalog | Database URL from `.env`, explicit Bank and output SQLite path; `--limit 500` bounds fetched inventory, not all-history semantic completion |
| Status server | Checkout runtime root, API8888, Controller12079; serves12098, not9998 |
| Recovery | Existing selected persisted job; no global retry/reset implied |

**Guidance (only an empty/new Bank or explicitly authorized changed-observation processing):**

```bash
EVOLVING_PROFILE_PROFILE_ENV="$(pwd -P)/.env" \
EVOLVING_PROFILE_SOURCE_API_URL=http://127.0.0.1:8888 \
EVOLVING_PROFILE_BANK_ID=personal-memory \
uv run --project api --env-file .env python guidance/guidance_worker.py
```

That script reads the profile file itself; loading shell variables alone is not
enough. Its legacy profile parser expects plain `KEY=value` fields; do not use
shell expressions or `export` lines. It may call the configured model and rebuild
derived mental models. Do not run it across a large existing Bank as a startup probe.

**Topic directory, after database access is configured:**

```bash
uv run --project api --env-file .env python guidance/topic_catalog_worker.py \
  --bank-id personal-memory --limit 500 --output "$HOME/.evolving-profile/catalog/topics.sqlite3"
```

**Status server, in another owned terminal:**

```bash
EVOLVING_PROFILE_RUNTIME_ROOT="$(pwd -P)" \
EVOLVING_PROFILE_API_URL=http://127.0.0.1:8888 \
EVOLVING_PROFILE_CONTROLLER_URL=http://127.0.0.1:12079 \
EVOLVING_PROFILE_STATUS_PORT=12098 \
uv run --project api --env-file .env python status/evolving_profile_status_server.py
```

Before starting Console, set `EVOLVING_PROFILE_STATUS_API_URL=http://127.0.0.1:12098`
in its owned `.env`; some legacy routes otherwise default to9998. Restart only
that Console to reload environment. Use `/v1/status` on the Controller, not an
invented status-server `/health` path. Missing panel evidence remains unknown.

For recovery prefer the web **Supplement and extract** flow: inspect a bounded
plan and its actual job ID. An existing approved job can be resumed with
`uv run --project api --env-file .env python host-adapter/memory_recovery.py --run-job REAL_JOB_UUID`.
Replace that token with the persisted UUID; do not run it as a startup check or
requeue completed work under a new ID. Model/side effects depend on that job.

Validate each owned cycle before scheduling. Missing optional-service panels
must remain unavailable/unknown, not be reported as healthy.
The macOS plist files are templates: render all `__EP_HOME__` paths and remove
the sample historical start date in favor of your explicitly chosen new-install
date. Do not bootstrap the templates unchanged or re-extract all old history.

## 7. Acceptance and troubleshooting

For each host record **passed / failed / unavailable / not tested** separately:

1. API health, database and a real configured model route.
2. Console in the chosen language; a new Bank may legitimately be empty.
3. Controller status with the intended upstream.
4. Host-native MCP listing and a real task's tool call, not just config presence.
5. Candidate/returned body, original-source readback and delivery as separate facts.
6. A permitted natural task's capture → queue → completed extraction → visible
   memory, if automatic recording was enabled. Never seed production with tests.
7. Chain page binding to that task; unknown answer adoption stays unknown.

If no tool appears, check absolute executable paths, environment and duplicate
server names before restarting the host. If tools appear but return empty,
check Bank, source coverage, module switches and relevance rather than treating
it as a transport failure. If a UI save does not affect the API, check the profile
ownership described above. Empty process categories need real qualifying source
evidence; they are not filled with synthetic successes.

Read [dependency risks](DEPENDENCY-RISKS.md) and [release ledger](RELEASE-LEDGER.md).
No procedure here moves old tags or certifies every host/platform/history.

### If this leaves the laptop

The supplied path is a loopback-first local deployment. For a shared or always-on
installation, keep API, Controller and Console bound to `127.0.0.1`, put an authenticated
HTTPS reverse proxy in front of only the routes you intend to expose, and do not publish
PostgreSQL or the Controller admin surface. Run each process under one explicit owner
(`launchd` on macOS or an operator-owned `systemd` unit on Linux), send stdout/stderr to
owned log files, configure rotation, and record the loaded checkout, `VERSION`, effective
`.env`/profile and database migration state. A proxy being reachable is not a health or
model check: retain the API `/health`, Controller `/v1/status`, Console page, host receipt
and backup evidence as separate checks.

For an upgrade, quiesce writers, export the database and encrypted state, record the
current commit and runtime metadata, install/build the new checkout, run preflight and
health checks, then resume one host at a time. If a check fails, stop the new writers,
keep any new operation IDs, restore only the matching source/config/database backup in a
disposable rehearsal first, and report the rollback evidence. Never call a process
restart, a successful build or a green page a completed recovery by itself.

## 8. Stop, restart and back up this installation

For the foreground commands above, use **Ctrl-C in that process's terminal**.
Stop owned capture/schedules first; wait for in-flight writes to finish or retain
their operation IDs. Stop owned Console/Status/Controller, then API if required.
Do not kill every Python/Node process or cancel unrelated operations. Restart
API → Controller → Status (if used) → Console, with the same effective profiles,
and repeat health/UI/host checks. MCP stdio is owned by its host, not a separate
server to leave running; refresh its registration/catalog when executable paths change.

For a manual local backup, select a private durable parent and make a new unique
directory. This example backs up configuration/derived queues locally, not the database:

**Before archiving state, quiesce every writer for this installation:** hooks,
MCP processes, retention/Guidance/scenario/recovery workers and web settings writes,
not just the API. Wait for or preserve outstanding jobs. If writers cannot be
stopped, use the database's consistent online snapshot/backup procedure instead
of a live tar of SQLite files. The commands below assume this precondition.

```bash
EP_BACKUP_PARENT="$HOME/EP-backups"
mkdir -p "$EP_BACKUP_PARENT"
EP_BACKUP_DIR="$(mktemp -d "$EP_BACKUP_PARENT/ep-XXXXXX")"
chmod 700 "$EP_BACKUP_DIR"
test ! -f .env || cp -p .env "$EP_BACKUP_DIR/checkout.env"
test ! -d "$HOME/.evolving-profile" || tar --exclude='.evolving-profile/backups' \
  --exclude='.evolving-profile/runtime' -czf "$EP_BACKUP_DIR/operator-state.tgz" \
  -C "$HOME" .evolving-profile
git rev-parse HEAD > "$EP_BACKUP_DIR/source-commit.txt"
cp VERSION package-lock.json "$EP_BACKUP_DIR/"
chmod -R go-rwx "$EP_BACKUP_DIR"
```

State archives can be large; check space first. Include separately the exact host
MCP/Hook/settings files you changed (Codex `config.toml`/`hooks.json`, Claude user/
project settings and/or Desktop JSON), plus the owned service definitions and
effective Provider profile if stored elsewhere. Preserve old matching builds or
their installer backup paths for code rollback. **These files contain secrets
and private memory; do not upload them to GitHub, issue comments or public agents.**

Back up PostgreSQL separately with your DBA/client or a matching `pg_dump`.
For example, after configuring the local libpq service `ep-local` for the intended
database and secure password storage, run
`pg_dump --format=custom --file="$EP_BACKUP_DIR/database.dump" --dbname=service=ep-local`.
This is a template service name, not automatically created by EP; never paste
password-bearing URLs into public commands. Check exit0 and `pg_restore --list`
for the dump, then test restoration only in a **separate disposable database**.
Listing a dump is not a verified restore. A file tar is not a live PostgreSQL backup.

For embedded `pg0`, discover that instance's actual data directory, port and
matching PostgreSQL tools from its configuration/logs; the external `ep-local`
service example does not configure it. Take a logical dump from the correct
running instance or an engine-supported stopped-data backup. Do not copy a live
embedded data directory or assume the `.evolving-profile` tar includes its data.
If neither backup path is available, report backup/upgrade readiness as incomplete.

Restore only the intended installation after preserving new writes; never put an
old queue over already completed operations. Compare source/build/config and
database versions before restoring. UI backup retention does not replace this
first verified recovery drill. Inspect the cloud toggle on a new install: some
legacy no-file defaults show a WPS mirror enabled, which does not install an
uploader. Leave cloud disabled when not chosen; do not start cloud jobs from
that prefilled state. An installed older runtime may legitimately differ
from a staged newer checkout: the live source-of-truth integration audit is opt-in
(`EP_TEST_LIVE_STATE_AUDIT=1`), not permission to mutate live state to pass tests.

## Upgrading to 7.0

Everything new in 7.0 sits behind a switch, so **updating the code alone does not change how your installation behaves**. Enable one group at a time, in the order below, and run the [self-built evaluation](EVALUATION.md) after each.

1. **Back up first**: back up the state directory and the database as in section 8 above. Everything new in 7.0 lives under the state directory (evaluation results, turn traces, the signal table, the utility credit store, knowledge-base bundles) and no existing table structure changes.
2. **Sync the code** into your installation directory. If your runtime directory is separate from the source directory, compare with `python3 scripts/release-parity.py` before syncing;
   running MCP and API processes must be restarted to load the new code.
3. **Database migration**: there are two migration files, applied in this order. `a7c1d2e3f4b5` brings the supersession columns that 6.2.3 added with a stand-alone SQL script into the migration chain; it is **idempotent** (`IF NOT EXISTS`),
   changes nothing on a database that already has the columns, and its downgrade is a no-op. `b8d2e4f6a1c3` brings the warm-tier table `memory_unit_warm` into the chain (created only when absent) and adds a foreign key to `memory_units` as `NOT VALID`, so new deletes cascade while already orphaned warm rows are tolerated until you have marked them with `api/tools/clean_warm_tier.py --apply`; its downgrade drops only the constraint, never the table. The migration version recorded in an existing production database may already lag the code, so check the current version first;
   if you have confirmed that `superseded_by_id` and `supersession_scope` already exist you may postpone it. A fresh database gets the columns automatically.
   The two DDL files for forward intents and proactive decisions (`events/ddl/002_*.sql`, `003_*.sql`) are needed only when that feature is enabled.
4. **Configuration**: a fresh install can use the shipped `config/recall-policy.json` (`delivery.mode` is `annotate`; recall returns more annotated candidates, about 6 times the payload of 6.2).
   **An existing installation whose config has no `delivery` section keeps the old behaviour**; merge the shipped `delivery` section into your config to use the new read path, or delete it to go back.
5. **Enable write-path and retrieval switches one by one** (API environment file; restart the API and workers afterwards): first `EVOLVING_PROFILE_API_MEMORY_SUPERSESSION_ENABLED=true`,
   then as needed `EVOLVING_PROFILE_API_RECALL_CJK_BM25`, `..._RECALL_VALUE_CHANNEL`, `..._RECALL_SEMANTIC_EXACT`, `..._RECALL_FUSION_WEIGHTS`, `..._MENTAL_MODEL_ENTRIES`.
   What each does and what turning it off means is in [CONFIG-REFERENCE.md](CONFIG-REFERENCE.md). The gain from the retrieval switches is an **offline estimate**; re-measure with your own question bank after enabling.
   Switches that need a preparation step before they mean anything: the embedding guards (stamp the bank first), `MENTAL_MODEL_ENTRIES` (paginate once), `DERIVED_LIFECYCLE_FILTER` (it takes effect automatically when the supersession switch is on; first make your own consoles or scripts pass `include_superseded=true` where they need history), the process-memory journal (schedule the nightly compaction). See [Operating the 7.0 additions](#operating-the-70-additions).
6. **Back-filling existing data is a separate manual step**: supersession marks for duplicate memories, model verdicts on conflicting pairs, preference clean-up and failed-ledger clean-up each have a command-line tool.
   **They are dry-run by default and write nothing without `--apply`**, work in batches, resume from a checkpoint and roll back per batch. Read the dry-run report and the token estimate first; they spend background model budget (see the unified entry and the budget guard).
7. **Background model calls**: scripts outside the API process now go through one entry, and a background call is refused when the budget is exhausted (exit code 75, rerun to resume).
   A script of your own that calls a model endpoint directly is caught by the guard test; switch it to `call_model` in `guidance/llm_budget_guard.py`.
8. **Knowledge-base backup**: `scripts/backup-kb-bundles.py` packs each git repository mounted in the knowledge plane into a bundle for the daily backup; `ep-health-watch.py` checks its status file.
9. **Rollback**: turn the switch off and restart; use `--rollback <batch>` on the batch tools; delete the `delivery` section to return to `legacy`. The migrations need no rollback (their downgrades never delete data). Two data-layer steps are needed before going back to **pre-7.0 code** if you used the journal or the supersession chain: fold the process-memory journal back with `host-adapter/process-journal.py compact`, and move retracted or merged observations (`supersession_scope IN ('retracted','merged')`) out of the way, because old code has no lifecycle filter and would return them. `scripts/release-rollback-plan.py` prints the file part of a rollback plus these two data-layer steps in a section that only prints by default (`ROLLBACK_DATA_PREP=1` also runs the journal compaction; the SQL that exports and deletes retracted observations is printed for you to run and the delete is never executed by the script); it checks the target directories first and needs the deploy-record root as an explicit input (`EP_DEPLOY_MANIFESTS_ROOT` or `--manifests`).
10. The gate hook for the memory-side evaluation is **never installed automatically**. If you want it, run `python3 scripts/install-eval-gate-hook.py`: dry-run by default, showing the target path and action; `--apply` installs a `pre-push` hook, `--uninstall --apply` removes it, `--print-hook` prints the hook. The hook blocks a push only when the gate explicitly prints `REJECT`; a time-out (`EP_EVAL_GATE_TIMEOUT`, 180 seconds by default), an unreachable evaluation service, unreadable output or insufficient evidence all let the push through with a notice; `EP_EVAL_GATE_SKIP=1` skips it and `EP_EVAL_GATE_PYTHON` picks the interpreter. The hook directory is shared by all work trees and a `pre-push` hook installed by someone else is never overwritten. See section 7 of [EVALUATION.md](EVALUATION.md).

## Day-boundary time zone

EP counts days in Asia/Shanghai throughout ("today" and "this week", the budget day cut, and the current time injected into the model); stored timestamps still carry their zone. The environment variable `EVOLVING_PROFILE_TZ` overrides it. The system time zone is not consulted; launchd's `StartCalendarInterval` still fires in the system zone, so convert accordingly.

## Operating the 7.0 additions

Everything in this section is optional and off or dry-run unless stated. Paths are relative to the repository root; the state directory is `~/.evolving-profile` unless you moved it.

### Scheduled work

- **Episode-summary scheduler** (`events/summarize_pending.py`, LaunchAgent sample `events/summarize-pending.plist.example`). It picks sessions whose last event is older than `--quiet-hours` (2), that have at least `--min-events` (6) events and some non-automatic turns, and that have no summary or a stale one; synthetic sessions registered in `audit/synthetic-sessions.jsonl` and sessions rejected earlier are skipped. Limits per run: `--budget-tokens` (150,000), `--max-sessions` (40), `--max-session-tokens` (40,000; a longer session is deferred and has to be summarised by hand with `summarize.py --level session --key …`). Model calls go through the unified entry at background priority: when the daily budget is paused it exits with **75** (rerun resumes: the summaries table and `seen.json` are the checkpoint); a persistent non-retryable error (for example HTTP 403 from a gateway that rejects the client; the summariser sends a `User-Agent`) stops it with **3**; one run at a time (`run.lock`). Start with `--dry-run --backlog-table`, which reads the database, creates no file and prints how many nights a backlog takes at several nightly sizes. The sample plist runs nightly at 00:25 in the **system** time zone, writes `__HOME__` as a placeholder (`sed "s#__HOME__#$HOME#g"`), and sets the three feature variables (`EP_EPISODE_SIX_COLUMN`, `EP_EPISODE_ROLLUP`, `EP_FORWARD_INTENTS`) to 0: edit them before `launchctl bootstrap`. Uninstall with `launchctl bootout` and delete the plist; created summaries are reverted with `git revert` in the summaries repository plus deleting the corresponding rows (only the ones this run created). The default nightly budget only keeps pace with new sessions; for an old backlog raise it temporarily.
- **Injection probe** (`scripts/ep-injection-probe.py`, sample `scripts/com.evolving-profile.injection-probe.plist.example`). Runs the real hook entry points as subprocesses against your runtime (hook run, contract, receipt, synthetic mark, one MCP read) and fails when a link in the chain is broken (15 breakage kinds have unit tests); the health check `ep-health-watch.py` reads its status file once the probe is installed. It does not write to the memory bank, but each probe leaves receipts in the audit directory (they expire with the trace lifecycle's TTL), so choose an interval of 900 to 1800 seconds rather than the sample's 300, and set both `StartInterval` in the plist and `--interval-seconds`. The sample contains a placeholder path to replace. Also: most hook entry points of this release write their audit files under the real state directory even when `EVOLVING_PROFILE_STATE_ROOT` points elsewhere, so a "dry run in an isolated state directory" is not fully isolated.
- **Trace lifecycle** (`scripts/ep-trace-lifecycle.py`): turn traces compressed (never deleted) after 180 days; evaluation results kept; worker-run archives older than 90 days only listed as deletion candidates unless `--enable-delete`.
- **Process-memory housekeeping** (`host-adapter/process-journal.py status | sweep | compact`; run `compact` nightly if the journal is on; `process-search-view.py build` after a restore; `process-dedupe.py` is dry-run by default and records a batch id for rollback; `process-pairs.py` is a read-only report of failure-to-success pairs).
- **Health and spot checks**: `scripts/ep-spot-check.py` (needs `EVOLVING_PROFILE_SPOT_CHECK=1`) and `scripts/ep-random-audit.py` (needs `EVOLVING_PROFILE_RANDOM_AUDIT=1` to write) are manual tools; `scripts/dead-config-scan.py` is read-only and lists keys of a contract file that no code reads. Read its result with care: a key read by forwarding a whole block shows up as unread.

### Batch tools

All of them are **dry-run unless `--apply` is given**, work in batches, resume from a checkpoint, and write what they changed so a batch can be undone. They spend background model budget only where the table says so. Always pass `--expect-db <database name>` to the ones that write (the write modes of `supersession_backfill`, `failure_ledger` and `mental_model_paginate` exit before connecting without it).

| Tool | What it does | Needs a model | Undo |
| --- | --- | --- | --- |
| `api/tools/supersession_backfill.py` | Marks duplicate memories as superseded (`--apply duplicates`); asks the model to adjudicate numerically conflicting pairs (`--apply adjudicate`, with a call cap and a screen that drops pairs which are not really the same attribute; a numeric value that is not a version is annotated as conflict instead of hidden, and a version step that is implausible for one subject is kept as conflict); writes an external verdict file (`--apply decisions`, through the same guards). Read the dry-run's pair count and token estimate first. Modes that write (`--apply` without `--dry-run`, `--rollback`) require `--expect-db` and exit before connecting without it. Details in [backlog repair tools](#backlog-repair-tools) | `adjudicate` only | `--rollback <batch>` |
| `api/tools/supersession_dup_audit.py` | Read-only: counts how many groups of already applied duplicate batches would be read backwards, how many were merged across tags, and which batches should be redone (ids and counts only, no text) | no | read-only |
| `api/tools/failure_ledger.py` | Classifies old failed async operations and marks them cancelled; with `--deployed --api-url` also asks the API to re-queue single memories whose consolidation failed. `--apply` and `--undo` require `--expect-db` | no | `--undo` |
| `api/tools/mental_model_paginate.py` | Rewrites mental models into entries and pages (see `MENTAL_MODEL_ENTRIES`). `--apply` and `--restore` require `--expect-db` | no | `--restore <backup file>` |
| `api/tools/stamp_embedding_model.py` | Stamps a bank with the embedding model id (needed by the embedding guards); without `--apply` it only reports `match` / `mismatch` / `unstamped` | no | remove `ep_embedding_model` from the bank config |
| `api/tools/clean_warm_tier.py`, `api/tools/mine_entity_aliases.py` | Marks orphaned warm-tier rows; mines entity aliases (written as assets only, query-time expansion stays off) | no | `--rollback <batch>` for the aliases |
| `api/tools/mark_host_generated_sources.py` | Finds memories that were recorded as if the user had said them although they were not, and marks them: those extracted from a host's **compaction summaries** (`--kind compact_summary`, the default) and the assistant's narration in ledger bridges (`--selection bridge_role`, default `--kind bridge_assistant`). A mark writes `ep_host_generated_source=true`, `ep_host_generated_kind`, a batch id and, where the stored level ranked higher, the authority level `assistant_unconfirmed`; nothing is deleted or superseded by the tool. The candidate list comes from a list file and/or a re-conversion of the original sessions (`--selection list\|trace\|union`; `--drop-contradicted` removes list entries whose evidence is found verbatim in the real conversation). "Is it a summary" is decided exactly as the desktop converter does and is reconciled against the converter's own count at run time. A write needs `--apply --expect-db … --manifest <file>`; the manifest is written first, so the batch can be undone. Details in [backlog repair tools](#backlog-repair-tools) | no | `--rollback <manifest> --apply` restores each field, only on rows still carrying this batch id; `--only-units <file>` undoes only the listed units |
| `events/backfill_is_automated.py` | Back-fills stored host-generated user-role events with `is_automated=true` (only false to true, only that column). Details in [backlog repair tools](#backlog-repair-tools) | no | `--rollback <manifest> --apply` |
| `scripts/install-eval-gate-hook.py` | Installs or removes the evaluation gate's `pre-push` hook (upgrade step 10) | no | `--uninstall --apply` |
| `guidance/preference_backfill.py` | Preference steps `scope`, `adjudicate`, `classify`, `promote`, `rereview` (see the configuration reference) | `--with-model` | `--rollback <batch>` |
| `scripts/backfill-missing-user-turns.py` | Re-submits user messages that an older desktop converter dropped: finds the original sessions, checks length and hash against a manifest, builds one document per session (the messages plus up to three assistant replies of the same turn) with a deterministic id so a rerun overwrites the same document | the normal retain extraction | `--revert <receipt file> --apply` deletes those documents |
| `scripts/retain_failed_queue.py` | The replayable queue of failed retain submissions (see `EVOLVING_PROFILE_RETAIN_FAILED_QUEUE`) | no | `abandon` moves an entry aside |
| `host-adapter/kb-governance.py undo <id>` | Undoes a knowledge-base merge from the merge ledger with a `git revert` | no | — |
| `host-adapter/utility-replay.py plan \| run \| ingest \| demote` | Utility loop; `plan` is a dry run that prints the chosen turns and an expected token cost | `run --execute`, judge | revoke a batch of credits |

### Backup and restore

- **One list of state.** `scripts/ep7_state_paths.py` is the single list of the 7.0 state files (evaluation question banks and results, the signal table, turn traces, the utility store, model-tier state, mechanism state, knowledge-plane ledgers, preference queues and back-fill before-images, contract config). `scripts/backup-data-sidecars.py` and the coverage check read it; `DATA_MANIFEST.json` in a backup carries the restore order. It also lists the process-memory journal, the untrusted partition, the distillation log, the forward-intent file, the preference-conflict receipts, the synthetic-session registry and the proactive log, and the coverage check scans those directories; anything you keep outside the state directory is yours to back up (see [KNOWN-LIMITATIONS.md](KNOWN-LIMITATIONS.md)).
- **What a database backup contains.** The daily backup uses a whole-database `pg_dump`, which has the supersession columns, the warm tier and the claim tombstones. The CLI logical backup (`admin backup` / `restore`) also lists the warm tier and the tombstones since 7.0; a CLI backup made *before* 7.0 restores without them and, because restore clears every table in its list, empties them.
- **Restore drill.** `api/tools/backup_drill.py` builds a throw-away schema in a **test** database, backs up and restores through the same code as the admin commands and compares field by field. It requires `--expect-db` to equal the connected database and refuses production-looking names. Run it with `--tables covered` after changing the table list.
- **After a restore, rebuild what is derived**: the process-memory search view (`process-search-view.py build`) and the knowledge-base indexes; they are not part of a backup.

## Post-deploy checks

Installing files is not the same as the running processes using them: a process reads its code, environment and tool list when it starts. Run these after every deploy (all read-only, none restarts anything):

1. `python3 scripts/release-parity.py` compares **files** between the source tree and the runtime directory.
2. `python3 scripts/process-freshness.py` (or `GET /api/ep7/freshness` on the status service; the overview carries the count "N processes have not loaded the latest code or configuration") compares **processes**: for every resident service (read from the LaunchAgents plists and their launch scripts) and every live MCP adapter it compares the process start time with the newest source file in the directories it loads and with its launch script, sourced env files and plist. A process older than any of them is listed as not in effect, with the file, how much newer it is, and how to make it take effect: `launchctl kickstart -k "gui/$(id -u)/<label>"` for services, "have the host reconnect the MCP" for adapters. The check is conservative at directory level; "possible" means a dependency directory changed that the process may not import. `--strict` exits 1 when anything is not in effect; `release-check.py` runs it as the `freshness` step (a warning, never a failure).
   Services that run straight from a git source checkout rather than from the runtime copy (the v6 daemon and the model router) are listed separately with the branch and commit currently checked out, by `process-freshness.py`, `/api/ep7/freshness` and `release-parity.py`. **Constraint:** switching branches, merging or editing files in that checkout changes what they load on their next restart, so stop both services before switching branches in the main work tree, or run them from a copy instead (the LaunchAgent files are not changed by these checks).
   MCP adapters hot-reload their code by fingerprint (the process start time stays the same, reloads are logged in `audit/mcp-adapter-reloads.jsonl`), so they are judged separately: code inside the fingerprint is "pending hot reload" and needs nothing; code outside it, the launch script and env files (an in-place reload keeps the environment), and the tool catalog files (the host takes the tool list once, at connect) are not picked up until the host reconnects.
3. `GET /api/ep7/handoff` shows the last handoff cards from `audit/handoff-card-receipts.jsonl`: one metadata line per card (time, hashed session id, host, source, item and character counts per column, body hash). `EVOLVING_PROFILE_HANDOFF_RECEIPT=0` stops the receipts; `EVOLVING_PROFILE_HANDOFF_RECEIPT_BODY=1` additionally stores the card text (off by default). An empty list after a compaction means the host adapter still runs code from before the receipts.
4. The `budget_alert` object on `GET /api/ep7/overview` is warn when errors make up more than 20% of today's usage (by tokens, or by calls when errors record zero tokens), critical when the last hour of the logs shows supplier arrears errors (`insufficient_user_quota`, `Arrearage`), and warn on three or more 403s in a row. It lists the reasons, the earliest time and the affected callers; logs are read from the tail only.
5. Which processes still need a restart after a deploy: resident services pick up code with `launchctl kickstart -k`; MCP adapters hot-reload code inside their fingerprint and only need the host to reconnect for launch-script, env-file and tool-list changes. The ledger bridge (`v6.ledger_bank_bridge`) is started by the daemon as a fresh subprocess on every cycle, so a fix to it applies on the next cycle without restarting the daemon; only the daemon's own code needs a daemon restart.

6. `python3 scripts/ops-config-check.py` (also the `ops-config` step of `release-check.py` and the `ops_config` check of the 20-minute health watch) is read-only and lists: LaunchAgents of EP whose program, script, working directory or environment path is missing or runs through a dated folder (a clean-up of old dated folders would break them); an API env file that sets a key twice with different values; a model base URL (`EVOLVING_PROFILE_API_LLM_<n>_BASE_URL`, `providers.*.base_url` in the runtime settings) that is a documentation page instead of an API address; repository config that differs from the installed copy; documented keys no code reads; untracked files in the repository; a git author e-mail that carries the host name. Every finding has a suggested fix; the check changes nothing.
7. Fallback model members: the API disables, at start-up and with an error line, a fallback whose base URL is plainly a web page, and skips a fallback that failed three times in a row for 10 minutes (doubling up to 6 hours, then probes it once). `EVOLVING_PROFILE_API_LLM_FALLBACK_BREAKER_FAILURES` (default 3, `0` turns the breaker off) and `EVOLVING_PROFILE_API_LLM_FALLBACK_BREAKER_COOLDOWN_SECONDS` (default 600) tune it. The primary is never gated.

### Turning on query rewriting

Query rewriting is off until you add three lines to the API environment file: `EVOLVING_PROFILE_API_RECALL_QUERY_REWRITE=true`, `EVOLVING_PROFILE_API_RECALL_QUERY_REWRITE_DAILY_CALLS=<cap>` and `EVOLVING_PROFILE_API_RECALL_QUERY_REWRITE_EXPECTED_SECONDS=<seconds>`, then restart the API. It is the combination of this global switch and a per-request opt-in: active retrieval (`user_recall`, `user_research`, `ep_find`) sends `allow_query_rewrite=true` and a 30-second budget through the MCP adapter, so adapter processes started before the update do not send the field and simply never rewrite; hook-side injection never sends it. To check: ask a vague question through `user_recall` and look for `signals.query_rewrite.triggered` in the API response; injected recalls should only ever show `not_opted_in`. Roll back by deleting the three lines (or setting the switch to false) and restarting the API; `EP_RECALL_ALLOW_QUERY_REWRITE=0` stops a client from opting in.

### Turning on the second dense arm

The second dense arm (EP 7.1.1) is off until you add `EVOLVING_PROFILE_API_RECALL_DENSE_V2=true` to the API environment file. It needs `llama-cpp-python` in the API's Python environment (the `local-llm` extra: `pip install "evolving-profile-api-slim[local-llm]"`) and the model file at `~/.evolving-profile/models/embeddinggemma-300M-Q8_0.gguf` (or set `EVOLVING_PROFILE_API_RECALL_DENSE_V2_MODEL_PATH`); inference is local and offline. Also change the fusion weights to `EVOLVING_PROFILE_API_RECALL_FUSION_WEIGHTS=graph:0.5,semantic:0.6,semantic_v2:0.6` (previously `graph:0.5`): the two dense arms are highly correlated, and without the lower weights a record both of them like gets a double vote and pushes keyword-only hits out of the final cut. The side table `memory_unit_dense_v2` comes from a migration; if the API runs with `EVOLVING_PROFILE_API_RUN_MIGRATIONS_ON_STARTUP=false`, run it once by hand: `python -c "from evolving_profile_api.migrations import run_migrations; run_migrations('<database URL>')"`. Then restart the API. A background loop inside the API fills the side table from the hot tier every `EVOLVING_PROFILE_API_RECALL_DENSE_V2_SYNC_SECONDS` (default 300); E5 stays the `semantic` arm and no similarity threshold changes. To check: the API log shows `dense_v2 sync loop started`, later `[dense_v2] sync:` lines with the counts embedded, and a recall trace lists a `semantic_v2` arm. In the shadow A/B on the golden set, adding the arm raised fused top-10 hits from 134 to 144 (anchor + holdout MRR of the arm alone: 0.620 against E5's 0.515). Roll back by setting the switch to false (and the fusion weights back to `graph:0.5`) and restarting the API; the side table can stay, or be dropped with `alembic downgrade`.

### Turning on the third dense arm

The third dense arm (Qwen3-Embedding-0.6B) needs the second one's prerequisites plus the model file `~/.evolving-profile/models/Qwen3-Embedding-0.6B-Q8_0.gguf` (or `EVOLVING_PROFILE_API_RECALL_DENSE_V3_MODEL_PATH`). Add `EVOLVING_PROFILE_API_RECALL_DENSE_V3=true`, append `semantic_v3:0.6` to the fusion weights, run the migrations (side table `memory_unit_dense_v3`) and restart the API. With many hot memories, build the three HNSW indexes by hand first, one `CREATE INDEX CONCURRENTLY` per session, so the migration does not lock the table; the first fill takes about 45 ms per memory on Apple silicon, during which this arm's queries wait for the model between batches. On its own the model is not stronger than EmbeddingGemma, but it finds different records: in the golden-set replay adding it raised fused top-5 hits from 124 to 132 and top-60 from 161 to 166 of 180 questions with none lost, while replacing EmbeddingGemma with it lost two. Check: the startup log line lists `semantic_v3=...`, and a recall trace has a `semantic_v3` arm. Roll back by setting the switch to false, removing `semantic_v3:0.6`, and restarting.

### Automatic knowledge-base reflection

It is on by default once the files are installed (`auto_reflect.enabled` in the knowledge-plane config) and needs no restart and no new scheduled job: the console badge poll, the pre-search freshness check and the nightly refresh each check the threshold, and a due run starts as a detached background process. Needs at least two usable models in the runtime-settings provider chain. Useful commands (from `host-adapter/`): `kb-auto-reflect.py models` (which drafter and reviewer would be used), `kb-auto-reflect.py run --dry-run` (draft and review, print the patches, write nothing; it does spend tokens), `kb-auto-reflect.py run --force --trigger manual` (a real run now), `kb-auto-reflect.py status`. Outcomes appear in the console under Flywheel → automatic reflection log, with an undo button per batch and per settlement (7 days). To turn it off write `"auto_reflect": {"enabled": false}` in the knowledge-plane config. The console must be rebuilt and replaced to show the new page; Python-side changes load on the next process start.

### Replacing the console build

Console builds are kept side by side in numbered release directories under the runtime directory. To switch, set the console LaunchAgent's `WorkingDirectory` to the new directory's `standalone` folder (the program arguments are relative, `server.js`), then boot the agent out and in again and check `/api/version`; to roll back, set the previous directory and repeat.

## Switching the tool surface

The four entry tools (`ep_find`, `ep_read`, `ep_status`, `ep_write`) coexist with the old tools; the "surface" decides which tool list a host sees: `legacy` (old tools only, **the repository default**), `both` (old and new, each old tool's description gets a one-line hint to use the new entry) and `facade` (the four entries only). Old names stay callable in every mode, so old-name calls never fail during the switch. Precedence: environment variable `EVOLVING_PROFILE_TOOL_SURFACE_MODE` > the host's value in `tool-surface.json` in the state directory (path overridable with `EVOLVING_PROFILE_TOOL_SURFACE_CONFIG`) > its `default` > `legacy`; an invalid value falls back to `legacy`. The file looks like `{"default": "legacy", "hosts": {"some-host": "both"}}`; after editing it a host needs a new session or an MCP reconnect, and after changing the variable the host must be restarted.

Principle: **`both` before `facade`, one host at a time, verify each step and go back if it is wrong.**

1. **Ship the code**: sync host-adapter's `lib/tool_facade*.py` and `evolving_profile_controller_mcp.py` (the adapter reloads on a code fingerprint change) and `config/mechanism-registry.json`; run `python3 scripts/release-parity.py` first. To see the new tool-usage data, also sync and restart the status service and build and replace the console separately.
2. **Step one (a host → `both`)**: set that host to `both` and open a new session. Verify: `python3 host-adapter/ep-cli.py tools --mode both` lists old and new tools together; in the session call `ep_find`, `ep_read` and one old name once; the activity log shows a main record plus `facade_channel` child records, and the old-name row carries `via_alias`; the console's tool-usage page shows numbers in the merged and channel views.
3. **Observe for a day or two**: read the wrong-choice analysis (empty first, then another route), the time-out share of each channel (if the auxiliary channels time out above 5%, raise `aux` in `EVOLVING_PROFILE_FACADE_CHANNEL_TIMEOUTS` to 6) and empty returns in the status service's `/api/ep7/tool-usage` (or the console page). Under heavy concurrent load the primary channel can return nothing without the entry marking the answer `partial`; watch for it.
4. **Step two (that host → `facade`)**: verify as above; the tool list now holds just the four entries (`ep_write` absorbs all write tools); run a spot check with `memory-eval.py run --via ep_find` on the dev group.
5. **From step three**: repeat 2–4 for each host. A governed host's write permission still follows the old tool's authorisation: a write tool without it returns `tool_not_authorized` through `ep_write`; nothing is widened.
6. **Synchronise the instruction files**: once a host is on `facade`, rewrite the EP paragraph of the global instruction file it reads (`CLAUDE.md`, `AGENTS.md`) that still names old tools into the four-entry wording (pass the `check_id` the hook gave on every call; on `outcome=partial` follow `next` once or say plainly that coverage was insufficient); the usage text injected by the hook switches to the short four-entry contract by itself under `both`/`facade`.
7. **Rollback**: set the host back to `legacy` (or delete the setting or variable) and open a new session; to step back from `facade` to the transition state use `both`. Restore the original instruction text where you changed it. No data is involved.

## Backlog repair tools

All of these are **run by hand, dry-run by default, write a manifest before changing anything, and can be undone batch by batch**; paths are relative to the repository root. Anything that writes takes `--expect-db <database name>` (it must equal the connected database's `current_database()`, which guards against a derived connection string pointing elsewhere). The connection string comes from `--dsn` or `EVOLVING_PROFILE_API_DATABASE_URL`. Back up first, dry-run first, sample first, then `--apply`.

### 1. Source marking (`api/tools/mark_host_generated_sources.py`)

What it does: marks memories that were recorded as the user's statement although the user did not say them. `--selection bridge_role` targets the ledger bridges (source names ending in `-ledger-bridge`):

- tier a: the document has no user block at all (necessarily assistant-sourced);
- tier b: the document has user blocks, but the unit text opens in an assistant's voice ("assistant / agent"); only selected with `--include-voice-prefix`;
- tier c: the rest of the mixed documents, **left alone** (stored data cannot tell the speaker; see [known limitations](KNOWN-LIMITATIONS.md)).

Keys written: `ep_host_generated_source=true`, `ep_host_generated_kind=bridge_assistant`, `…_basis` (`no_user_block` for tier a, `text_prefix` for tier b), `ep_source_authority=assistant_unconfirmed`, `ep_source_authority_basis`, `ep_host_generated_prior`. A unit that already has a role or a stored level at write time is skipped.

```bash
cd api
python3 tools/mark_host_generated_sources.py --selection bridge_role --bank-id <bank>                      # dry-run: counts per tier, sample unit ids
python3 tools/mark_host_generated_sources.py --selection bridge_role --bank-id <bank> \
    --apply --expect-db <database> --manifest <manifest file>                                              # tier a only first
python3 tools/mark_host_generated_sources.py --selection bridge_role --include-voice-prefix --bank-id <bank> \
    --apply --expect-db <database> --manifest <another manifest>                                           # then tier b (already marked units are skipped)
python3 tools/mark_host_generated_sources.py --rollback <manifest> --expect-db <database> --apply          # undo (without --apply it only counts)
```

- **Dry-run**: without `--apply` the session is forced read-only; it prints unit counts per tier, the read-time classification shift and sample unit ids (ids only, no text).
- **Manifest**: the JSONL given by `--manifest`, one line per unit with its keys before marking, written to disk before the commit.
- **Rollback**: `--rollback <manifest> --apply` restores only rows still carrying this batch id; `--only-units <file>` undoes only the listed units (prior values go to `<manifest>.rolledback.jsonl`, location changeable with `--rollback-log`); after a partial undo a whole-batch rollback does not touch what is already undone.
- **Re-checking an old batch**: `--compare-manifest <manifest> [--revoke-out file]` is read-only, re-selects with today's rules and reports how many units are no longer selected (`no_longer_selected`); if non-zero use the `--revoke-out` file with `--rollback … --only-units`. `--kind` changes what the mark means (`compact_summary`, `host_envelope`, `bridge_assistant`); each manifest record carries `kind`.

### 2. Event auto-entry back-fill (`events/backfill_is_automated.py`)

What it does: adapters now flag entries that a host generates but files under the user role as `is_automated=true`, but event replay uses `ON CONFLICT DO NOTHING`, so older rows are not updated. This tool re-decides every stored `user_message` event with **the same functions** the adapters call, changes only `false` to `true`, only that column, and never the body.

```bash
cd events
python3 backfill_is_automated.py                       # dry-run: counts by host, source and category, event keys only
python3 backfill_is_automated.py --host <host> ...     # do it host by host
python3 backfill_is_automated.py --apply --expect-db <database> [--manifest <manifest file>]   # default manifest: <state root>/corrections/events-flag-<UTC time>.jsonl
python3 backfill_is_automated.py --rollback <manifest> --expect-db <database> --apply
```

- **Dry-run**: a read-only session; run it again after writing, `would_flag_total` should be 0.
- **Manifest**: every event key, host, category and prior value, written before the commit; batched transactions (`--batch-size`, 500 by default), resumable, rows are re-decided under lock before writing and skipped if they no longer match.
- **Rollback**: `--rollback <manifest> --apply` puts the prior value back, but only for rows the manifest records as flipped from false to true by that batch; the manifest header's database and schema must match the connection or the tool refuses. Keep manifests under `<state root>/corrections/` (the default): the status service reads that directory, lists the batch in `/api/ep7/corrections`; note that this directory is not yet part of the backup list, so copy it with your other state files.
- **Downstream to recompute**: the handoff card queries `NOT is_automated` live and changes at once; `ledger-rollout-sync` rewrites session files for hosts such as WorkBuddy by `NOT is_automated`, overwriting when the bytes change, so watch for double ingestion if the retention pipeline reads them as new versions; the work ledger and summaries decide by prefix rules themselves and need no recomputation.
- **Not recomputable**: Antigravity's "source is not USER_EXPLICIT" rule (the source is not stored) and Claude Code's "a continuation-summary prefix counts only next to a compaction boundary" (stored events carry no boundary; the generic rule is applied).

### 3. Redoing duplicate batches (`api/tools/supersession_backfill.py` plus `supersession_dup_audit.py`)

What it does: duplicate batches applied with the old logic have keepers without a last-affirmed time and without tag-aware grouping. The new code keeps the keeper's first-mentioned time, records a same-authority copy from another session with a later time as a "re-affirmation", adds the tag set to the grouping key, and a rollback clears the re-affirmation record.

```bash
cd api
# 1) read-only audit: which batches are affected
python3 tools/supersession_dup_audit.py --bank-id <bank> --expect-db <database> --out <report.json>
# prints reversal_risk_groups, cross_scope_groups, batches_to_redo, reversal_risk_by_batch; zero groups means nothing to redo
# 2) for each batch in batches_to_redo: roll back, then redo with the new code
python3 tools/supersession_backfill.py --bank-id <bank> --expect-db <database> --rollback <batch> --journal <rollback journal>
python3 tools/supersession_backfill.py --bank-id <bank> --expect-db <database> --apply duplicates \
    --checkpoint <new checkpoint> --journal <journal>
```

- **Dry-run**: `supersession_dup_audit.py` is read-only by itself; `supersession_backfill.py` without `--apply` prints a read-only report (`--dry-run --samples 30 --out report.json`).
- **Manifest**: `--journal` appends every write, `--checkpoint` records resume progress.
- **Rollback**: `--rollback <batch>` (any batch: duplicates, decisions, adjudicate) runs in one transaction by default; rows whose pointers a later batch changed are skipped and listed in the report. A rollback now also restores conflict reasons, supersession times, check marks and the validity end that existed before the write.
- **Order**: ship the new code, roll back and redo, and only then run the backlog adjudication (`--apply adjudicate`).
- **Revived old values**: old values that overlapping batches re-wrote before the fix (a current row written after a superseded row with the same session metadata and text) do not disappear by themselves; a read-only SQL count over superseded rows, session metadata and creation time after the recorded supersession time tells you whether to deal with them.

### 4. Verdict replay (`supersession_backfill.py --apply adjudicate` and `--apply decisions`)

What it does: contradictory values in the store are adjudicated by the model (`adjudicate`, background priority under the daily budget, costs tokens) or by an external verdict file (`decisions`, one line per pair: `{"old": ID, "new": ID, "verdict": "supersede|conflict|coexist", "reason": "..."}`). **Both paths go through the three backlog guards**: same day with unreliable order, implausible version span, non-version values annotated as conflict only; "same day" is judged in Asia/Shanghai; `decisions` judges on the full text.

```bash
cd api
python3 tools/supersession_backfill.py --bank-id <bank> --apply adjudicate --dry-run \
    --checkpoint adj.json --verdicts-out verdicts.jsonl --attribute price           # lists pairs and token estimate, no model
python3 tools/supersession_backfill.py --bank-id <bank> --expect-db <database> --apply adjudicate --max-calls 40 \
    --attribute price --checkpoint adj.json --journal adj-journal.jsonl --verdicts-out verdicts.jsonl   # small first batch
python3 tools/supersession_backfill.py --bank-id <bank> --expect-db <database> --apply decisions --decisions verdicts.jsonl
python3 tools/supersession_backfill.py --bank-id <bank> --expect-db <database> --rollback <batch>
```

- **Dry-run**: `--dry-run` together with `--apply adjudicate` only lists pairs and the token estimate; no model, no writes.
- **Manifest**: `--verdicts-out` appends one line per pair (verdict, action after the guards, reasons); `--journal` records writes; `--checkpoint` resumes, pairs that already have a verdict are skipped on re-runs.
- **Budget**: when the daily budget trips (`--pause-at downgrade|hard_cap`, default the downgrade line) it writes what it has, records the pause in the checkpoint and exits 0; run the same command after the reset.
- **Rollback**: `--rollback <batch>`; read `verdicts.jsonl` first, roll back the whole batch if it looks wrong, then scale up.
- **Replaying the same verdict log** gives the same result, because the log already holds the verdicts after the guards.

## Export, import and backup

`export-bank` / `import-bank` (and the document-subset export / import endpoints, which share the code) carry the 7.0 lifecycle state since archive format **v2**:

- Every fact and observation carries its source id, its successor (`superseded_by_id`; pointing at itself means retracted), its scope and, for warm-tier units, the warm record (reason, merge target, time; vectors are not exported — they are recomputed with the target environment's embedding model). Observations also carry their full metadata (authority level, re-import guard, back-fill batch ids…). A whole-bank archive adds `lifecycle/invalidated_memory_units.json` and `lifecycle/superseded_claim_tombstones.json`, and `manifest.json` records `lifecycle_format`, counts and the source embedding stamp.
- On import all pointers are re-mapped from source ids to new ids after every fact and observation exists, so a chain A→B→C keeps each link; ids inside metadata (`ep_superseded_by`, `ep_supersedes`, `ep_supersedes_log`, `ep_conflict_with`, `supporting_source_authority`) are rewritten too; unknown ids are left alone. A memory whose successor is **not** in the imported set (a document-subset export, a fact without a document, a successor that was dropped on insert) does not come back as current: it points at itself (hidden everywhere the current-only filter applies), keeps its scope, and is tagged `ep_supersession_successor_missing`. The counts are in the result's `lifecycle` block.
- The embedding stamp travels with the bank row. After import the report says `match`, `mismatch` or `unstamped`; on `mismatch` dense retrieval for that bank stays off (if the guard is on) until you have confirmed that every vector comes from the new model and re-stamped with `stamp_embedding_model.py`.
- Compatibility: **v1 archives still import** (everything current, as before); **v2 archives are refused by older code** on purpose, because older code would silently drop the chain. `EVOLVING_PROFILE_API_TRANSFER_LIFECYCLE=0` makes export write the v1 layout and import ignore lifecycle fields. A bank stored outside SQL gets only the fields readable from its store object, and the import skips the SQL-only re-mapping with a stated reason.
- What is not carried: facts that have no document (they were never exported); warm records whose unit is not in the archive. Both are counted in the export log.
- After an interrupted import, re-running with `skip` matches the skipped documents' source ids back to existing units (same document, trimmed original text and fact type, unique matches only) and fills supersession pointers that are still empty; the report counts them as `lifecycle.units_recovered_from_skipped`. The target bank itself must not exist, so an interrupted whole-bank import still means deleting the bank and starting again.

The OpenAPI document is exported by `evolving-client/scripts/export-openapi.py` and a guard test fails when the committed specification lags the code; the TypeScript client (`evolving-client`) is regenerated from it (`getLlmRequestsByHost`, `listMemories({ includeSuperseded })`, paged mental-model reads, `as_of`, `coverage`). Rebuild the client's `dist` (`npm run build -w @evolving-profile/client`) and the console after pulling.
