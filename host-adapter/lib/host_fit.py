"""Fit the Hook's injected context into the size a host will show inline.

Claude Code keeps an injected context of up to about 10,000 characters in the
conversation. A longer one is written to a file and the model sees a 2KB
preview, which here is the navigation map: the candidate preferences and the
route hint, after it, are lost even though EP recorded them as delivered. So
the context has to arrive under the limit, not be cut by the host.

Fitting is by block, least valuable first, and each step runs only while the
text is still too long. A guidance record is never cut: dropping a whole record
is a decision the entry already makes with its own budget.
"""
from __future__ import annotations

import json
import os
import re

# The host keeps comfortably less than its stated limit: the limit is counted in
# characters of the whole hook output, and a few hundred characters of framing
# are added after EP's text.
DEFAULT_HOST_LIMITS = {'claude-code': 9000, 'claude-desktop': 9000, 'claude-cli': 9000, 'codex': 9600}

# Codex cuts one hook output at about 10,000 UTF-8 bytes (12-21: 30 rollouts, every cut one ended at
# 10,101-10,107 bytes while its characters ranged 4,396-6,126), so a character budget lets Chinese through too long.
CHARS, UTF8_BYTES = 'chars', 'utf8_bytes'
DEFAULT_HOST_UNITS = {'codex': UTF8_BYTES}


def size(text: str, unit: str = CHARS) -> int:
    return len(text.encode('utf-8', 'surrogatepass')) if unit == UTF8_BYTES else len(text)


def clip(text: str, budget: int, unit: str = CHARS) -> str:
    """Longest prefix within budget; never leaves half a character."""
    budget = max(0, budget)
    if unit == UTF8_BYTES:
        return text.encode('utf-8', 'surrogatepass')[:budget].decode('utf-8', 'ignore')
    return text[:budget]


def clip_tail(text: str, budget: int, unit: str = CHARS) -> str:
    if budget <= 0:
        return ''
    if unit == UTF8_BYTES:
        return text.encode('utf-8', 'surrogatepass')[-budget:].decode('utf-8', 'ignore')
    return text[-budget:]

ROUTE_HINT_KEYS = ('topic_id', 'title', 'time_range', 'source_count', 'memory_id', 'type', 'topic', 'mentioned_at')
_ROUTE = re.compile(r'(<evolving_profile_memory_route[^>]*>\n本轮已执行低成本目录探针：)(\{[^\n]*\})(\n)')
_NAV = re.compile(r'(<evolving_profile_navigation_map[^>]*>)([\s\S]*?)(</evolving_profile_navigation_map>)')
_DIMENSION_LINE = re.compile(r'^((?:沟通与呈现|学习与理解|分析与决策|执行与协作|质量与交付) \d+ 条)｜.*$')
CATALOG_POINTER = '主题域入口：catalog_list 列出，catalog_read(topic_id) 进入子主题。'
NAV_OMITTED = '地图因宿主上限已省略；catalog_list 可列出主题，偏好与历史以工具返回为准。'


def host_limit(host: str, overrides: dict | None = None) -> int | None:
    """Inline limit for a host (in ``limit_unit(host)``), or None when the host has no known cap."""
    table = {**DEFAULT_HOST_LIMITS, **{str(k).casefold(): v for k, v in (overrides or {}).items()}}
    value = table.get(str(host or '').casefold())
    return int(value) if isinstance(value, (int, float)) and value > 0 else None


def _compact_route_hints(text: str) -> str:
    def replace(match):
        try:
            payload = json.loads(match.group(2))
        except ValueError:
            return match.group(0)
        payload['catalog_hints'] = [{key: hint[key] for key in ROUTE_HINT_KEYS if key in hint}
                                    for hint in payload.get('catalog_hints') or [] if isinstance(hint, dict)]
        return match.group(1) + json.dumps(payload, ensure_ascii=False) + match.group(3)
    return _ROUTE.sub(replace, text, count=1)


