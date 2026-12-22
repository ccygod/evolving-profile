#!/usr/bin/env python3
"""Maintain bi-temporal O(1) project state table (ep_events.project_state) from work_ledger."""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
if __name__ == "__main__":  # EP 自有开关文件（<状态根>/config/switches.env）：环境里没有的开关从这里补
    try:
        import ep_switch_loader
        ep_switch_loader.apply()
    except Exception:
        pass
import envelope  # noqa: E402

DDL = """
CREATE TABLE IF NOT EXISTS ep_events.project_state (
    project_key TEXT PRIMARY KEY,
    hosts TEXT[] NOT NULL DEFAULT '{}',
    session_count INTEGER NOT NULL DEFAULT 0,
    turn_count INTEGER NOT NULL DEFAULT 0,
    first_seen_at TIMESTAMPTZ,
    last_active_at TIMESTAMPTZ,
    status TEXT NOT NULL DEFAULT 'active',
    latest_user_request TEXT,
    latest_summary TEXT,
    valid_from TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    valid_to TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

UPSERT = """
WITH agg AS (
    SELECT
        COALESCE(NULLIF(project_key, ''), '(unassigned)') AS project_key,
        ARRAY_AGG(DISTINCT host ORDER BY host) AS hosts,
        COUNT(DISTINCT session_id) AS session_count,
        COUNT(*) AS turn_count,
        MIN(started_at) AS first_seen_at,
        MAX(started_at) AS last_active_at
    FROM ep_events.work_ledger
    GROUP BY 1
),
latest AS (
    SELECT DISTINCT ON (COALESCE(NULLIF(project_key, ''), '(unassigned)'))
        COALESCE(NULLIF(project_key, ''), '(unassigned)') AS project_key,
        LEFT(COALESCE(user_request, ''), 300) AS latest_user_request,
        LEFT(COALESCE(summary_line, final_answer, ''), 400) AS latest_summary
    FROM ep_events.work_ledger
    ORDER BY 1, started_at DESC NULLS LAST, turn_seq DESC
)
INSERT INTO ep_events.project_state (
    project_key, hosts, session_count, turn_count,
    first_seen_at, last_active_at, status,
    latest_user_request, latest_summary, valid_from, updated_at
)
SELECT
    a.project_key,
    a.hosts,
    a.session_count,
    a.turn_count,
    a.first_seen_at,
    a.last_active_at,
    CASE
        WHEN a.last_active_at >= NOW() - INTERVAL '14 days' THEN 'active'
        WHEN a.last_active_at >= NOW() - INTERVAL '60 days' THEN 'idle'
        ELSE 'archived'
    END AS status,
    l.latest_user_request,
    l.latest_summary,
    COALESCE(a.first_seen_at, NOW()),
    NOW()
FROM agg a
LEFT JOIN latest l USING (project_key)
ON CONFLICT (project_key) DO UPDATE SET
    hosts = EXCLUDED.hosts,
    session_count = EXCLUDED.session_count,
    turn_count = EXCLUDED.turn_count,
    first_seen_at = EXCLUDED.first_seen_at,
    last_active_at = EXCLUDED.last_active_at,
    status = EXCLUDED.status,
    latest_user_request = EXCLUDED.latest_user_request,
    latest_summary = EXCLUDED.latest_summary,
    updated_at = NOW()
-- An hourly run over unchanged projects must not write a new version of every row.
WHERE (project_state.hosts, project_state.session_count, project_state.turn_count, project_state.first_seen_at,
       project_state.last_active_at, project_state.status, project_state.latest_user_request, project_state.latest_summary)
   IS DISTINCT FROM
      (EXCLUDED.hosts, EXCLUDED.session_count, EXCLUDED.turn_count, EXCLUDED.first_seen_at,
       EXCLUDED.last_active_at, EXCLUDED.status, EXCLUDED.latest_user_request, EXCLUDED.latest_summary);
"""


def main() -> int:
    conn = envelope.connect()
    try:
        with conn.cursor() as cur:
            cur.execute(DDL)
            cur.execute(UPSERT)
            cur.execute("SELECT status, count(*) FROM ep_events.project_state GROUP BY status ORDER BY 2 DESC")
            by_status = dict(cur.fetchall())
            cur.execute("SELECT count(*) FROM ep_events.project_state")
            total = cur.fetchone()[0]
        conn.commit()
    finally:
        conn.close()
    print(json.dumps({"total_projects": total, "by_status": by_status}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
