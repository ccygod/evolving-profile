"""Bring database objects that only existed on long-lived installs into the alembic chain.

Two groups were created by hand and never had a migration, so a fresh install lacked them:

* CJK keyword search on memories: ``hindsight_cjk_bigrams_v1``, the trigger that keeps
  ``memory_units.search_vector_cjk_v1`` current, and its GIN index (added 2026-09-05). Without
  the column the keyword arm silently falls back to whole-word matching and
  ``ep_exhaustive_search`` fails outright. ``b7d1f3a5c8e2`` also skips its chunk index when the
  function is missing, so that index is created here for installs that upgraded past it.
* The ``ep_events`` ledger tables (``events/ddl/001_init.sql``), which nothing executed.

Every step checks for the object first, so on a database that already has them no DDL runs; rows
whose CJK column was never filled are filled in small committed batches. Downgrade is
deliberately a no-op: the objects may predate this revision and hold data.

Revision ID: c4e8a1d6b3f9
Revises: b7d1f3a5c8e2
Create Date: 2026-12-22
"""

from collections.abc import Sequence

from alembic import context, op
from sqlalchemy import text

from evolving_profile_api.alembic._dialect import run_for_dialect

revision: str = "c4e8a1d6b3f9"
down_revision: str | Sequence[str] | None = "b7d1f3a5c8e2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BACKFILL_BATCH = 2000

# The ranges are lexical_channels._CJK_RUN_RE's: Extension A through Unified, Compatibility, Extensions B-H.
_BIGRAMS_FN = """
CREATE FUNCTION {schema}.hindsight_cjk_bigrams_v1(value text)
 RETURNS text
 LANGUAGE sql
 IMMUTABLE PARALLEL SAFE
AS $function$
 SELECT coalesce(string_agg(substr(run, pos, 2), ' ' ORDER BY ordinal, pos), '')
 FROM regexp_split_to_table(normalize(coalesce(value,''), NFKC), '[^\u3400-\u9fff\uf900-\ufaff\U00020000-\U000323af]+')
 WITH ORDINALITY AS runs(run, ordinal)
 CROSS JOIN LATERAL generate_series(1, length(run)-1) AS positions(pos)
$function$
"""

_DOCUMENT = "coalesce({row}text,'') || ' ' || coalesce({row}context,'') || ' ' || coalesce({row}text_signals,'')"
_VECTOR = (
    "to_tsvector('simple', " + _DOCUMENT + ") "
    "|| to_tsvector('simple', {schema}.hindsight_cjk_bigrams_v1(" + _DOCUMENT + "))"
)

_REFRESH_FN = (
    """
CREATE FUNCTION {schema}.hindsight_cjk_refresh_v1()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
BEGIN
 NEW.search_vector_cjk_v1 := """
    + _VECTOR.replace("{row}", "NEW.")
    + """;
 RETURN NEW;
END
$function$
"""
)

