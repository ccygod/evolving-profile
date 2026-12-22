"""可选环节每次成没成，记一行；连续几天一次都没成过，巡检就告警。

quiet_failures 只看得见抛出来的异常。“没配置”“没有可用上下文”这类环节是正常返回一个失败结果，再悄悄改用备用办法，
外面看不出来：2026-12 发现提问补全模型因为配置文件改名，至少 13 天、725 次没有成功过一次。

    note("recall.xxx", ok, reason)
    note_receipt("recall", receipt)     # 回执里凡是带 ok: true/false 的环节都记，新加的环节自动纳入

由 scripts/ep-health-watch.py 的 never_succeeds 检查读取。只记名字、成败和原因代码，不记正文。永不抛错。
"""
from __future__ import annotations

import json
import os
import time

from . import quiet_failures

FILE_NAME = "feature-outcomes.jsonl"
MAX_BYTES = 1_000_000


def note(feature: str, ok: bool, reason: str = "", *, path: str | None = None) -> None:
    try:
        if path is None:
            base = quiet_failures.log_path()  # 测试里返回 None：不进真实记录
            if base is None:
                return
            path = os.path.join(os.path.dirname(base), FILE_NAME)
        row = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "feature": feature, "ok": bool(ok)}
        if not ok:
            row["reason"] = str(reason or "")[:80]
        if os.environ.get("EP_SYNTHETIC_TYPE"):
            row["synthetic"] = os.environ["EP_SYNTHETIC_TYPE"][:40]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path) and os.path.getsize(path) > MAX_BYTES:
            os.replace(path, path + ".1")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8", "replace"))
        finally:
            os.close(fd)
    except Exception as exc:
        quiet_failures.note("feature_outcomes.note", exc)


def note_receipt(prefix: str, receipt, *, path: str | None = None, depth: int = 3) -> None:
    """Every step in a nested receipt that carries a boolean ``ok``."""
    if not isinstance(receipt, dict):
        return
    if isinstance(receipt.get("ok"), bool):
        note(prefix, receipt["ok"], receipt.get("reason") or receipt.get("error") or "", path=path)
    if depth:
        for key, value in receipt.items():
            if isinstance(value, dict):
                note_receipt(f"{prefix}.{key}", value, path=path, depth=depth - 1)