def _rewrite_nav(text: str, transform) -> str:
    def replace(match):
        return match.group(1) + transform(match.group(2)) + match.group(3)
    return _NAV.sub(replace, text, count=1)


def _drop_domain_lines(body: str) -> str:
    lines, pointer_added, kept = body.split('\n'), False, []
    for line in lines:
        if line.startswith('domain:') or line.startswith('以下每个domain入口'):
            if not pointer_added:
                kept.append(CATALOG_POINTER)
                pointer_added = True
            continue
        kept.append(line)
    return '\n'.join(kept)


def _collapse_dimension_lines(body: str) -> str:
    return '\n'.join(_DIMENSION_LINE.sub(r'\1', line) for line in body.split('\n'))


def _omit_nav(body: str) -> str:
    return '\n' + NAV_OMITTED + '\n'


_NAV_COUNTS = re.compile(r'<evolving_profile_navigation_counts>[\s\S]*?</evolving_profile_navigation_counts>\n?')

STEPS = (
    ('nav_counts_dropped', lambda text: _NAV_COUNTS.sub('', text)),  # ids and counts without titles
    ('route_hints_to_locators', _compact_route_hints),
    ('nav_domain_lines', lambda text: _rewrite_nav(text, _drop_domain_lines)),
    ('nav_dimension_topics', lambda text: _rewrite_nav(text, _collapse_dimension_lines)),
    ('nav_omitted', lambda text: _rewrite_nav(text, _omit_nav)),
)


def fit_to_limit(text: str, limit: int | None, unit: str = CHARS) -> tuple[str, dict]:
    """(fitted text, report). Without a limit, or already inside it, the text is returned unchanged."""
    now = size(text, unit)
    report = {'limit': limit, 'before': now, 'steps': [], 'after': now, 'fits': True}
    if unit != CHARS:
        report['unit'] = unit
    if not limit or now <= limit:
        return text, report
    for name, step in STEPS:
        shorter = step(text)
        if shorter != text:
            text = shorter
            report['steps'].append(name)
        if size(text, unit) <= limit:
            break
    now = size(text, unit)
    report.update(after=now, fits=now <= limit)
    return text, report


# ---------------------------------------------------------------------------
# 有序降级（EP 7.0 C 统一接线第 1 项）
#
# 上面四步只压目录地图与路由提示；候选块（历史记忆、候选偏好、任务状态）不参与，
# 所以 host-fit.jsonl 里约一半的压缩压完仍超限，宿主把整段落盘、模型只见前 2KB。
# fit_injection 在四步之后继续按价值从低到高降级，并保证最终长度一定不超过上限：
#   1. 已送达且未变的固定块换成一行标记（只换调用方确认送达过的块）；
#   2. 任务状态里过长的字段缩短（全文仍在任务状态文件里）；
#   2b. 说明书整段换成短版（给了 brief 时；短版点名全文用什么工具读）；
#   3. 低置信候选的预览缩短到 LOW_CONF_PREVIEW 字符，重激活与完整提问的复述同样缩短；
#   4. 先删每条偏好里不带信息的套话行；仍超限时从相关度最低的一组起降为编号加一行摘要，再放不下才只剩编号（融合心智模型 → 稳定协作骨架 → 候选偏好，组内从后往前）；
#   5. 候选记忆条数从置信最低、排位最后的开始减；
#   6. 兜底：仍超限时按块截断中段正文（保留起止标签）。
# 首部绑定（ep_prompt_binding）与尾部路由护栏（evolving_profile_memory_route）任何一步都不删；
# 有降级发生时，在护栏前加一行说明本轮有 N 条候选未展开、可用工具读取。
# 开关：环境变量 EVOLVING_PROFILE_HOST_FIT_DEGRADE（默认 on；off 时只跑上面四步，行为同旧版）。
# ---------------------------------------------------------------------------
import os as _os
from pathlib import Path as _Path

