-- M4 G5（可选）：主动动作决策日志默认写 JSONL 文件（EP_PROACTIVE_LOG），不需要本表。
-- 若要进库查询再执行。未执行。回退：DROP TABLE ep_events.proactive_decisions;
BEGIN;
SET LOCAL search_path = ep_events;
CREATE TABLE proactive_decisions (
  id bigserial PRIMARY KEY, at timestamptz NOT NULL, mode text NOT NULL, tier text NOT NULL,
  spoken boolean NOT NULL, delivered boolean NOT NULL, reason text NOT NULL, kind text, dedupe_key text,
  confidence numeric, source_ids text[], detail jsonb);
CREATE INDEX proactive_decisions_idx ON proactive_decisions (at);
COMMIT;
