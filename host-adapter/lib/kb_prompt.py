"""知识库提醒看什么：只看用户自己的话，推荐文章时不推杂项。

2026-12-24 对 168 次提醒逐条核对：26 次是后台任务通知或压缩摘要，不是提问；推荐的三篇里常有说明书、
被退回的提案和原始素材，因为“EP知识库”这几个点名用的字也参加了搜索。
"""
from __future__ import annotations

import re

try:
    from . import prompt_scope, relevance
except ImportError:
    import prompt_scope  # type: ignore
    import relevance  # type: ignore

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


_SPOKEN = re.compile("|".join(map(re.escape, relevance._FILLER_PHRASES)) + r"|[^\w]+")


def _shares_phrase(asked: str, body: str) -> bool:
    """正文里有提问中同样的四个字，且至少三个是实字：“去AI味”“黄金题集”算。
    先按口头语切开再取，否则“优化的地方”会切出“优化的地”冒充实词。"""
    flat = re.sub(r"\s+", "", body.casefold())
    for run in _SPOKEN.split(asked[:1500].casefold()):
        for i in range(len(run) - 3):
            gram = run[i:i + 4]
            if (gram in flat and not re.fullmatch(r"[a-z0-9_]+", gram)
                    and sum(c not in relevance._FILLER_CHARS for c in gram) >= 3):
                return True
    return False


def start_paths(items: list[dict], skip: set, asked: str, asked_terms: set, names: dict, split, count: int = 3) -> list[str]:
    """推荐先读的几篇：不推原始素材、待审或退回的提案、入口文件和 skip 里的（说明书另有提示）。
    只推对得上的：标题或别名（names）碰上提问里带主题的词，或正文里有同样的短语；都对不上就一篇不推，不硬凑。
    2026-12-24 用 134 条真人提醒对照：真读过的命中不变（15/24），推荐少约一成；要求标题词再少见些会丢掉真读过的。"""
    bodies: dict[str, str] = {}
    for it in items:
        path = it["path"]
        if path not in skip and it.get("tier") != "archive" and not _ASIDE.search(path):
            bodies[path] = bodies.get(path, "") + "\n" + str(it.get("text") or "")
    themed = {t for t in asked_terms if t not in ("ai", "ep") and relevance.topic_bearing(t)}
    out: list[str] = []
    for path, body in bodies.items():
        if len(out) == count:
            break
        if themed & set(split(names.get(path, ""))) or _shares_phrase(asked, body):
            out.append(path)
    return out
