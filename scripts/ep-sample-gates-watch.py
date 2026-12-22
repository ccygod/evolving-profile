#!/usr/bin/env python3
"""样本门槛每日检查：记下各门当天的数值、写当前快照，到线或卡住时发一条本机通知。

    ep-sample-gates-watch.py [--no-notify] [--print] [--dry-run] [--root 状态根]

- 历史：<状态根>/state/sample-gates-history.jsonl，一天一行（同一天重跑覆盖当天那行），只留最近 180 天；
  门槛计算模块（status/sample_gates.py）用它算近 7 天的速度和预计到线日期。
- 快照：<状态根>/state/sample-gates.json（各门进度 + 通知记录）。
- 通知（与 ep-health-watch.py 同样用 osascript 发本机通知）：
  * 某道门第一次从“未到线”变成“到线”：通知一次，说清哪项功能可以启用了；同一道门只通知一次。
    第一次运行时已经到线的门只记下、不通知（没有“从未到线变成到线”的过程）。
  * 某道未到线的门连续 7 天没有任何增长：通知一次“这项卡住了”和原因；每道门每 14 天最多一次。
- 只记录和提醒，不执行任何 auto_action，不打开任何开关。--dry-run 只算不写、不通知。
- 顺带跑人工体检待测队列的分诊（host-adapter/lib/human_checkup.py）：按分诊规则表把需要用户亲自判断的事入队、
  处理过期条目；有新条目或队列变红时发一条本机通知。总开关 EP_HUMAN_CHECKUP=off 时跳过。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HISTORY_KEEP_DAYS = 180
STALL_RENOTIFY_DAYS = 14


def _import_sample_gates():
    here = Path(__file__).resolve().parent
    root = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or (Path.home() / ".evolving-profile"))
    runtime = Path(os.environ.get("EVOLVING_PROFILE_RUNTIME_ROOT") or (root / "runtime"))
    # 仓库里在 scripts/ 的兄弟目录 status/；装好后脚本在 <状态根>/bin，模块在 <状态根>/runtime/status
    for candidate in (here.parent / "status", runtime / "status"):
        if (candidate / "sample_gates.py").exists():
            if str(candidate) not in sys.path:
                sys.path.insert(0, str(candidate))
            break
    import sample_gates  # noqa: E402
    return sample_gates


def notify(title: str, message: str) -> None:
    """与 ep-health-watch.py 的 notify 同一做法；没有 osascript（非 macOS）时静默跳过。"""
    if not shutil.which("osascript"):
        return
    esc = lambda s: s.replace("\\", " ").replace('"', "'")[:230]  # noqa: E731
    subprocess.run(["osascript", "-e", f'display notification "{esc(message)}" with title "{esc(title)}"'],
                   capture_output=True, timeout=15)


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def merge_history(history: list[dict], row: dict, today: dt.date, keep_days: int = HISTORY_KEEP_DAYS) -> list[dict]:
    """当天那行覆盖旧的同一天，丢掉 keep_days 天以前的。"""
    cutoff = (today - dt.timedelta(days=keep_days)).isoformat()
    rows = [r for r in history if r.get("day") != row["day"] and str(r.get("day")) > cutoff]
    rows.append(row)
    return sorted(rows, key=lambda r: r["day"])


def decide(result: dict, previous: dict | None, today: dt.date) -> tuple[list[dict], list[dict], dict]:
    """决定这次要通知哪些门。返回（新到线的门，卡住的门，更新后的通知记录）。"""
    notified = {k: dict(v) for k, v in ((previous or {}).get("notified") or {}).items() if isinstance(v, dict)}
    prev_state = {g["id"]: g.get("state") for g in (previous or {}).get("gates") or [] if isinstance(g, dict) and g.get("id")}
    first_run = previous is None
    reached, stalled = [], []
    for gate in result["gates"]:
        mark = notified.setdefault(gate["id"], {})
        if gate["state"] == "reached":
            if mark.get("reached_at"):
                continue
            mark["reached_at"] = today.isoformat()
            if first_run or prev_state.get(gate["id"]) == "reached":
                mark["reached_silently"] = True  # 第一次运行就已到线：只记下，不算“从未到线变成到线”
            else:
                reached.append(gate)
            continue
        if gate.get("stalled_7d") and gate.get("threshold") is not None and gate.get("current") is not None:
            last = mark.get("stalled_notified_at")
            if last:
                try:
                    if (today - dt.date.fromisoformat(last)).days < STALL_RENOTIFY_DAYS:
                        continue
                except ValueError:
                    pass
            mark["stalled_notified_at"] = today.isoformat()
            stalled.append(gate)
    return reached, stalled, {k: v for k, v in notified.items() if v}


def reached_message(gates: list[dict]) -> tuple[str, str]:
    if len(gates) == 1:
        g = gates[0]
        return (f"EP：{g['title']}的样本够了",
                f"{g['prd']}「{g['title']}」已到线（{g['current']}/{g['threshold']} {g['unit']}），可以启用：{g['what_it_unlocks']}")
    names = "、".join(f"{g['prd']}「{g['title']}」" for g in gates)
    return (f"EP：{len(gates)} 项功能的样本够了", f"{names} 已到线，可以启用了。详情见控制台“样本门槛进度”。")


def stalled_message(gates: list[dict]) -> tuple[str, str]:
    if len(gates) == 1:
        g = gates[0]
        return (f"EP：{g['title']}卡住了",
                f"{g['prd']}「{g['title']}」连续 7 天没有新增（{g['current']}/{g['threshold']} {g['unit']}）：{g.get('blocked_reason') or '原因未知'}")
    names = "、".join(f"{g['prd']}「{g['title']}」" for g in gates)
    return (f"EP：{len(gates)} 项功能的样本卡住了", f"{names} 连续 7 天没有新增。原因见控制台“样本门槛进度”。")


def run(root: Path, *, today: dt.date | None = None, send=notify, write: bool = True, notify_enabled: bool = True) -> dict:
    sg = _import_sample_gates()
    today = today or dt.date.today()
    history_path = root / sg.HISTORY_REL
    snapshot_path = root / sg.SNAPSHOT_REL
    history = sg.load_history(history_path)
    result = sg.collect(root, history=history, today=today)
    previous = _read_json(snapshot_path, None)
    if previous is not None and not isinstance(previous, dict):
        previous = None
    reached, stalled, notified = decide(result, previous, today)
    sent = []
    if notify_enabled and write:
        for gates, fmt in ((reached, reached_message), (stalled, stalled_message)):
            if gates:
                title, message = fmt(gates)
                try:
                    send(title, message)
                    sent.append(title)
                except Exception as exc:  # 通知失败不影响记账
                    print(f"通知没有发出：{type(exc).__name__}: {str(exc)[:120]}", file=sys.stderr)
    if write:
        rows = merge_history(history, sg.history_row(result), today)
        _write_atomic(history_path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
        snapshot = {**result, "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "notified": notified}
        _write_atomic(snapshot_path, json.dumps(snapshot, ensure_ascii=False, indent=2))
    checkup = checkup_step(root, send=send, write=write, notify_enabled=notify_enabled, sent=sent)
    return {"day": result["day"], "summary": result["summary"], "newly_reached": [g["id"] for g in reached],
            "stalled_notified": [g["id"] for g in stalled], "notifications_sent": sent, "written": write,
            "gates": result["gates"], "checkup": checkup}


def _import_human_checkup():
    here = Path(__file__).resolve().parent
    root = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or (Path.home() / ".evolving-profile"))
    runtime = Path(os.environ.get("EVOLVING_PROFILE_RUNTIME_ROOT") or (root / "runtime"))
    for candidate in (here.parent / "host-adapter", runtime / "host-adapter"):
        if (candidate / "lib" / "human_checkup.py").exists():
            if str(candidate) not in sys.path:
                sys.path.insert(0, str(candidate))
            break
    from lib import human_checkup  # noqa: E402
    return human_checkup


def checkup_step(root: Path, *, send=notify, write: bool = True, notify_enabled: bool = True, sent: list | None = None) -> dict:
    """人工体检待测队列的每日一步：按分诊规则读事件源入队、处理过期，必要时发一条本机通知。

    总开关 EP_HUMAN_CHECKUP=off 时什么都不做；任何异常都只记下，不影响样本门槛记账。"""
    try:
        hc = _import_human_checkup()
        if not hc.enabled():
            return {"enabled": False}
        report = hc.scan(root, write=write)
        if write and notify_enabled:
            message = hc.daily_notice(root, report)
            if message:
                try:
                    send(*message)
                    if sent is not None:
                        sent.append(message[0])
                except Exception as exc:  # 通知失败不影响记账
                    print(f"通知没有发出：{type(exc).__name__}: {str(exc)[:120]}", file=sys.stderr)
        return {k: report.get(k) for k in ("queued", "merged", "dropped", "expired", "calibration", "considered", "would_queue") if k in report}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--no-notify", action="store_true", help="照常记账，但不发本机通知")
    ap.add_argument("--print", action="store_true", help="打印全部门的进度")
    ap.add_argument("--dry-run", action="store_true", help="只算，不写历史与快照、不发通知")
    ap.add_argument("--root", help="状态根（默认 EVOLVING_PROFILE_STATE_ROOT 或 ~/.evolving-profile）")
    args = ap.parse_args(argv)
    root = Path(args.root or os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or (Path.home() / ".evolving-profile")).expanduser()
    out = run(root, write=not args.dry_run, notify_enabled=not args.no_notify)
    if not args.print:
        out = {k: v for k, v in out.items() if k != "gates"}
    print(json.dumps(out, ensure_ascii=False, indent=2 if args.print else None))
    return 0


if __name__ == "__main__":
    sys.exit(main())
