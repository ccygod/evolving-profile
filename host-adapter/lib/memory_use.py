"""回答有没有用到某条送达的记忆：确定性判断，不调模型。

只看"可见证据"：记忆里的内容出现在回答里，而本轮提问、本会话前文、本轮工具返回里都没有。
没命中只表示"看不出来"，不表示没用。

verdict：
  cited      回答写出了记忆编号（通常是"回读了某来源"）
  stated     回答用"你之前说过 / 记忆里 / EP 里……"这类说法转述，且那一句里有只见于这条记忆的内容
  possible   有只见于这条记忆的内容，但没有转述的说法。人工抽读约一半是巧合（项目名、现场看到的路径），只记录
  elsewhere  内容重合，但提问、前文或工具返回里也有，不能算记忆的功劳
  none       看不出来
只有 STRONG（cited、stated）可以当作后续判断的依据；其余只进统计。
"""
from __future__ import annotations

import json
import re
from difflib import SequenceMatcher

METHOD = "memory_use.v1"
STRONG = ("cited", "stated")

MIN_PHRASE = 8
MAX_ANSWER = 60000

_KEEP = re.compile(r"[^0-9a-z一-鿿㐀-䶿]+")
_CJK = re.compile(r"[一-鿿㐀-䶿]")
_NUMBER = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?(?![\d.])")
_IDENT = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[._\-/][A-Za-z0-9]+)+|[A-Za-z]+\d[A-Za-z0-9]*|[a-z]+[A-Z][A-Za-z0-9]+")
_DATE = re.compile(r"\d{4}\s*[-/.年]\s*\d{1,2}(?:\s*[-/.月]\s*\d{1,2}\s*日?)?|\d{1,2}\s*月\s*\d{1,2}\s*日|\d{1,2}:\d{2}(?::\d{2})?")
# 记忆文本里的固定前后缀，不是内容
_FRAME = re.compile(r"(Assistant statement \(not user-confirmed\)|Source repetition \(not new user testimony\)|【[^】]{0,16}】|"
                    r"\|\s*(When|Involving|涉及|时间)\s*[:：][^|\n]*)", re.I)
# 回答在转述过去：说的是用户以前的话、以前定的事，或明说来自记忆。"我之前……"是助手说自己，不算。
CUE = re.compile(r"((?<!我)(?<!我们)(之前|以前|上次|此前|早先|过去|当初)[^，。；]{0,10}?(说|提|定|讲|要求|确认|强调|约定|决定|配|选)(过|的|了|下)|"
                 r"你(之前|以前|过去)的(记录|要求|规则|说法|决定)|记忆(里|中(?![枢心文台间]))|历史(记录|记忆)|EP ?(里|中|历史|记忆|记录)|你又?(说|提|讲|定|要求|确认|强调)过)")
_SENTENCE = re.compile(r"[^。！？!?\n]+")
_EDGE = "的了过是在和与"


def normalize(text: str) -> str:
    return _KEEP.sub("", str(text or "").casefold())


def strip_frame(text: str) -> str:
    return _FRAME.sub(" ", str(text or ""))


def _cjk(text: str) -> int:
    return len(_CJK.findall(text))


def numbers(text: str) -> set:
    """去掉日期与时刻后，四位以上有效数字的数。整百整千、年份不算。"""
    out = set()
    for raw in _NUMBER.findall(_DATE.sub(" ", str(text or ""))):
        value = raw.replace(",", "")
        core = value.replace(".", "").strip("0")
        if len(core) >= 4 and not re.fullmatch(r"(19|20)\d\d", value):
            out.add(value)
    return out


def identifiers(text: str) -> set:
    """像路径、文件名、版本号的英文串；"session/project"这类普通词组合不算。"""
    out = set()
    for raw in _IDENT.findall(str(text or "")):
        if len(raw) >= 10 and (any(c.isdigit() for c in raw) or sum(raw.count(c) for c in "._-/") >= 2):
            out.add(raw.casefold())
    return out


class Elsewhere:
    """除记忆以外，模型还能从哪里看到同样的内容。按会话顺序往里加，不重复整理前文。"""

    def __init__(self, texts=()):
        self.numbers: set = set()
        self.norms: list = []
        for text in texts:
            self.add(text)

    def add(self, text) -> None:
        text = str(text or "")
        if text:
            self.numbers.update(x.replace(",", "") for x in re.findall(r"\d[\d,]*(?:\.\d+)?", text))
            self.norms.append(normalize(text))

    def __contains__(self, fragment: str) -> bool:
        return any(fragment in norm for norm in self.norms)


def _common(a: str, b: str, size: int) -> list:
    blocks = SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks()
    return [a[m.a:m.a + m.size] for m in blocks if m.size >= size]


def _novel_runs(phrase: str, other: Elsewhere) -> list:
    """phrase 里别处没出现过的连续段：任一 MIN_PHRASE 长的窗口在别处没有才算新。"""
    runs, start = [], None
    last = len(phrase) - MIN_PHRASE
    for i in range(last + 1):
        fresh = phrase[i:i + MIN_PHRASE] not in other
        if fresh and start is None:
            start = i
        if start is not None and (not fresh or i == last):
            runs.append(phrase[start:(i if fresh else i - 1) + MIN_PHRASE])
            start = None
    return runs


