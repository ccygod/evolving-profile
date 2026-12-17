"""宿主注入块的共享剥离（Claude 桌面端、Codex、WorkBuddy 三处共用同一套标签识别）。

背景：EP 7.0 读路径往用户轮次里塞的东西有两种形态——成对块（<tag ...>…</tag>）和去重换成的一行
自闭合标记（<tag ... deduped="…"/>）。三个宿主各写各的正则时，自闭合标记会挡住成对块的剥离，
EP 自己的注入文字就会被当成对话记一遍（自我污染）；或者按前缀整条丢，把用户原话一起丢掉。

规则（桌面转换器、Codex content.py、WorkBuddy 适配器三处都加载本文件，不再各留一份正则）：
- 识别的标签：system-reminder、ep_*、evolving_profile*、relevant_memories（含带属性、自闭合、嵌套同名外层整块吞掉）。
- 开头的块一律剥（注入总是放在用户轮次最前面）。
- 中段、结尾的块（起始标签在行首）里，EP 自己的块（ep_*、evolving_profile*、relevant_memories）只在"能对上本会话真实送达记录"时才剥：块上的 check_id 属性全部属于
  本会话已送达的编号，或没有 check_id 而整块正文哈希命中已送达的块。对不上的是用户自己粘贴的样例，保留并计数。
  调用方拿不到送达记录（delivered=None）时的保守默认是保留。
  system-reminder 是宿主追加的、没有送达记录可对，存量转录里 58 条用户消息带这类中段/结尾块（全是宿主追加）；
  继续按旧规则剥（仍受围栏保护），用户贴的样例主要是 EP 块。EP_STRIP_REMINDER_REQUIRES_DELIVERY=1 可让它也走同一规则。
- 行内只是提到标签文字的不动；起始标签落在围栏代码块里的不剥。自闭合分支必须排在成对分支前面。
- 每次发生剥离（含"保留了对不上的块"）都可通过 stats 参数拿到条数与字符数（不含正文），由调用方写进桥接日志。
- 未闭合的块匹配不上任何分支，原样保留；调用方不得因此丢掉整条用户消息（见 has_unclosed_leading_block）。

本文件只依赖标准库、不含相对导入：events/ 下的 WorkBuddy 适配器按文件路径加载它。
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
from contextvars import ContextVar

HOST_TAG = r"(?:system-reminder|relevant_memories|ep_[\w-]*|evolving_profile[\w-]*)"
EP_TAG = r"(?:relevant_memories|ep_[\w-]*|evolving_profile[\w-]*)"
_CHECK_ID_ATTR = re.compile(r"""\bcheck_id\s*=\s*["']([^"']{1,128})["']""")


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


def block_hash(text) -> str:
    """整块正文（空白折叠后）的哈希，用来对上"本会话已送达的块"。"""
    return hashlib.sha256(re.sub(r"\s+", " ", str(text or "")).strip().encode("utf-8")).hexdigest()


class Delivered:
    """本会话真实送达过的注入块记录：check_id 集合与整块哈希集合（只存标识，不存正文）。

    来源由调用方决定：桌面转换器用同一份转录里"开头位置的块"（注入总在最前面）；有别的权威记录时用 add_check_id / add_hash 补充。
    """

    def __init__(self, check_ids=(), body_hashes=()):
        self.check_ids = set(check_ids)
        self.body_hashes = set(body_hashes)

    def add_check_id(self, check_id) -> None:
        if check_id:
            self.check_ids.add(str(check_id))

    def add_hash(self, digest) -> None:
        if digest:
            self.body_hashes.add(str(digest))

    def observe_block(self, block: str) -> None:
        self.body_hashes.add(block_hash(block))
        self.check_ids.update(_CHECK_ID_ATTR.findall(block))

    def observe_leading(self, text, *, include_system_reminder: bool = True) -> int:
        """把一条消息开头的注入块记为"已送达"，返回块数。"""
        leading = _patterns(include_system_reminder, ())[0]
        value, count = str(text or ""), 0
        while True:
            m = leading.match(value)
            if not m or not m.end():
                return count
            self.observe_block(m.group(0).strip())
            value, count = value[m.end():], count + 1

    def matches(self, block: str) -> bool:
        ids = _CHECK_ID_ATTR.findall(block)
        if ids:
            return all(i in self.check_ids for i in ids)
        return block_hash(block) in self.body_hashes


_AMBIENT_DELIVERED: ContextVar = ContextVar("ep_host_block_delivered", default=None)


def set_ambient_delivered(delivered):
    """给没有显式传参的调用链（Codex content.py 的一长串调用）设置本会话的送达记录；返回可还原的令牌。"""
    return _AMBIENT_DELIVERED.set(delivered)


def reset_ambient_delivered(token) -> None:
    _AMBIENT_DELIVERED.reset(token)


def _reminder_strict() -> bool:
    return os.environ.get("EP_STRIP_REMINDER_REQUIRES_DELIVERY", "").strip().lower() in ("1", "true", "on", "yes")


def _new_stats() -> dict:
    return {"leading_blocks": 0, "leading_chars": 0, "stripped_blocks": 0, "stripped_chars": 0,
            "kept_blocks": 0, "kept_chars": 0}


def _strip_leading(text: str, leading, stats=None) -> str:
    while True:
        m = leading.match(text)
        if not m or not m.end():
            return text
        if stats is not None:
            stats["leading_blocks"] += 1
            stats["leading_chars"] += len(m.group(0).strip())
        text = text[m.end():]


def has_unclosed_leading_block(text, *, include_system_reminder: bool = True) -> bool:
    """先剥完开头的成对块，剩下的文本仍以识别的标签起头，说明该标签没有闭合——调用方应保留用户文字并告警。"""
    tag = HOST_TAG if include_system_reminder else EP_TAG
    rest = _strip_leading(str(text or ""), _patterns(include_system_reminder, ())[0])
    return re.match(r"\s*<" + tag + r"\b", rest) is not None


def _strip_anywhere(text: str, anyblock, protect_fences: bool, delivered=None, stats=None) -> str:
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
        block = m.group(0).strip()
        host_reminder = block.startswith("<system-reminder") and not _reminder_strict()
        if not host_reminder and (delivered is None or not delivered.matches(block)):
            # 对不上本会话送达记录（或拿不到记录）：用户自己粘贴的样例，原样保留并计数
            if stats is not None:
                stats["kept_blocks"] += 1
                stats["kept_chars"] += len(block)
            out.append(text[scan:m.end()])
            scan = m.end()
            continue
        if stats is not None:
            stats["stripped_blocks"] += 1
            stats["stripped_chars"] += len(block)
        out.append(segment)
        scan = m.end()
    return "".join(out)


def strip_host_blocks(text, *, include_system_reminder: bool = True, protect_fences: bool = True,
                      skip: tuple = (), delivered=None, stats=None) -> str:
    """剥掉 EP 注入块（和可选的 system-reminder 块），返回去首尾空白后的文本。

    开头的块总是剥；中段、结尾的块只剥能对上 delivered（Delivered 实例，缺省取 set_ambient_delivered 设置的值）的，
    其余保留。stats 传入一个字典即可拿到条数与字符数（见 _new_stats），不含正文。
    skip：标签名（前缀词边界匹配）不剥——给"带自己专门校验、未知字段要原样保留"的标签用。
    """
    value = str(text or "")
    if delivered is None:
        delivered = _AMBIENT_DELIVERED.get()
    leading, anyblock = _patterns(include_system_reminder, tuple(skip))
    local = stats if stats is not None else {}
    for key, zero in _new_stats().items():
        local.setdefault(key, zero)
    value = _strip_leading(value, leading, local)
    result = _strip_anywhere(value, anyblock, protect_fences, delivered, local).strip()
    if stats is None and any(local[k] for k in ("leading_blocks", "stripped_blocks", "kept_blocks")):
        _record_strip_stats(local)
    return result


def strip_ep_blocks(text, *, protect_fences: bool = True, skip: tuple = (), delivered=None, stats=None) -> str:
    """只剥 EP 自己的注入块（ep_*、evolving_profile*），不动 system-reminder。"""
    return strip_host_blocks(text, include_system_reminder=False, protect_fences=protect_fences, skip=skip,
                             delivered=delivered, stats=stats)


STRIP_EVENT = "host_blocks_stripped"
_STRIP_STATS: list[dict] = []
_STRIP_STATS_MAX = 500


def _record_strip_stats(local: dict) -> None:
    """调用方没传 stats 时，把每次剥离的条数与字符数记到进程内队列（供 drain_strip_stats 写桥接日志）。"""
    event = {"event": STRIP_EVENT, **local}
    if len(_STRIP_STATS) < _STRIP_STATS_MAX:
        _STRIP_STATS.append(event)
    log.info("%s %s", STRIP_EVENT, event)


def drain_strip_stats() -> list[dict]:
    items = list(_STRIP_STATS)
    _STRIP_STATS.clear()
    return items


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
