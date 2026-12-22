"""钩子总时限：宿主到点会直接杀掉钩子，已写出的内容也一起作废，所以必须自己先收尾。

宿主上限（秒）：Codex 30、Antigravity 桥接内层 25、Claude 桥接内层 60（SessionStart 分别是 15 / 12 / 8）。
这里给每个宿主一个留了余量的总预算，检索只能用"剩余时间减去组包余量"；到点还没输出，由看门狗先把
入口指引和"本轮没查成"的告知写出去，再退出进程。

开关：EVOLVING_PROFILE_HOOK_BUDGET_SECONDS（秒；设 0 关闭总时限，回到只看单次请求超时）。
"""
from __future__ import annotations

import os
import sys
import threading
import time

ENV_BUDGET = "EVOLVING_PROFILE_HOOK_BUDGET_SECONDS"
RECALL_SECONDS = {"codex": 24.0, "antigravity": 20.0, "claude-desktop": 45.0, "claude-cli": 45.0, "claude-code": 45.0}
SESSION_SECONDS = {"codex": 12.0, "antigravity": 9.5, "claude-desktop": 6.5, "claude-cli": 6.5, "claude-code": 6.5}
# 其他宿主的上限没有登记：Trae 走与 Codex 同样的 30 秒量级，按最紧的一档算不会超
DEFAULT_RECALL_SECONDS, DEFAULT_SESSION_SECONDS = 24.0, 9.5
ASSEMBLY_RESERVE = 3.0   # 检索之后组包、限长、写回执（中位 1.7 秒，P90 2.8 秒）
MIN_RETRIEVAL = 1.0      # 剩得比这还少就不发请求，直接告知没查成
EXIT_GRACE = 2.0         # 输出已写完但回执卡住时，再等这么久就退出：进程不结束，宿主会当成超时丢掉输出


def budget_seconds(host: str, event: str = "recall", env=None) -> float | None:
    env = os.environ if env is None else env
    raw = str(env.get(ENV_BUDGET) or "").strip()
    if raw:
        try:
            value = float(raw)
            return value if value > 0 else None
        except ValueError:
            pass
    key = str(host or "").casefold()
    if event == "session":
        return SESSION_SECONDS.get(key, DEFAULT_SESSION_SECONDS)
    return RECALL_SECONDS.get(key, DEFAULT_RECALL_SECONDS)


class HookBudget:
    def __init__(self, seconds: float | None, started: float | None = None, clock=time.monotonic):
        self.clock = clock
        self.started = clock() if started is None else started
        self.seconds = seconds
        self._timer = None

    def remaining(self) -> float:
        if self.seconds is None:
            return float("inf")
        return self.seconds - (self.clock() - self.started)

    def retrieval_seconds(self, reserve: float = ASSEMBLY_RESERVE) -> float:
        """检索最多还能用多久。"""
        return max(0.0, self.remaining() - reserve)

    def cap(self, timeout: float, reserve: float = ASSEMBLY_RESERVE) -> float:
        """把一次请求的超时压进剩余时间；不够 MIN_RETRIEVAL 时返回 0，表示别发了。"""
        left = self.retrieval_seconds(reserve)
        if left < MIN_RETRIEVAL:
            return 0.0
        return min(float(timeout), left)

    def watch(self, emit_fallback, *, exit_process=os._exit) -> None:
        """到点调 emit_fallback()（它自己判断是否已输出过），再给 EXIT_GRACE 秒收尾，然后结束进程。"""
        if self.seconds is None:
            return

        def fire():
            try:
                emit_fallback()
            except Exception as error:  # noqa: BLE001
                print(f"[Evolving Profile] hook deadline fallback failed: {type(error).__name__}", file=sys.stderr)
            time.sleep(EXIT_GRACE)
            print("[Evolving Profile] hook deadline reached, exiting", file=sys.stderr)
            sys.stderr.flush()
            exit_process(0)

        self._timer = threading.Timer(max(0.0, self.remaining()), fire)
        self._timer.daemon = True
        self._timer.start()

    def cancel(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
