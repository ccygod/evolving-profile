#!/usr/bin/env python3
"""修订血缘与观察期命令行（lib/revision_lineage.py、lib/revision_watch.py）。

  revision-lineage.py list [--limit 30]              最近登记的修订：编号、类别、目标、生效窗、观察状态（只读）
  revision-lineage.py preview <修订编号|提交号>       预演：撤销它会影响多少后代、各是什么类别（只读，不改任何东西）
  revision-lineage.py status                         观察开关、各状态计数、最近的回滚 / 影子记录、待重建数（只读）
  revision-lineage.py verified <文档键>              某篇文档已验证的版本与“上一个验证过的版本”（只读；文档键形如 kb:<挂载>:<相对路径>）
  revision-lineage.py tick                           立即巡检一次观察中的修订（按开关：off 不动、shadow 只记录、on 真回滚）
  revision-lineage.py restore <修订编号>             恢复一次自动回滚（倒序 revert 回滚提交、解除抑制、清掉这次的后代标记）

平时不需要手动运行：知识平面的自动生效检查（检索前、控制台轮询、每晚刷新）会按 tick_minutes 节流巡检。
--state-root 指向状态目录（默认 EVOLVING_PROFILE_STATE_ROOT 或 ~/.evolving-profile）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(state_root: str | None):
    if state_root:
        os.environ["EVOLVING_PROFILE_STATE_ROOT"] = str(Path(state_root).expanduser())
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    sys.path.insert(0, str(HERE))
    from lib import knowledge_plane as kp  # noqa: E402
    from lib import revision_lineage as rl  # noqa: E402
    from lib import revision_watch as rw  # noqa: E402
    return kp, rl, rw


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--state-root")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("list")
    p.add_argument("--limit", type=int, default=30)
    p = sub.add_parser("preview")
    p.add_argument("ref")
    sub.add_parser("status")
    p = sub.add_parser("verified")
    p.add_argument("target")
    sub.add_parser("tick")
    p = sub.add_parser("restore")
    p.add_argument("rev")
    args = ap.parse_args(argv)
    kp, rl, rw = _load(args.state_root)
    out: object
    if args.cmd == "list":
        revs = sorted(rl.load(kp).values(), key=lambda r: r.get("effective_from") or "")[-args.limit:]
        out = [{k: r.get(k) for k in ("rev", "kind", "target", "commit", "effective_from", "effective_to", "status", "last_status")} for r in revs]
    elif args.cmd == "preview":
        ref = args.ref
        if not ref.startswith("rev-"):
            hit = rl.find_by_commit(rl.load(kp), ref)
            ref = hit[0]["rev"] if hit else ref
        out = rl.preview(kp, ref, kp.load_config())
    elif args.cmd == "status":
        out = rw.status_summary(kp)
    elif args.cmd == "verified":
        out = {"versions": rw.verified_versions(kp, args.target), "last_verified": rw.last_verified(kp, args.target)}
    elif args.cmd == "tick":
        out = rw.tick(kp)
    else:
        out = rw.restore(kp, args.rev, host="console")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
