-- 2026-12-17 的完全重复合并给 248 条归纳误打了“原始记录已被取代，待复核”。
-- 重复合并后保留的那条原文一字不差，归纳的依据仍然成立；只清这类批次写下的标记，值取代的标记不动。
-- 用法：psql "$DSN" -v ON_ERROR_STOP=1 -f clear-duplicate-review-marks.sql   （先看计数，再手动 COMMIT 前的输出）
BEGIN;
CREATE TEMP TABLE cleared AS
SELECT id, metadata FROM memory_units
WHERE fact_type = 'observation' AND metadata->>'ep_needs_review_batch' LIKE 'backfill-dup:%'
  AND NOT EXISTS (SELECT 1 FROM memory_units s WHERE s.id = ANY(memory_units.source_memory_ids)
                  AND s.superseded_by_id IS NOT NULL AND s.supersession_scope <> 'duplicate');
\copy cleared TO 'cleared-review-marks.tsv'
UPDATE memory_units m
SET metadata = m.metadata - 'ep_needs_review' - 'ep_needs_review_reason' - 'ep_needs_review_since' - 'ep_needs_review_batch'
FROM cleared c WHERE m.id = c.id;
SELECT count(*) AS cleared FROM cleared;
COMMIT;
