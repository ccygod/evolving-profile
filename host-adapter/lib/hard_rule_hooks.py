"""C4：使用说明里的硬规则 -> 能否改由钩子机械检查（只盘点与告警，不装钩子、不拦截）。

- ``inventory(text)``：从使用说明里抽出含"必须/不得/不能/不要"的句子，按能否机械检查分成
  hookable（工具调用参数或顺序即可判定）与 judgement（要读懂内容才能判，留给模型）。
- ``check_ep_call(tool, args)``：第一条候选的告警版检查——EP 记忆工具调用没带本轮 check_id。
  只返回告警列表，永不抛异常、永不拦截；由调用方决定记日志还是忽略。
"""
from __future__ import annotations

import re

HARD = re.compile(r"(必须|不得|不能|不要|禁止)")
# 能从一次工具调用的名字/参数/前后顺序机械判定的规则特征 -> 候选检查名
HOOKABLE = (
    (re.compile(r"check_id"), "ep_call_has_check_id"),
    (re.compile(r"必须调用 user_preference|user_preference.*(不能|不得).*(user_recall|本地文件)"), "preference_question_uses_user_preference"),
    (re.compile(r"(user_recall|user_research).*(升级|返回为空)"), "empty_recall_escalates_once"),
    (re.compile(r"read_source"), "key_claim_has_read_source"),
    (re.compile(r"refresh_runtime_guidance"), "failure_followed_by_refresh"),
    (re.compile(r"channels_skipped"), "multi_route_declares_skipped_channels"),
)
EP_TOOLS = frozenset({"user_recall", "user_research", "user_preference", "agent_recall", "agent_research", "read_research",
                      "read_source", "find_sources", "read_scenario_summary", "search_scenario_summary", "ep_find", "ep_read"})
CHECK_ID = re.compile(r"^[0-9a-f]{32}$")


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[。！？\n])", str(text or ""))
    return [p.strip(" -\n") for p in parts if p.strip(" -\n")]


def inventory(text: str) -> list[dict]:
    rows = []
    for sentence in _sentences(text):
        if not HARD.search(sentence):
            continue
        check = next((name for pattern, name in HOOKABLE if pattern.search(sentence)), None)
        rows.append({"rule": sentence[:200], "class": "hookable" if check else "judgement", "candidate_check": check})
    return rows


def check_ep_call(tool: str, args: dict | None) -> list[str]:
    """告警版：EP 记忆工具调用缺本轮 check_id 或格式不对。返回告警文字列表（空=无告警）。"""
    try:
        if str(tool or "") not in EP_TOOLS:
            return []
        value = str((args or {}).get("check_id") or "").strip()
        if not value:
            return [f"{tool} 调用没带本轮 check_id（使用说明要求每次调用带上）"]
        if not CHECK_ID.match(value):
            return [f"{tool} 的 check_id 不是 32 位十六进制"]
        return []
    except Exception:  # noqa: BLE001
        return []