ENV_DEGRADE = 'EVOLVING_PROFILE_HOST_FIT_DEGRADE'
ENV_UNKNOWN_LIMIT = 'EVOLVING_PROFILE_HOST_FIT_UNKNOWN_LIMIT'
# 上限未知的宿主默认不限（只对能力矩阵或设置里登记了上限的宿主降级）；
# 想给未知宿主一个保守值，设环境变量 EVOLVING_PROFILE_HOST_FIT_UNKNOWN_LIMIT=9000
UNKNOWN_HOST_LIMIT = None
LOW_CONF_PREVIEW = 120
QUOTE_PREVIEW = 200
MODEL_PREVIEW = 48
PREF_PREVIEW = 60  # 降级时每条偏好留的正文开头；近一周按编号补读为 0 次，只剩编号等于没给
TASK_STATE_VALUE = 160
NOTE_TAG = 'ep_host_fit_note'
NOTE_RESERVE = 160
NOTE_RESERVE_BYTES = 420  # 同一行说明按 UTF-8 字节计
LINE_BACKOFF_MAX = 240  # 兜底截断时为对齐行尾最多多丢的字符数
STATUS_TAG = 'ep_recall_status'  # 召回超时/不可用的告知，丢了模型就会把"没查成"当成"没有记录"
PROTECTED = ('ep_prompt_binding', 'evolving_profile_memory_route', 'evolving_profile_handoff_card', STATUS_TAG)
# 硬约束每轮都必须到场：兜底截断偏好块时这几行整段留下
_HARD_LINES = re.compile(r'(?m)^用户明确的硬约束[^\n]*\n(?:- 硬约束[^\n]*(?:\n|\Z))+')
_CAPS_PATH = _Path(__file__).resolve().parents[2] / 'config' / 'host-capabilities.v1.json'

_ITEM = re.compile(r'^- \[[^\n]*\n?(?:(?:  |\t)[^\n]*\n?)*', re.M)
_PREF_ITEM = re.compile(r'^- (候选偏好|稳定协作骨架|融合心智模型) ([^：\n]+)：[^\n]*\n?(?:  [^\n]*\n?)*', re.M)
_PREF_ORDER = ('融合心智模型', '稳定协作骨架', '候选偏好')
# 每条偏好都附、不带信息的两行：六个字段全空的作用范围，和发布流程的默认行动影响
_PREF_EMPTY_SCOPE = re.compile(r'(?m)^  作用范围：(\{[^\n]*\})\n?')
_PREF_DEFAULT_EFFECT = re.compile(r'(?m)^  行动影响："在适用范围内作为多维度偏好参考，不扩张执行授权。"\n?')
_LOW_MARKERS = ('未独立核验', '待判断', '低置信', 'confidence=low', '置信=低')
_REACT = re.compile(r'(<live_task_context_reactivation>)([\s\S]*?)(</live_task_context_reactivation>)')
_HANDOFF = re.compile(r'(<evolving_profile_task_handoff[^>]*>)([\s\S]*?)(</evolving_profile_task_handoff>)')
QUOTE_SECTION = 800
HANDOFF_PREVIEW = 600
_FULL_PROMPT = re.compile(r'(<full_prompt[^>]*>)([\s\S]*?)(</full_prompt>)')


def degrade_enabled(env=None) -> bool:
    env = _os.environ if env is None else env
    return str(env.get(ENV_DEGRADE) or 'on').strip().casefold() not in ('0', 'off', 'false', 'no')


