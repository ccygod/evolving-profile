"""宿主注入块的共享剥离（Claude 桌面端、Codex、WorkBuddy 三处共用同一套标签识别）。

背景：EP 7.0 读路径往用户轮次里塞的东西有两种形态——成对块（<tag ...>…</tag>）和去重换成的一行
自闭合标记（<tag ... deduped="…"/>）。三个宿主各写各的正则时，自闭合标记会挡住成对块的剥离，
EP 自己的注入文字就会被当成对话记一遍（自我污染）；或者按前缀整条丢，把用户原话一起丢掉。

规则（与 claude-code/desktop_rollout.py 的 _HOST_TAG / LEADING_HOST_BLOCK / _ANY_BLOCK 同构）：
- 识别的标签：system-reminder、ep_*、evolving_profile*（含带属性、自闭合、嵌套同名外层整块吞掉）。
- 先剥开头的块，再剥"起始标签在行首"的中间、结尾块；行内只是提到标签文字的不动。
- 自闭合分支必须排在成对分支前面。
- 额外保护（桌面端目前没有）：起始标签落在围栏代码块（``` / ~~~）里的不剥，
  用户在代码块里引用注入样例时原话不丢。protect_fences=False 可退回桌面端的行为。

本文件只依赖标准库、不含相对导入：events/ 下的 WorkBuddy 适配器按文件路径加载它。
"""
from __future__ import annotations

import logging
import re

HOST_TAG = r"(?:system-reminder|ep_[\w-]*|evolving_profile[\w-]*)"
EP_TAG = r"(?:ep_[\w-]*|evolving_profile[\w-]*)"


def _tag_pattern(include_system_reminder: bool, skip: tuple = ()) -> str:
    base = HOST_TAG if include_system_reminder else EP_TAG
    if not skip:
        return base
    return r"(?!(?:" + "|".join(re.escape(name) for name in skip) + r")\b)" + base


def _compile(tag: str):
    leading = re.compile(
        r"^\s*(?:<" + tag + r"\b[^>]*?/>|<(?P<tag>" + tag + r")\b[^>]*(?<!/)>[\s\S]*?</(?P=tag)>)\s*")
    anyblock = re.compile(
        r"(?m)^[ \t]*(?:<" + tag + r"\b[^>]*?/>|<(?P<tag>" + tag + r")\b[^>]*(?<!/)>[\s\S]*?</(?P=tag)>)[ \t]*\n?")
    return leading, anyblock


_PATTERNS = {True: _compile(HOST_TAG), False: _compile(EP_TAG)}
_SKIP_PATTERNS: dict = {}


def _patterns(include_system_reminder: bool, skip: tuple):
    if not skip:
        return _PATTERNS[bool(include_system_reminder)]
    key = (bool(include_system_reminder), tuple(skip))
    if key not in _SKIP_PATTERNS:
        _SKIP_PATTERNS[key] = _compile(_tag_pattern(*key))
    return _SKIP_PATTERNS[key]
_FENCE_LINE = re.compile(r"(?m)^[ \t]*(?:```|~~~)")

log = logging.getLogger("evolving_profile.host_block_strip")
DROP_WARNING_EVENT = "host_user_message_dropped"
_WARNINGS: list[dict] = []  # 只存事件名与长度，不存原文；供测试与诊断读取
_WARNINGS_MAX = 200


def _strip_leading(text: str, leading) -> str:
    while True:
        stripped = leading.sub("", text, count=1)
        if stripped == text:
            return text
        text = stripped


def _strip_anywhere(text: str, anyblock, protect_fences: bool) -> str:
    out: list[str] = []
    scan, in_fence = 0, False
    while True:
        m = anyblock.search(text, scan)
        if not m:
            out.append(text[scan:])
            break
        segment = text[scan:m.start()]
        if protect_fences and len(_FENCE_LINE.findall(segment)) % 2:
            in_fence = not in_fence
        if protect_fences and in_fence:
            # 起始标签在围栏代码块里：保留，从下一个字符继续找
            out.append(text[scan:m.start() + 1])
            scan = m.start() + 1
            continue
        out.append(segment)
        scan = m.end()
    return "".join(out)


def strip_host_blocks(text, *, include_system_reminder: bool = True, protect_fences: bool = True,
                      skip: tuple = ()) -> str:
    """剥掉 EP 注入块（和可选的 system-reminder 块），返回去首尾空白后的文本。

    skip：标签名（前缀词边界匹配）不剥——给"带自己专门校验、未知字段要原样保留"的标签用。
    """
    value = str(text or "")
    leading, anyblock = _patterns(include_system_reminder, tuple(skip))
    value = _strip_leading(value, leading)
    return _strip_anywhere(value, anyblock, protect_fences).strip()


def strip_ep_blocks(text, *, protect_fences: bool = True, skip: tuple = ()) -> str:
    """只剥 EP 自己的注入块（ep_*、evolving_profile*），不动 system-reminder。"""
    return strip_host_blocks(text, include_system_reminder=False, protect_fences=protect_fences, skip=skip)


def note_drop(source: str, original, cleaned, residue) -> bool:
    """不变式：整条用户消息被清空，而去掉注入块后仍有非空内容 -> 记告警（只含长度），不静默。

    cleaned 是最终结果，residue 是"只去掉注入块与已知环境块之后"应当保留的文本。
    返回是否触发告警。
    """
    if str(cleaned or "").strip() or not str(residue or "").strip():
        return False
    event = {"event": DROP_WARNING_EVENT, "source": source,
             "original_chars": len(str(original or "")), "residue_chars": len(str(residue).strip())}
    if len(_WARNINGS) < _WARNINGS_MAX:
        _WARNINGS.append(event)
    log.warning("%s %s", DROP_WARNING_EVENT, event)
    return True


def drain_warnings() -> list[dict]:
    items = list(_WARNINGS)
    _WARNINGS.clear()
    return items
