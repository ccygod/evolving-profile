#!/usr/bin/env python3
"""霸榜巡检：哪些情景条目不论问什么都挤进前 5 名，正文却很短。

用你最近的真实提问（prompt-ingress 里 prompt_origin=user_direct 的记录）逐条跑一遍情景搜索，
统计每个条目进前 5 名的次数。一条正文很短的条目若在大量不相干的提问里都排进前 5，
通常是测试会话、空会话或摘要失败的残留。只读、不调用大模型、不改任何数据。

用法：scenario-hub-audit.py [--queries 200] [--share 0.05] [--short 120] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib.context_summary import read_context_index  # noqa: E402
from lib.scope_hypotheses import search_contexts  # noqa: E402


def recent_user_prompts(ingress: Path, limit: int) -> list[str]:
    prompts, seen = [], set()
    try:
        lines = ingress.read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError:
        return []
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get('prompt_origin') != 'user_direct':
            continue
        text = str(row.get('prompt_preview') or row.get('prompt') or '').strip()
        if len(text) < 4 or text in seen:
            continue
        seen.add(text)
        prompts.append(text[:300])
        if len(prompts) >= limit:
            break
    return prompts


def summary_length(row: dict) -> int:
    summary = row.get('summary') or {}
    if not isinstance(summary, dict):
        return len(str(summary))
    return max((len(str(v or '')) for v in summary.values()), default=0)


def audit(index: dict, prompts: list[str], *, share: float, short: int) -> dict:
    rows = {}
    for kind in ('sessions', 'projects'):
        for row in index.get(kind) or []:
            if isinstance(row, dict):
                key = row.get('session_id') or row.get('project_key')
                if key:
                    rows[key] = row
    top5, ran = Counter(), 0
    for prompt in prompts:
        try:
            items = search_contexts(index, prompt, limit=5)['items']
        except ValueError:
            continue
        ran += 1
        for item in items:
            key = item.get('session_id') or item.get('project_key')
            if key:
                top5[key] += 1
    flagged = []
    for cid, hits in top5.most_common():
        if not ran or hits / ran < share:
            break
        row = rows.get(cid) or {}
        length = summary_length(row)
        if length <= short:
            flagged.append({'key': cid, 'session_id': row.get('session_id'), 'top5_hits': hits,
                            'top5_share': round(hits / ran, 3), 'summary_chars': length,
                            'status': row.get('status'), 'title': str(row.get('title') or (row.get('summary') or {}).get('compact') or '')[:80]})
    return {'queries': ran, 'share_threshold': share, 'short_chars': short, 'flagged': flagged,
            'busiest': [{'key': c, 'top5_hits': n, 'summary_chars': summary_length(rows.get(c) or {})} for c, n in top5.most_common(10)]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--state-root', default=os.environ.get('EVOLVING_PROFILE_STATE_ROOT') or str(Path.home() / '.evolving-profile'))
    parser.add_argument('--queries', type=int, default=200)
    parser.add_argument('--share', type=float, default=0.05, help='进前 5 名的提问占比达到多少才算霸榜')
    parser.add_argument('--short', type=int, default=120, help='摘要最长一级不超过多少字算“短”')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    state = Path(args.state_root).expanduser()
    prompts = recent_user_prompts(state / 'audit' / 'prompt-ingress.jsonl', args.queries)
    result = audit(read_context_index(state / 'context' / 'context-index.json'), prompts, share=args.share, short=args.short)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    print(f"用 {result['queries']} 条真实提问跑情景搜索；进前 5 名占比 ≥ {args.share:.0%} 且摘要 ≤ {args.short} 字的条目：")
    for row in result['flagged']:
        print(f"  {row['top5_share']:.0%}  {row['summary_chars']:>4} 字  {row['status']}  {row['session_id']}  {row['title']}")
    if not result['flagged']:
        print('  无。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