def capability_limits(path=None) -> dict:
    """宿主能力矩阵里登记的 EP 预算（ep_budget）；没有预算但有宿主上限的取上限的九成。"""
    try:
        data = json.loads(_Path(path or _CAPS_PATH).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    out = {}
    for host in data.get('hosts') or []:
        inline = ((host.get('limits') or {}).get('inline_context_chars') or {})
        budget = inline.get('ep_budget') or (int(inline['value'] * 0.9) if isinstance(inline.get('value'), (int, float)) else None)
        if budget:
            out[str(host.get('id')).casefold()] = int(budget)
    return out


def limit_host(host) -> str:
    """限长用的宿主名。只有 Codex 不经桥接、不带标识直接跑钩子，没给会话路径的轮次（临时会话）就认不出来；
    按不限长放行会被它截掉中段。用户给未知宿主设了上限时按用户的。"""
    if str(host or "").startswith("unidentified:") and not os.environ.get(ENV_UNKNOWN_LIMIT):
        return "codex"
    return host


def limit_unit(host: str, path=None) -> str:
    """上限的计量单位：能力矩阵 > 内置表 > 字符。"""
    key = str(host or '').casefold()
    try:
        data = json.loads(_Path(path or _CAPS_PATH).read_text(encoding='utf-8'))
        for row in data.get('hosts') or []:
            if str(row.get('id')).casefold() == key:
                unit = ((row.get('limits') or {}).get('inline_context_chars') or {}).get('unit')
                if unit in (CHARS, UTF8_BYTES):
                    return unit
    except (OSError, ValueError, AttributeError):
        pass
    return DEFAULT_HOST_UNITS.get(key, CHARS)


def resolve_limit(host: str, overrides: dict | None = None, *, env=None, caps: dict | None = None) -> int | None:
    """宿主上限：设置覆盖 > 宿主能力矩阵 > 内置表 > 未知宿主默认不限（可用环境变量给一个保守值）。"""
    env = _os.environ if env is None else env
    key = str(host or '').casefold()
    table = {**DEFAULT_HOST_LIMITS, **(capability_limits() if caps is None else caps),
             **{str(k).casefold(): v for k, v in (overrides or {}).items()}}
    value = table.get(key)
    if isinstance(value, (int, float)) and value > 0:
        return int(value)
    if not degrade_enabled(env):
        return None
    raw = env.get(ENV_UNKNOWN_LIMIT)
    if raw is not None and str(raw).strip() != '':
        try:
            value = int(raw)
        except ValueError:
            value = 0
        return value if value > 0 else None
    star = table.get('*')
    return int(star) if isinstance(star, (int, float)) and star > 0 else UNKNOWN_HOST_LIMIT


def _block_spans(text: str, name: str):
    pattern = re.compile(r'<' + re.escape(name) + r'(?:\s[^>]*)?>[\s\S]*?</' + re.escape(name) + r'>')
    return list(pattern.finditer(text))


def _sub_block(text: str, name: str, transform) -> str:
    spans = _block_spans(text, name)
    for match in reversed(spans):
        text = text[:match.start()] + transform(match.group(0)) + text[match.end():]
    return text


def _is_low(header: str) -> bool:
    return any(marker in header for marker in _LOW_MARKERS)


def _item_is_low(item: str) -> bool:
    """旧排版看首行的标签；新排版（lib/hedged_format，首行只有日期和编号）看陈述行是否以"待核实"表态开头。"""
    if _is_low(item.split('\n', 1)[0]):
        return True
    from lib.hedged_format import is_hedged_item
    return is_hedged_item(item)


def _cut(value: str, n: int) -> str:
    return value if len(value) <= n else value[:n] + '…'


def _shorten_item(item: str, n: int) -> str:
    lines = item.rstrip('\n').split('\n')
    head, rest = lines[0], lines[1:]
    if not rest:
        return item
    body = ' '.join(line.strip(' -\t') for line in rest)
    tail = '\n' if item.endswith('\n') else ''
    return head + '\n  - ' + _cut(body, n) + tail


def _shorten_quotes(inner: str) -> str:
    """重激活的较早用户消息：每条（以“- ”起头，可跨多行）压成一行预览。"""
    parts = re.split(r'(?m)^(?=- )', inner)
    out = []
    for part in parts:
        if part.startswith('- '):
            flat = ' '.join(line.strip() for line in part.strip('\n').split('\n') if line.strip())
            out.append(_cut(flat, QUOTE_PREVIEW) + '\n')
        else:
            out.append(part)
    text, kept = '', 0
    for part in out:
        if part.startswith('- ') and len(text) + len(part) > QUOTE_SECTION and kept:
            text += f'- （另有较早消息因宿主上限省略）\n'
            break
        text += part
        kept += part.startswith('- ')
    return text


def _shorten_low_conf(block: str) -> str:
    block = _REACT.sub(lambda m: m.group(1) + _shorten_quotes(m.group(2)) + m.group(3), block)
    block = _HANDOFF.sub(lambda m: m.group(1) + _cut(m.group(2), HANDOFF_PREVIEW) + m.group(3), block)
    block = _FULL_PROMPT.sub(lambda m: m.group(1) + _cut(m.group(2), QUOTE_PREVIEW) + m.group(3), block)
    return _ITEM.sub(lambda m: _shorten_item(m.group(0), LOW_CONF_PREVIEW) if _item_is_low(m.group(0)) else m.group(0), block)


def _task_state_short(block: str) -> str:
    match = re.match(r'(<evolving_profile_task_state[^>]*>\s*)([\s\S]*?)(\s*</evolving_profile_task_state>)$', block)
    if not match:
        return block
    try:
        value = json.loads(match.group(2))
    except ValueError:
        return block
    if not isinstance(value, dict):
        return block
    short = {k: (_cut(v, TASK_STATE_VALUE) if isinstance(v, str) and k != 'full_state_file' else v) for k, v in value.items()}
    if short == value:
        return block
    short['projection_truncated'] = True
    return match.group(1) + json.dumps(short, ensure_ascii=False, separators=(',', ':')).replace('<', '\\u003c') + match.group(3)


def _task_state_stub(block: str) -> str:
    match = re.match(r'(<evolving_profile_task_state[^>]*>\s*)([\s\S]*?)(\s*</evolving_profile_task_state>)$', block)
    if not match:
        return block
    path = ''
    try:
        value = json.loads(match.group(2))
        if isinstance(value, dict):
            path = str(value.get('full_state_file') or '')
    except ValueError:
        pass
    return match.group(1) + json.dumps({'projection_truncated': True, 'full_state_file': path}, ensure_ascii=False,
                                        separators=(',', ':')) + match.group(3)


_ANY_TAG = re.compile(r'<(/?)([A-Za-z_][\w\-]*)(?:\s[^>]*)?(/?)>')


def _close_open_tags(fragment: str) -> str:
    """片段里被切开、还没闭合的标签，按逆序补上结束标签。"""
    stack = []
    for m in _ANY_TAG.finditer(fragment):
        closing, name, selfclose = m.group(1), m.group(2), m.group(3)
        if selfclose:
            continue
        if closing:
            if name in stack:
                while stack and stack.pop() != name:
                    pass
        else:
            stack.append(name)
    return ''.join(f'</{name}>' for name in reversed(stack))


DUE_TAG = 'evolving_profile_due_intents'


def _due_short(block: str) -> str:
    """到期意图块缩成一条、每条一行的短写（保留来源与依据的开头）。"""
    lines = block.split('\n')
    head = lines[0]
    tail = lines[-1]
    items = [line for line in lines[1:-1] if line.startswith('- ')][:1]
    return '\n'.join([head] + [_cut(line, 160) for line in items] + [tail])


class _Fitter:
    def __init__(self, text: str, limit: int, delivered=(), markers=None, unit=CHARS):
        self.text, self.limit, self.unit = text, limit, unit
        self.note_reserve = NOTE_RESERVE_BYTES if unit == UTF8_BYTES else NOTE_RESERVE
        self.delivered, self.markers = set(delivered or ()), markers or {}
        self.collapsed, self.dropped, self.steps, self.markered = [], [], [], []
        self.previews = []

    def size(self, text) -> int:
        return size(text, self.unit)

    def over(self, reserve=0) -> bool:
        return self.size(self.text) + reserve > self.limit

    def apply(self, name, fn):
        shorter = fn(self.text)
        if shorter != self.text and len(shorter) < len(self.text):
            self.text = shorter
            self.steps.append(name)

    # 1
    def stable_markers(self, text):
        for name in list(self.delivered):
            tag, _, sub = name.partition(':')
            marker = self.markers.get(name)
            if not marker:
                continue
            for match in reversed(_block_spans(text, tag)):
                body = match.group(0)
                if sub == 'navigation' and 'navigation_plus_get_preference_candidate_packet' not in body.split('>', 1)[0]:
                    continue
                if sub == 'preferences' or 'deduped=' in body.split('>', 1)[0]:
                    continue
                text = text[:match.start()] + marker + text[match.end():]
                self.markered.append(name)
        return text

    # 4a：先删每条都一样、不带信息的行（正文、条件、例外都不动）
    def strip_preference_boilerplate(self, text):
        def scope(m):
            try:
                value = json.loads(m.group(1).replace('&lt;', '<'))
            except ValueError:
                return m.group(0)
            return m.group(0) if any(v for k, v in value.items() if k != 'user_id') else ''

        def strip(block):
            return _PREF_ITEM.sub(lambda m: _PREF_DEFAULT_EFFECT.sub('', _PREF_EMPTY_SCOPE.sub(scope, m.group(0))), block)
        return _sub_block(text, 'evolving_profile_guidance_entry', strip)

    # 4c：带摘要仍放不下，从先降的（价值低的）起去掉摘要；心智模型没有按编号读取的工具，摘要留着
    def drop_previews(self):
        for identity, preview in self.previews:
            if not self.over(self.note_reserve):
                return
            self.text = self.text.replace(identity + preview, identity, 1)

    # 4b：一次降一条，直到放得下
    def collapse_preferences(self):
        while self.over(self.note_reserve):
            spans = []
            for match in _block_spans(self.text, 'evolving_profile_guidance_entry'):
                for item in _PREF_ITEM.finditer(match.group(0)):
                    spans.append((match, item))
            if not spans:
                return
            spans.sort(key=lambda pair: (_PREF_ORDER.index(pair[1].group(1)), -pair[1].start()))
            block_match, item = spans[0]
            block = block_match.group(0)
            identity = item.group(2).strip()
            self.collapsed.append(identity)
            if item.group(1) == '融合心智模型':
                # 心智模型没有按编号读取的工具，只列编号等于给了读不到的线索：留一行摘要
                identity += '（' + _cut(item.group(0).split('：', 1)[-1].split('\n', 1)[0], MODEL_PREVIEW) + '）'
            else:
                preview = '（' + _cut(item.group(0).split('：', 1)[-1].split('\n', 1)[0], PREF_PREVIEW) + '）'
                self.previews.append((identity, preview))
                identity += preview
            block = block[:item.start()] + block[item.end():]
            line = '因宿主上限只留摘要（全文用 read_preference_unit 按编号读）：'
            if line in block:
                block = re.sub(re.escape(line) + r'([^\n]*)', lambda m: line + m.group(1) + '；' + identity, block, count=1)
            else:
                close = block.rfind('</evolving_profile_guidance_entry>')
                block = block[:close].rstrip('\n') + '\n' + line + identity + '\n' + block[close:]
            self.text = self.text[:block_match.start()] + block + self.text[block_match.end():]
        if self.collapsed:
            self.steps.append('preferences_to_ids')

    # 5：一次删一条
    def drop_candidates(self):
        while self.over(self.note_reserve):
            found = []
            for match in _block_spans(self.text, 'evolving_profile_memories'):
                for item in _ITEM.finditer(match.group(0)):
                    found.append((match.start() + item.start(), match.start() + item.end(), item.group(0)))
            if not found:
                return
            found.sort(key=lambda row: (0 if _item_is_low(row[2]) else 1, -row[0]))
            start, end, item = found[0]
            head = item.split('\n', 1)[0]
            ident = re.search(r'claim=([^｜\]\s]+)', head) or re.search(r'(?<![\w])id=([^｜\]\s+]+)', head)
            self.dropped.append(ident.group(1) if ident else head[:40])
            self.text = self.text[:start] + self.text[end:]
        if self.dropped:
            self.steps.append('candidates_dropped')

    # 6：兜底，保证不超限
    def hard_cap(self):
        if not self.over(self.note_reserve if (self.collapsed or self.dropped) else 0):
            return
        from lib.injection_layout import split_blocks
        blocks = split_blocks(self.text)
        reserve = self.note_reserve
        protected = sum(self.size(body) + 1 for name, body in blocks if name.split(':')[0] in PROTECTED)
        room = max(0, self.limit - reserve - protected)
        others = [(i, name, body) for i, (name, body) in enumerate(blocks) if name.split(':')[0] not in PROTECTED]
        need = sum(self.size(body) + 1 for _, _, body in others) - room
        new = {i: body for i, (_, body) in enumerate(blocks)}
        # 从最大的中段块开始截
        for i, name, body in sorted(others, key=lambda row: -self.size(row[2])):
            if need <= 0:
                break
            open_match = re.match(r'<[^>]*>', body)
            tag = name.split(':')[0]
            close = '</' + tag + '>'
            if tag == 'evolving_profile_task_state' and open_match and body.endswith(close):
                # 任务状态是 JSON：不能切成半个，整块换成合法的"已截断"投影
                trimmed = _task_state_stub(body)
            elif open_match and body.endswith(close) and name != 'text':
                inner = body[open_match.end():-len(close)]
                hard = _HARD_LINES.search(inner)
                kept = '\n' + hard.group(0).rstrip('\n') + '\n' if hard else ''
                loose = inner[hard.end():] if hard else inner
                room_left = self.size(inner) - need - self.size(kept) - self.size('…\n')
                cut = clip(loose, room_left, self.unit)
                if len(cut) < len(loose) and '\n' in cut and len(cut) - cut.rindex('\n') <= LINE_BACKOFF_MAX:
                    # 回退到最近的换行，不切在行中间；但最后一行很长时（整段报告、长原文常是单行）
                    # 回退会把整行丢掉、截掉的远多于需要的，这时就在行中间截
                    cut = cut[:cut.rindex('\n')]
                elif len(cut) < len(loose) and cut.rfind('<') > cut.rfind('>'):
                    cut = cut[:cut.rindex('<')]  # 不留半个标签
                trimmed = (open_match.group(0) + kept + cut + _close_open_tags(cut)
                           + ('…\n' if len(cut) < len(loose) else '') + close)
                if not cut and not kept:
                    trimmed = open_match.group(0) + '…' + close
            else:
                trimmed = clip(body, self.size(body) - need - 1, self.unit)
            need -= self.size(body) - self.size(trimmed)
            new[i] = trimmed
        self.text = '\n'.join(v for _, v in sorted(new.items()) if v)
        self.steps.append('hard_cap')
        # 受保护块本身就超限（极端情况）：先缩路由护栏的说明文字，再缩交接卡，都保留起止标签
        if self.over(reserve):
            self.shrink_protected('evolving_profile_memory_route', reserve)
            self.steps.append('route_prose_cut')
        if self.over(reserve):
            self.shrink_protected('evolving_profile_handoff_card', reserve)
            self.steps.append('handoff_card_cut')
        if self.over(reserve):
            # 最后防线：从中间截断，首尾各留一半
            keep = max(0, self.limit - reserve - self.size('\n…\n'))
            self.text = clip(self.text, keep // 2, self.unit) + '\n…\n' + clip_tail(self.text, keep - keep // 2, self.unit)
            self.steps.append('middle_cut')

    def shrink_protected(self, tag, reserve):
        closing = '</' + tag + '>'

        def shrink(block):
            head, _, rest = block.partition('\n')
            budget = self.limit - reserve - (self.size(self.text) - self.size(block)) - self.size(head + '\n…\n' + closing)
            inner = rest[:-len(closing)] if rest.endswith(closing) else rest
            return head + '\n' + clip(inner, budget, self.unit) + '…\n' + closing
        self.text = _sub_block(self.text, tag, shrink)

    def note(self):
        n = len(self.collapsed) + len(self.dropped)
        if not n and 'hard_cap' not in self.steps:
            return
        detail = f'本轮有 {n} 条候选因宿主上限未展开' if n else '本轮部分候选正文因宿主上限被截短'
        line = (f'<{NOTE_TAG}>{detail}（偏好只留摘要或编号 {len(self.collapsed)} 条、记忆省略 {len(self.dropped)} 条），'
                '可用工具读取：ep_find / user_recall 重新检索，read_preference_unit 按编号读偏好。</' + NOTE_TAG + '>')
        if self.size(line) > self.note_reserve:
            line = f'<{NOTE_TAG}>本轮有 {n} 条候选因宿主上限未展开，可用工具读取。</{NOTE_TAG}>'
        spans = _block_spans(self.text, 'evolving_profile_memory_route')
        if spans:
            at = spans[-1].start()
            self.text = self.text[:at] + line + '\n' + self.text[at:]
        else:
            self.text = self.text.rstrip('\n') + '\n' + line
        if self.over():  # 余量不够时宁可不加说明，也不超限
            self.text = self.text.replace(line + '\n', '', 1).replace('\n' + line, '', 1)


def fit_injection(text: str, limit: int | None, *, delivered=(), markers: dict | None = None,
                  unit: str = CHARS, brief=None) -> tuple[str, dict]:
    """有序降级后的 (文本, 报告)。保证 size(文本, unit) <= limit（limit 为空时原样返回）。
    brief：把整段使用说明换成短版的函数（块 -> 块），不给就不换。"""
    if not limit or size(text, unit) <= limit:
        return fit_to_limit(text, limit, unit)
    before = size(text, unit)
    fitter = _Fitter(text, int(limit), delivered, markers, unit)
    fitter.apply('stable_markers', fitter.stable_markers)
    text, report = fit_to_limit(fitter.text, limit, unit)
    report['before'] = before
    fitter.text = text
    report['steps'] = fitter.steps + report['steps']
    fitter.steps = []
    if fitter.over():
        fitter.apply('task_state_values', lambda t: _sub_block(t, 'evolving_profile_task_state', _task_state_short))
    if brief and fitter.over():
        fitter.apply('instruction_brief', lambda t: _sub_block(t, 'evolving_profile_memory_use_instruction', brief))
    if fitter.over():
        fitter.apply('low_confidence_previews', lambda t: _sub_block(t, 'evolving_profile_memories', _shorten_low_conf))
    if fitter.over():  # 到期意图（优先级低于交接卡、高于低置信候选）：先缩成一条一行，最后才整块去掉
        fitter.apply('due_intents_short', lambda t: _sub_block(t, DUE_TAG, _due_short))
    if fitter.over():
        fitter.apply('preference_boilerplate', fitter.strip_preference_boilerplate)
    if fitter.over():
        fitter.collapse_preferences()
        fitter.drop_previews()
    if fitter.over():
        fitter.drop_candidates()
    if fitter.over():
        fitter.apply('due_intents_dropped', lambda t: _sub_block(t, DUE_TAG, lambda _b: ''))
    fitter.hard_cap()
    fitter.note()
    report['steps'] = report['steps'] + fitter.steps
    after = size(fitter.text, unit)
    report.update(after=after, fits=after <= limit, degraded=True,
                  collapsed_preferences=len(fitter.collapsed), collapsed_ids=list(fitter.collapsed), dropped_candidates=len(fitter.dropped),
                  markered=fitter.markered)
    return fitter.text, report
