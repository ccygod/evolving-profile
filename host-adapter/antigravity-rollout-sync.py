#!/usr/bin/env python3
"""Convert settled Antigravity transcripts into rollouts the Scenario Summary worker reads.

Reads ~/.gemini/antigravity/brain/*/.system_generated/logs/transcript[_full].jsonl (never writes there) and
writes ~/.evolving-profile/antigravity/rollouts/. Prints one JSON line of counts by outcome.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import antigravity_rollout  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--brain', default=str(antigravity_rollout.BRAIN))
    parser.add_argument('--root', default=str(antigravity_rollout.ROOT))
    parser.add_argument('--settle', type=float, default=antigravity_rollout.SETTLE)
    args = parser.parse_args()
    counts = antigravity_rollout.sync(Path(args.brain), Path(args.root), settle=args.settle)
    print(json.dumps({'schema': 'evolving-profile.antigravity-rollout-sync.v1', 'counts': counts}, ensure_ascii=False))
    return 1 if any(key.startswith('error') for key in counts) else 0


if __name__ == '__main__':
    sys.exit(main())