_EP_EVENTS_DDL = """CREATE TABLE ep_events.events (
  event_id text PRIMARY KEY, host text NOT NULL, session_id text NOT NULL,
  source_kind text NOT NULL CHECK (source_kind IN ('native_file','hook_live','ep_transcript','document_replay')),
  seq integer NOT NULL, turn_key text,
  event_type text NOT NULL CHECK (event_type IN ('session_start','user_message','assistant_message','assistant_final','tool_call','tool_result','turn_end','turn_abort','compaction','tombstone')),
  role text NOT NULL CHECK (role IN ('user','assistant','tool','system')),
  occurred_at timestamptz,
  time_quality text NOT NULL CHECK (time_quality IN ('native','hook','doc_created','unknown')),
  ingested_at timestamptz NOT NULL DEFAULT now(),
  project_path text, project_key text, body text, body_sha256 text, body_chars integer, tool jsonb,
  is_automated boolean NOT NULL DEFAULT false, is_sidechain boolean NOT NULL DEFAULT false,
  source_uri text, source_locator text, adapter_version text NOT NULL, replay_batch_id text,
  CONSTRAINT tool_result_has_no_body CHECK (event_type <> 'tool_result' OR body IS NULL));
CREATE INDEX events_session_idx ON ep_events.events (host, session_id, source_kind, seq);
CREATE INDEX events_time_idx ON ep_events.events (occurred_at);
CREATE TABLE ep_events.sessions (
  host text, session_id text, authoritative_source text NOT NULL, sources text[] NOT NULL,
  first_at timestamptz, last_at timestamptz, project_key text, event_count integer NOT NULL DEFAULT 0,
  updated_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (host, session_id));
CREATE TABLE ep_events.ingest_cursor (
  source_uri text PRIMARY KEY, host text NOT NULL, byte_offset bigint NOT NULL DEFAULT 0,
  line_no integer NOT NULL DEFAULT 0, file_size bigint, updated_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE ep_events.replay_batches (
  batch_id text PRIMARY KEY, adapter text NOT NULL, started_at timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz, files integer, events_inserted integer, events_skipped integer, note text);
CREATE TABLE ep_events.reconcile_daily (
  day date, host text, raw_lines integer, events integer, claimed integer, ignored jsonb, dangling integer,
  PRIMARY KEY (day, host));
CREATE TABLE ep_events.work_ledger (
  host text, session_id text, turn_seq integer, ledger_version integer NOT NULL, turn_key text,
  user_request text, user_request_event_id text, final_answer text, final_answer_event_id text,
  started_at timestamptz, ended_at timestamptz, time_quality text, project_path text, project_key text,
  other_paths text[],
  status text NOT NULL CHECK (status IN ('completed','aborted','failed','no_answer','open')),
  action_count integer NOT NULL DEFAULT 0, error_count integer NOT NULL DEFAULT 0, tools_used text[],
  is_automated boolean NOT NULL DEFAULT false, first_event_id text, last_event_id text, event_count integer,
  summary_line text, PRIMARY KEY (host, session_id, turn_seq));
CREATE INDEX ledger_time_idx ON ep_events.work_ledger (started_at);
CREATE INDEX ledger_project_idx ON ep_events.work_ledger (project_key, started_at);
CREATE TABLE ep_events.ledger_actions (
  host text, session_id text, turn_seq integer, action_seq integer, tool_name text, target text, ok boolean,
  exit_code integer, error_class text, error_head text, input_chars integer, output_chars integer,
  duration_ms integer, call_event_id text, result_event_id text,
  PRIMARY KEY (host, session_id, turn_seq, action_seq),
  CONSTRAINT error_head_short CHECK (error_head IS NULL OR (ok = false AND char_length(error_head) <= 300)));
CREATE TABLE ep_events.ledger_artifacts (
  host text, session_id text, turn_seq integer, action_seq integer, path text, op text NOT NULL CHECK (op IN ('create','edit','delete')),
  PRIMARY KEY (host, session_id, turn_seq, action_seq, path));
CREATE INDEX artifacts_path_idx ON ep_events.ledger_artifacts (path);
CREATE TABLE ep_events.ledger_entities (
  host text, session_id text, turn_seq integer, entity_id uuid, matched_text text, match text NOT NULL DEFAULT 'literal',
  PRIMARY KEY (host, session_id, turn_seq, entity_id));
CREATE TABLE ep_events.ledger_fix_episodes (
  id bigserial PRIMARY KEY, host text NOT NULL, session_id text NOT NULL, cmd_signature text NOT NULL,
  fail_turn_seq integer, fail_action_seq integer, fix_turn_seq integer, fix_action_seq integer,
  edited_paths text[], error_class text, narrative_event_id text);
CREATE TABLE ep_events.memory_turn_link (
  memory_id uuid PRIMARY KEY, document_id text, host text, session_id text, turn_seq integer, link_quality text NOT NULL);
CREATE TABLE ep_events.summaries (
  level text CHECK (level IN ('session','day','week','project')), key text, path text NOT NULL, version integer NOT NULL,
  input_hash text NOT NULL, source_ids text[] NOT NULL, period_start timestamptz, period_end timestamptz,
  project_keys text[], model text, prompt_version text, git_commit text, valid_ratio numeric, status text NOT NULL,
  generated_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (level, key));
CREATE VIEW ep_events.facts_view AS
SELECT m.id, m.bank_id, m.document_id, m.text, m.fact_type, m.created_at,
  COALESCE(m.occurred_start, m.mentioned_at, m.created_at) AS effective_at,
  CASE WHEN m.occurred_start IS NOT NULL THEN 'occurred' WHEN m.mentioned_at IS NOT NULL THEN 'mentioned' ELSE 'ingested' END AS time_basis,
  m.metadata->>'project' AS project, m.metadata->>'origin_agent' AS host, m.metadata->>'source_role' AS role,
  md5(m.text) AS text_hash,
  (m.document_id ~ '^(v2-|evolving-)') AS no_event_source
FROM public.memory_units m;
"""