def evidence(memory: str, answer: str, answer_norm: str, answer_grams: set, other: Elsewhere) -> tuple[list, bool]:
    """(只见于这条记忆的片段, 是否另有别处也有的重合)。"""
    new, seen = [], False
    for value in sorted(numbers(memory) & numbers(answer)):
        if value in other.numbers:
            seen = True
        else:
            new.append(value)
    for value in sorted(identifiers(memory) & identifiers(answer)):
        if normalize(value) in other:
            seen = True
        else:
            new.append(value)
    m_norm = normalize(memory)
    if any(m_norm[i:i + MIN_PHRASE] in answer_grams for i in range(len(m_norm) - MIN_PHRASE + 1)):
        for phrase in _common(m_norm, answer_norm, MIN_PHRASE):
            if _cjk(phrase) < 5:
                continue
            runs = [r for r in _novel_runs(phrase, other) if _cjk(r) >= 5]
            new.extend(runs)
            seen = seen or not runs
    return new, seen


def cue_sentences(answer: str) -> list:
    return [m.group(0).strip() for m in _SENTENCE.finditer(str(answer or "")[:MAX_ANSWER]) if CUE.search(m.group(0))]


def stated_fragments(memory_norm: str, sentence: str, other: Elsewhere) -> list:
    """转述句与记忆共有、别处没有的片段；凑不够分量返回空。"""
    parts = [p for p in (b.strip(_EDGE) for b in _common(memory_norm, normalize(sentence), 3)) if len(p) >= 2 and p not in other]
    mixed = [p for p in parts if _cjk(p) >= 2]
    total, cjk = sum(map(len, mixed)), sum(map(_cjk, mixed))
    if (total >= 6 and cjk >= 4) or (total >= 8 and cjk >= 2):
        return mixed
    return [p for p in parts if len(p) >= 15]


def judge(answer: str, items: list, other: Elsewhere) -> list:
    """items：[{id, text}] → 逐条 {id, verdict, shared, evidence}。shared：同批另一条记忆也含同样内容，归不到单条。"""
    answer = str(answer or "")[:MAX_ANSWER]
    folded, a_norm = answer.casefold(), normalize(answer)
    grams = {a_norm[i:i + MIN_PHRASE] for i in range(len(a_norm) - MIN_PHRASE + 1)}
    sentences = cue_sentences(answer)
    rows, norms = [], []
    for item in items or []:
        mid = str(item.get("id") or "")
        if not mid:
            continue
        memory = strip_frame(item.get("text"))
        m_norm = normalize(memory)
        stated = max((stated_fragments(m_norm, s, other) for s in sentences), key=lambda f: sum(map(len, f)), default=[])
        new, seen = evidence(memory, answer, a_norm, grams, other)
        if len(mid) >= 8 and mid.casefold() in folded:
            verdict, found = "cited", stated or new
        elif stated:
            verdict, found = "stated", stated
        elif new:
            verdict, found = "possible", new
        else:
            verdict, found = ("elsewhere" if seen else "none"), []
        rows.append({"id": mid, "verdict": verdict, "shared": False, "evidence": found[:6]})
        norms.append(m_norm)
    for i, row in enumerate(rows):
        if row["evidence"]:
            row["shared"] = any(j != i and rows[j]["id"] != row["id"] and all(normalize(f) in norm for f in row["evidence"])
                                for j, norm in enumerate(norms))
    return rows


# ---------------------------------------------------------------- 适配器没留正文的行

INJECTION_MARK = "<evolving_profile_"      # 注入块所在的行本身就是记忆，不能当成"别处也有"
_MODEL_ROWS = {"assistant", "reasoning", "PLANNER_RESPONSE", "agent_reasoning", "agent_message", "function_call", "custom_tool_call"}


def _strings(value, out: list) -> None:
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            _strings(v, out)
    elif isinstance(value, list):
        for v in value:
            _strings(v, out)


def _visible(number: int, raw, skip: set):
    if number in skip:
        return None
    try:
        row = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(row, dict):
        return None
    payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
    if {str(row.get("type")), str(payload.get("type")), str(payload.get("role"))} & _MODEL_ROWS:
        return None
    parts: list = []
    _strings(row, parts)
    text = "\n".join(parts)
    return None if INJECTION_MARK in text else (number, text)


def visible_lines(path: str, skip: set):
    """逐行给出 (行号, 文字)：模型在这个会话里能看到、但适配器只留了指针的行——工具返回、附件、续接摘要。

    skip 是已经以用户话或助手话出现过的行。模型自己写的行（含工具参数、思考）与 EP 注入行不算。"""
    if str(path).endswith(".zst"):
        from adapters import codex  # events 目录已由 outcome_signals 放进 sys.path
        pairs = codex._lines(str(path))
    else:
        pairs = _file_lines(path)
    for number, raw in pairs:
        found = _visible(number, raw, skip)
        if found:
            yield found


def _file_lines(path):
    with open(path, "rb") as handle:
        yield from enumerate(handle, 1)


def judge_session(session: dict, path: str, delivered: dict) -> dict:
    """{turn_index: 逐条判断}。delivered：turn_index → [{id, text}]（那一轮实际送达的记忆）。"""
    if not delivered:
        return {}

    def number(locator) -> int:
        return int(locator) if str(locator).isdigit() else 0

    turns = session["turns"]
    skip = {number(t["locator"]) for t in turns}
    skip |= {number(e.get("source_locator")) for t in turns for e in t["events"] if e.get("event_type") != "tool_result"}
    lines = visible_lines(path, skip)
    pending = next(lines, None)
    other, out, last = Elsewhere(), {}, max(delivered)
    for i, turn in enumerate(turns):
        end = number(turns[i + 1]["locator"]) if i + 1 < len(turns) else 0
        other.add(turn["text"])
        while pending and (not end or pending[0] < end):
            other.add(pending[1])
            pending = next(lines, None)
        answer = "\n".join(turn["answer"])
        if turn["index"] in delivered and answer.strip():
            out[turn["index"]] = judge(answer, delivered[turn["index"]], other)
        if turn["index"] >= last:
            break
        other.add(answer)
    return out
