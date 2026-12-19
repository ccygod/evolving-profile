#!/usr/bin/env python3
"""人工体检待测队列（命令行；与 MCP 工具 human_checkup 同一份实现）。

  ep checkup status [--json]                         当前待测条数、颜色、各条入队理由与等待天数
  ep checkup prompt [编号… | all]                    打印可复制的提示词（不写编号 = 全部待测项）
  ep checkup start  编号… | all [--host H] [--json]  领题（状态变“进行中”），输出题包
  ep checkup submit 编号 --answers '{"q1":"A"}' [--comment 评语] [--live JSON] [--host H]
  ep checkup apply  编号 题号 [--host H]             执行提交结果里标了 auto 的改善（撤销修订 / 记为历史习惯 / 恢复被换掉的记忆）
  ep checkup undo   编号 题号 [--host H]             同 apply（旧名字）
  ep checkup complete 编号 --summary 改善摘要 [--host H]
  ep checkup show   编号                             看一条历史记录（题目、答案、改善摘要）
  ep checkup scan   [--dry-run]                      按分诊规则读事件源入队（每日检查会自动跑）
  ep checkup estimate [--days 28]                    只读估算：按现有数据每周大约会入队几条
  ep checkup freq   [--json]                         各规则当前入队比例档位（类别频率状态机）
  ep checkup freq-reset [规则… | all] --reason 原因   手动复位到全部入队（相关提示词有大改时用）

不是闸门：队列只是提醒和记录，不拦任何自动流程。总开关 EP_HUMAN_CHECKUP（默认开）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
for _p in (str(HERE), str(HERE / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import human_checkup as hc  # noqa: E402


def _host(value: str | None) -> str:
    return value or os.environ.get("EVOLVING_PROFILE_HOST_ID") or "cli"


def _out(value, as_json: bool = True) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def _status_text(view: dict) -> str:
    color = {"green": "绿", "orange": "橙", "red": "红"}.get(view.get("color"), view.get("color"))
    lines = [f"待测 {view['count']} 条（{color}）；本周已入队 {view['week_used']}/{view['weekly_cap']} 条、"
             f"{view.get('week_questions', 0)}/{view.get('weekly_question_cap', 0)} 题"]
    for item in view["items"]:
        lines.append(f"  {item['id']}  [{item['category_label']}] 等了 {item['wait_days']} 天  {len(item.get('questions') or [])} 题  "
                     f"{item['reason']}  ({item['status']})")
    claim = view.get("claim") or {}
    if claim.get("left_items"):
        lines.append(f"一次最多领 {view.get('max_questions_per_claim')} 题：这次领 {claim.get('questions')} 题，"
                     f"还剩 {claim['left_items']} 条（{claim.get('left_questions')} 题）下次再清")
    return "\n".join(lines)


def _freq_text(view: dict) -> str:
    if not view.get("enabled"):
        return "类别频率状态机已关闭：各规则全部入队"
    lines = ["规则 / 当前入队比例 / 连续一致 / 降频后最近不一致"]
    for rid, row in view["rules"].items():
        lines.append(f"  {rid}: {row['label']}（第 {row['level'] + 1}/{len(row['levels'])} 档）  {row['streak']}/{row['step']}  {row['recent_disagree']}")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", help="状态根（默认 EVOLVING_PROFILE_STATE_ROOT 或 ~/.evolving-profile）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    st = sub.add_parser("status")
    st.add_argument("--json", action="store_true")
    pr = sub.add_parser("prompt")
    pr.add_argument("ids", nargs="*")
    sa = sub.add_parser("start")
    sa.add_argument("ids", nargs="+")
    sa.add_argument("--host")
    sa.add_argument("--json", action="store_true")
    sb = sub.add_parser("submit")
    sb.add_argument("item_id")
    sb.add_argument("--answers", required=True, help='JSON，如 {"q1":"A","q2":{"choice":"B","note":"补充"}}')
    sb.add_argument("--comment", default="")
    sb.add_argument("--live", help="现场补测题 JSON 数组")
    sb.add_argument("--host")
    for name in ("apply", "undo"):
        un = sub.add_parser(name)
        un.add_argument("item_id")
        un.add_argument("qid")
        un.add_argument("--host")
    co = sub.add_parser("complete")
    co.add_argument("item_id")
    co.add_argument("--summary", required=True)
    co.add_argument("--host")
    sh = sub.add_parser("show")
    sh.add_argument("item_id")
    sc = sub.add_parser("scan")
    sc.add_argument("--dry-run", action="store_true")
    es = sub.add_parser("estimate")
    es.add_argument("--days", type=int, default=28)
    fq = sub.add_parser("freq")
    fq.add_argument("--json", action="store_true")
    fr = sub.add_parser("freq-reset")
    fr.add_argument("rules", nargs="*")
    fr.add_argument("--reason", default="手动复位（相关提示词有大改）")
    a = ap.parse_args(argv)
    root = Path(a.root).expanduser() if a.root else None
    try:
        if a.cmd == "status":
            view = hc.overview(root)
            if a.json:
                _out(view)
            else:
                print(_status_text(view))
        elif a.cmd == "prompt":
            data = hc._load_queue(root)
            items = [i for i in data["items"] if i.get("status") in ("pending", "in_progress")]
            if a.ids and a.ids != ["all"]:
                items = [i for i in items if i["id"] in a.ids]
            cap = int((hc.load_config().get("queue") or {}).get("max_questions_per_claim", 10))
            chosen, rest = hc.select_for_claim(items, cap)
            print(hc.prompt_for(chosen, remaining=rest) if chosen else "没有待测项。")
        elif a.cmd == "start":
            ids = "all" if a.ids == ["all"] else a.ids
            res = hc.start(ids, host=_host(a.host), root=root)
            _out(res if a.json else {k: res[k] for k in ("count", "items", "next")})
        elif a.cmd == "submit":
            _out(hc.submit(a.item_id, json.loads(a.answers), comment=a.comment, live=json.loads(a.live) if a.live else None,
                           host=_host(a.host), root=root))
        elif a.cmd in ("apply", "undo"):
            _out(hc.apply_followup(a.item_id, a.qid, host=_host(a.host), root=root))
        elif a.cmd == "complete":
            _out(hc.complete(a.item_id, a.summary, host=_host(a.host), root=root))
        elif a.cmd == "show":
            _out(hc.history_record(a.item_id, root) or {"ok": False, "error": "not found"})
        elif a.cmd == "scan":
            _out(hc.scan(root, write=not a.dry_run))
        elif a.cmd == "estimate":
            _out(hc.estimate(root, days=a.days))
        elif a.cmd == "freq":
            view = hc.frequency_view(root)
            _out(view) if a.json else print(_freq_text(view))
        elif a.cmd == "freq-reset":
            _out(hc.freq_reset(a.rules if a.rules and a.rules != ["all"] else "all", reason=a.reason, root=root))
    except hc.CheckupError as exc:
        _out({"ok": False, "error": str(exc)})
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
