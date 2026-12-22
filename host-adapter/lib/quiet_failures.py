"""出错但不能打断主流程的地方，统一在这里留一条记录。

召回、注入、写入的很多步骤“失败了也要继续”：排布失败就用原排布，偏好取不到就不给偏好。以前这些地方直接 pass，
结果某一步坏上几周，外面看到的仍是“成功”。现在照样继续，但写一行到 audit/quiet-failures.jsonl，
由 scripts/ep-health-watch.py 的 quiet_failures 检查按位置汇总报警。

    except Exception as quiet_exc:
        _note_quiet("recall.publish_injection", quiet_exc)

只记异常类型、出错位置和截短的消息，不记提问或记忆正文。本函数永不抛错。
"""
from __future__ import annotations

import json
import os
import sys
import time
from collections import Counter

try:
    from . import ep_paths
except ImportError:  # 被 claude-code/ 按路径加载时没有包
    ep_paths = None

FILE_NAME = "quiet-failures.jsonl"
MAX_BYTES = 1_000_000          # 满了换到 .1，总量有上限
MAX_PER_PROCESS = 20           # 常驻进程里同一处反复失败，记够就停，避免刷屏
_SEEN: Counter = Counter()


def log_path():
    if os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules:
        return None  # 测试里故意制造的失败不进真实记录
    root = ep_paths.audit_root() if ep_paths else os.path.join(
        os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or os.path.expanduser("~/.evolving-profile"), "audit")
    return os.path.join(str(root), FILE_NAME)


def note(where: str, exc: BaseException, *, expected: tuple = ()) -> None:
    """记一条。expected：在这里属于正常情况的异常类型（例如可选组件没装），不记。"""
    try:
        if expected and isinstance(exc, expected):
            return
        _SEEN[where] += 1
        path = log_path()
        if path is None or _SEEN[where] > MAX_PER_PROCESS:
            return
        tb, at = exc.__traceback__, ""
        while tb is not None:
            at = f"{os.path.basename(tb.tb_frame.f_code.co_filename)}:{tb.tb_lineno}"
            tb = tb.tb_next
        row = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "where": where, "error": type(exc).__name__,
               "message": str(exc)[:160], "raised_at": at}
        synthetic = os.environ.get("EP_SYNTHETIC_TYPE")
        if synthetic:
            row["synthetic"] = synthetic[:40]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path) and os.path.getsize(path) > MAX_BYTES:
            os.replace(path, path + ".1")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8", "replace"))
        finally:
            os.close(fd)
    except Exception:  # ratchet: 记录本身失败时无处可记，也不能影响主流程
        return
