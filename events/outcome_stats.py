#!/usr/bin/env python3
"""How many tool actions per host have no known outcome. A host that changes its output format shows up here.

    python outcome_stats.py [--days 14] [--max-unknown 0.2] [--min-actions 50]     # exit 1 when a host is above the limit

``unknown`` counts results in a format tool_outcome.py cannot read, and calls whose result was never paired.
Interrupted, rejected and still-running actions have no verdict either, but the reason is known.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from adapters._common import outcome  # noqa: E402

SQL = """SELECT a.host, a.ok, a.error_class, count(*)
         FROM ep_events.ledger_actions a JOIN ep_events.work_ledger w USING (host, session_id, turn_seq)
         WHERE w.ended_at >= now() - make_interval(days => %s) GROUP BY 1, 2, 3"""


def summarize(rows):
    """rows: (host, ok, error_class, n) -> {host: {actions, ok, failed, interrupted, rejected, running, unknown, unknown_rate}}"""
    out = {}
    for host, ok, error_class, n in rows:
        h = out.setdefault(host, dict.fromkeys(("actions", outcome.OK, outcome.FAILED, *outcome.UNDECIDED, outcome.UNKNOWN), 0))
        state = {True: outcome.OK, False: outcome.FAILED}.get(ok) or (error_class if error_class in outcome.UNDECIDED else outcome.UNKNOWN)
        h[state] += n
        h["actions"] += n
    for h in out.values():
        h["unknown_rate"] = round(h[outcome.UNKNOWN] / h["actions"], 4)
    return out


def unknown_rates(conn, days=14):
    with conn.cursor() as cur:
        cur.execute(SQL, (days,))
        return summarize(cur.fetchall())


def over_limit(stats, max_unknown=0.2, min_actions=50):
    return sorted(h for h, s in stats.items() if s["actions"] >= min_actions and s["unknown_rate"] > max_unknown)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--max-unknown", type=float, default=0.2)
    ap.add_argument("--min-actions", type=int, default=50)
    a = ap.parse_args(argv)
    import envelope
    conn = envelope.connect()
    try:
        conn.set_session(readonly=True)
        stats = unknown_rates(conn, a.days)
    finally:
        conn.close()
    bad = over_limit(stats, a.max_unknown, a.min_actions)
    print(json.dumps({"days": a.days, "hosts": stats, "over_limit": bad}, ensure_ascii=False))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