def _scalar(sql: str, **params: object) -> object:
    return op.get_bind().execute(text(sql), params).scalar()


def _create_index(schema: str, name: str, definition: str) -> None:
    """Build an index CONCURRENTLY unless a valid one exists; call inside an autocommit block."""
    valid = _scalar(
        "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relname = :name AND n.nspname = :schema",
        name=name,
        schema=schema,
    )
    if valid:
        return
    if valid is False:  # an interrupted CONCURRENTLY build leaves an unusable index behind
        op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{schema}".{name}')
    op.execute(f'CREATE INDEX CONCURRENTLY {name} ON "{schema}".{definition}')


def _pg_upgrade() -> None:
    bind = op.get_bind()
    target = context.config.get_main_option("target_schema") or None
    schema = target or _scalar("SELECT current_schema()")
    quoted = f'"{schema}"'

    def run(sql: str) -> None:
        # exec_driver_sql: the DDL contains colons and percent-free text that must not be read as binds.
        bind.exec_driver_sql(sql)

    # The ledger has one fixed schema, shared by every tenant; only the base run creates it.
    if schema == "public" and not _scalar("SELECT to_regclass('ep_events.events') IS NOT NULL"):
        if not _scalar("SELECT to_regnamespace('ep_events') IS NOT NULL"):
            run("CREATE SCHEMA ep_events")
        run(_EP_EVENTS_DDL)

    def has_function(name: str) -> object:
        return _scalar(
            "SELECT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE p.proname = :name AND n.nspname = :schema)",
            name=name,
            schema=schema,
        )

    if not has_function("hindsight_cjk_bigrams_v1"):
        run(_BIGRAMS_FN.replace("{schema}", quoted))
    # The curation archive copies memory_units rows column by column, so it needs the column as well.
    for table in ("memory_units", "invalidated_memory_units"):
        if not _scalar(
            "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = :schema "
            "AND table_name = :table AND column_name = 'search_vector_cjk_v1')",
            schema=schema,
            table=table,
        ):
            run(f"ALTER TABLE {quoted}.{table} ADD COLUMN search_vector_cjk_v1 tsvector")
    if not has_function("hindsight_cjk_refresh_v1"):
        run(_REFRESH_FN.replace("{schema}", quoted))
    if not _scalar(
        "SELECT EXISTS (SELECT 1 FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE t.tgname = 'hindsight_cjk_update_v1' "
        "AND c.relname = 'memory_units' AND n.nspname = :schema)",
        schema=schema,
    ):
        run(
            f"CREATE TRIGGER hindsight_cjk_update_v1 BEFORE INSERT OR UPDATE OF text, context, text_signals "
            f"ON {quoted}.memory_units FOR EACH ROW EXECUTE FUNCTION {quoted}.hindsight_cjk_refresh_v1()"
        )

    vector = _VECTOR.replace("{row}", "").replace("{schema}", quoted)
    with op.get_context().autocommit_block():
        while bind.exec_driver_sql(
            f"UPDATE {quoted}.memory_units SET search_vector_cjk_v1 = {vector} WHERE id IN "
            f"(SELECT id FROM {quoted}.memory_units WHERE search_vector_cjk_v1 IS NULL LIMIT {_BACKFILL_BATCH})"
        ).rowcount:
            pass
        _create_index(schema, "idx_memory_units_cjk_v1", "memory_units USING gin (search_vector_cjk_v1)")
        _create_index(
            schema,
            "idx_chunks_text_cjk2",
            f"chunks USING gin (to_tsvector('simple'::regconfig, {quoted}.hindsight_cjk_bigrams_v1(chunk_text)))",
        )


def _pg_downgrade() -> None:
    return None


def _noop() -> None:
    return None


def upgrade() -> None:
    run_for_dialect(pg=_pg_upgrade, oracle=_noop)


def downgrade() -> None:
    run_for_dialect(pg=_pg_downgrade, oracle=_noop)
