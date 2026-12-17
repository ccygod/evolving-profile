-- M4 G3：前瞻意图寄存器。只新增表，不改既有表。未执行；由调度者评审后在测试库验证再上线。
-- 回退：DROP TABLE ep_events.forward_intent_log; DROP TABLE ep_events.forward_intents;
BEGIN;
SET LOCAL search_path = ep_events;
CREATE TABLE forward_intents (
  intent_id text PRIMARY KEY,
  created_at timestamptz NOT NULL DEFAULT now(),
  host text, session_id text, source_ids text[] NOT NULL,          -- 证据锚点（回合标记）
  project_key text,
  text text NOT NULL,                                              -- 要做的事
  quote text NOT NULL,                                             -- 用户原话（逐字）
  trigger_kind text NOT NULL CHECK (trigger_kind IN ('time','event','none')),
  trigger_raw text,                                                -- 用户原话里的时间用语或条件
  trigger_at timestamptz,                                          -- 时间触发：由确定性代码解析
  trigger_precision text,
  trigger_deadline boolean NOT NULL DEFAULT false,
  trigger_keywords text[],                                         -- 事件触发：用户明说的条件关键词
  status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','done','cancelled','superseded')),
  status_evidence text[],                                          -- 淘汰证据（回合标记）；非 open 时必填
  status_at timestamptz,
  superseded_by text,
  extractor text,
  CONSTRAINT retired_needs_evidence CHECK (status = 'open' OR (status_evidence IS NOT NULL AND cardinality(status_evidence) > 0)));
CREATE INDEX forward_intents_open_idx ON forward_intents (status, trigger_at);
CREATE TABLE forward_intent_log (          -- 只追加：每次状态变化、每次被取出都留痕
  id bigserial PRIMARY KEY, intent_id text NOT NULL, at timestamptz NOT NULL DEFAULT now(),
  action text NOT NULL CHECK (action IN ('created','surfaced','done','cancelled','superseded')),
  evidence text[], note text);
CREATE INDEX forward_intent_log_idx ON forward_intent_log (intent_id, at);
COMMIT;
