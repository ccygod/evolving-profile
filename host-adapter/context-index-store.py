#!/usr/bin/env python3
"""Inspect, import, export or roll back the scenario summary index store.

status            which file is the truth, row counts, last import/merge
migrate           import context-index.json now (also returns to SQLite after a rollback)
export --output   write the current content as one JSON document; nothing else changes
rollback          write context-index.json and make it the truth until the next migrate
"""
import argparse
import json
import os

from lib import context_index_store as store
from lib.context_summary import migrate_context_index, rollback_context_index


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('action', choices=('status', 'migrate', 'export', 'rollback'))
    parser.add_argument('--index', default=os.environ.get('EVOLVING_PROFILE_CONTEXT_INDEX')
                        or os.path.expanduser('~/.evolving-profile/context/context-index.json'))
    parser.add_argument('--output')
    args = parser.parse_args()
    if args.action == 'export' and not args.output:
        parser.error('export requires --output')
    try:
        result = {'status': lambda: store.status(args.index), 'migrate': lambda: migrate_context_index(args.index),
                  'export': lambda: store.export_json(args.index, args.output),
                  'rollback': lambda: rollback_context_index(args.index)}[args.action]()
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
