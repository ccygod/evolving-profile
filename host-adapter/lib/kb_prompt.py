"""知识库提醒看什么：只看用户自己的话，推荐文章时不推杂项。

2026-12-24 对 168 次提醒逐条核对：26 次是后台任务通知或压缩摘要，不是提问；推荐的三篇里常有说明书、
被退回的提案和原始素材，因为“EP知识库”这几个点名用的字也参加了搜索。
"""
from __future__ import annotations

import re

try:
    from . import prompt_scope
except ImportError:
    import prompt_scope  # type: ignore

# 整条都是宿主写的：续接摘要、子智能体回报、技能正文
_HOST_WRITTEN = re.compile(r"\A\s*(?:<(?:task-notification|agent-message|teammate-message|side-sessions-event|ci-monitor-event|artifact-content-authored-by-others)\b"
                           r"|\[SYSTEM NOTIFICATION|Stop hook feedback|Base directory for this skill|This session is being continued from)")
_HOST_BLOCK = re.compile(r"<(system-reminder|task-notification|agent-message|teammate-message|side-sessions-event|ci-monitor-event)\b.*?(?:</\1>|\Z)", re.S)
_NAMING = re.compile(r"EP\s*(?:的)?(?:知识库|系统)|个人知识库|知识库|https?://\S+|</?pasted_content[^>]*>", re.I)
_ASIDE = re.compile(r"(^|/)(raw|inbox|archive|提案档案|[^/]*归档[^/]*)/|(^|/)(AGENTS|CLAUDE|README|INDEX)\.md$", re.I)


def own_words(prompt: str) -> str:
    """用户自己的话；整条都是系统消息或只有粘贴材料时为空。口述稿常放在粘贴框里，照样算他说的。"""
    text = str(prompt or "")
    if _HOST_WRITTEN.match(text):
        return ""
    return prompt_scope.scope(_HOST_BLOCK.sub("\n", text)).own


def topic(own: str) -> str:
    """去掉点名用的字，剩下这件事本身；剩得太少就用原话。"""
    rest = _NAMING.sub(" ", own).strip()
    return rest if len(rest) >= 4 else own


def start_paths(items: list[dict], skip: set, count: int = 3) -> list[str]:
    """推荐先读的几篇：不推原始素材、待审或退回的提案、入口文件和 skip 里的（说明书另有提示）。"""
    out: list[str] = []
    for it in items:
        path = it["path"]
        if path not in out and path not in skip and it.get("tier") != "archive" and not _ASIDE.search(path):
            out.append(path)
    return out[:count]
