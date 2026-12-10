#!/usr/bin/env python3
"""Write settled WorkBuddy / Trae / Doubao Sessions from the EP event ledger as rollouts for Scenario Summaries.

Read-only on ``ep_events.events``; writes ~/.evolving-profile/host-rollouts/<host>/. Prints one JSON line.
The ledger DSN comes from EVOLVING_PROFILE_API_DATABASE_URL (or --dsn), as for the other v6 jobs.
"""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import ledger_rollout  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dsn', default=os.environ.get('EVOLVING_PROFILE_API_DATABASE_URL') or os.environ.get('EP_PG_URL'))
    parser.add_argument('--base', default=str(ledger_rollout.BASE))
    parser.add_argument('--host', action='append', dest='hosts', choices=sorted(ledger_rollout.HOSTS))
    parser.add_argument('--settle', type=float, default=ledger_rollout.SETTLE)
    args = parser.parse_args()
    if not args.dsn:
        print(json.dumps({'status': 'skipped', 'reason': 'ledger_dsn_missing'}))
        return 0
    try:
        import psycopg
    except ImportError:
        import psycopg2 as psycopg
    conn = psycopg.connect(args.dsn)
    try:
        conn.cursor().execute('SET default_transaction_read_only = on')
        counts = ledger_rollout.sync(conn, base=Path(args.base), hosts=args.hosts, settle=args.settle)
    finally:
        conn.close()
    print(json.dumps({'schema': 'evolving-profile.ledger-rollout-sync.v1', 'counts': counts}, ensure_ascii=False))
    return 1 if any(':error' in key for key in counts) else 0


if __name__ == '__main__':
    sys.exit(main())
