BEGIN;
CREATE SCHEMA ep_events;
SET LOCAL search_path = ep_events;
CREATE TABLE events (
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
CREATE INDEX events_session_idx ON events (host, session_id, source_kind, seq);
CREATE INDEX events_time_idx ON events (occurred_at);
CREATE INDEX events_project_idx ON events (project_key, occurred_at);
CREATE TABLE sessions (
  host text, session_id text, authoritative_source text NOT NULL, sources text[] NOT NULL,
  first_at timestamptz, last_at timestamptz, project_key text, event_count integer NOT NULL DEFAULT 0,
  updated_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (host, session_id));
CREATE TABLE ingest_cursor (
  source_uri text PRIMARY KEY, host text NOT NULL, byte_offset bigint NOT NULL DEFAULT 0,
  line_no integer NOT NULL DEFAULT 0, file_size bigint, updated_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE replay_batches (
  batch_id text PRIMARY KEY, adapter text NOT NULL, started_at timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz, files integer, events_inserted integer, events_skipped integer, note text);
CREATE TABLE reconcile_daily (
  day date, host text, raw_lines integer, events integer, claimed integer, ignored jsonb, dangling integer,
  PRIMARY KEY (day, host));
CREATE TABLE work_ledger (
  host text, session_id text, turn_seq integer, ledger_version integer NOT NULL, turn_key text,
  user_request text, user_request_event_id text, final_answer text, final_answer_event_id text,
  started_at timestamptz, ended_at timestamptz, time_quality text, project_path text, project_key text,
  other_paths text[],
  status text NOT NULL CHECK (status IN ('completed','aborted','failed','no_answer','open')),
  action_count integer NOT NULL DEFAULT 0, error_count integer NOT NULL DEFAULT 0, tools_used text[],
  is_automated boolean NOT NULL DEFAULT false, first_event_id text, last_event_id text, event_count integer,
  summary_line text, PRIMARY KEY (host, session_id, turn_seq));
CREATE INDEX ledger_time_idx ON work_ledger (started_at);
CREATE INDEX ledger_project_idx ON work_ledger (project_key, started_at);
CREATE TABLE ledger_actions (
  host text, session_id text, turn_seq integer, action_seq integer, tool_name text, target text, ok boolean,
  exit_code integer, error_class text, error_head text, input_chars integer, output_chars integer,
  duration_ms integer, call_event_id text, result_event_id text,
  PRIMARY KEY (host, session_id, turn_seq, action_seq),
  CONSTRAINT error_head_short CHECK (error_head IS NULL OR (ok = false AND char_length(error_head) <= 300)));
CREATE TABLE ledger_artifacts (
  host text, session_id text, turn_seq integer, action_seq integer, path text, op text NOT NULL CHECK (op IN ('create','edit','delete')),
  PRIMARY KEY (host, session_id, turn_seq, action_seq, path));
CREATE INDEX artifacts_path_idx ON ledger_artifacts (path);
CREATE TABLE ledger_entities (
  host text, session_id text, turn_seq integer, entity_id uuid, matched_text text, match text NOT NULL DEFAULT 'literal',
  PRIMARY KEY (host, session_id, turn_seq, entity_id));
CREATE TABLE ledger_fix_episodes (
  id bigserial PRIMARY KEY, host text NOT NULL, session_id text NOT NULL, cmd_signature text NOT NULL,
  fail_turn_seq integer, fail_action_seq integer, fix_turn_seq integer, fix_action_seq integer,
  edited_paths text[], error_class text, narrative_event_id text);
CREATE TABLE memory_turn_link (
  memory_id uuid PRIMARY KEY, document_id text, host text, session_id text, turn_seq integer, link_quality text NOT NULL);
CREATE TABLE summaries (
  level text CHECK (level IN ('session','day','week','project')), key text, path text NOT NULL, version integer NOT NULL,
  input_hash text NOT NULL, source_ids text[] NOT NULL, period_start timestamptz, period_end timestamptz,
  project_keys text[], model text, prompt_version text, git_commit text, valid_ratio numeric, status text NOT NULL,
  generated_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (level, key));
CREATE VIEW facts_view AS
SELECT m.id, m.bank_id, m.document_id, m.text, m.fact_type, m.created_at,
  COALESCE(m.occurred_start, m.mentioned_at, m.created_at) AS effective_at,
  CASE WHEN m.occurred_start IS NOT NULL THEN 'occurred' WHEN m.mentioned_at IS NOT NULL THEN 'mentioned' ELSE 'ingested' END AS time_basis,
  m.metadata->>'project' AS project, m.metadata->>'origin_agent' AS host, m.metadata->>'source_role' AS role,
  md5(m.text) AS text_hash,
  (m.document_id ~ '^(v2-|evolving-)') AS no_event_source
FROM public.memory_units m;
COMMIT;
