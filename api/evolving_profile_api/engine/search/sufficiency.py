"""Evidence sufficiency (D6) and cross-layer agreement (D7) — deterministic labels only.

Both produce *annotations* on a recall response. Nothing here removes or reorders a result: the
caller (the model reading the memories) decides what to do with "this looks like half the answer".

D6 ``assess_sufficiency``: does the candidate set contain the *kind* of thing the question asks
for? A question that asks "how much / how many / what percentage" needs a number in some
candidate; "when / what date" needs a date; "which version" needs a version string; a question
about several named objects ("A 和 B 的区别") needs a candidate that mentions each. The check is
shallow on purpose — it can say "no candidate has a date although a date was asked for", never
"this candidate is the right date".

D7 ``assess_cross_layer``: the same claim stated at up to three layers — the raw fact, the
observation consolidated from it, the source chunk text the fact came from. A claim all present
layers agree on (every typed value of one layer appears in the other, or the texts overlap
strongly) is labelled ``consistent``; layers that give different values of the same type are
``conflict``; a claim visible in one layer only is ``single_layer``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

SUFFICIENCY_VERSION = "recall-sufficiency.v1"
CROSS_LAYER_VERSION = "recall-cross-layer.v1"

# ---- what the question asks for
_ASK_NUMBER = re.compile(
    r"多少|几个|几人|几次|几天|几年|几月|几点|几位|几条|几台|多长|多久|多大|多高|多重|多远|多快|多贵|数量|数目|金额|价格|费用|预算|成本|"
    r"比例|占比|百分比|多少钱|how many|how much|how long|how often|what percent|what is the (?:price|cost|number)",
    re.I,
)
_ASK_DATE = re.compile(
    r"什么时候|何时|哪天|哪一天|几号|几月几|哪年|哪一年|哪个月|日期|时间点|什么时间|when\b|what date|which day|what year",
    re.I,
)
_ASK_VERSION = re.compile(r"哪个版本|什么版本|版本号|几版|which version|what version", re.I)

# ---- what a candidate contains
_HAS_DIGIT = re.compile(r"\d")
_HAS_NUMBER_UNIT = re.compile(
    r"\d+(?:[.,]\d+)?\s*(?:%|％|元|块|万|亿|人|位|名|台|个|条|次|天|小时|分钟|秒|年|月|周|倍|GB|MB|KB|TB|ms)(?![A-Za-z])|"
    r"[一二两三四五六七八九十百千万]+\s*(?:元|块|人|位|名|台|个|条|次|天|小时|分钟|年|月|周|倍)"
)
_HAS_DATE = re.compile(
    r"\d{4}\s*[-/.年]\s*\d{1,2}(?:\s*[-/.月]\s*\d{1,2})?|\d{1,2}\s*月\s*\d{1,2}\s*(?:日|号)|"
    r"(?<!\d)\d{1,2}[-/]\d{1,2}(?!\d)|\d{4}年|(?:周|星期)[一二三四五六日天]|"
    r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2}\b",
    re.I,
)
_HAS_VERSION = re.compile(r"(?<![\w.])v?\d+\.\d+(?:\.\d+)*(?![\w])", re.I)

# ---- multiple objects: "A和B", "A与B", "A、B", "A还是B", "A vs B", "分别 / 各 / 对比 / 比较 / 区别"
_COORD_SPLIT = re.compile(r"\s*(?:和|与|及|跟|同|、|还是|或者|对比|比较|区别于|\bvs\.?\b|\band\b|\bor\b)\s*", re.I)
_MULTI_CUE = re.compile(r"分别|各自|对比|比较|区别|差异|不同|哪个更|还是|\bvs\.?\b|\bcompare|difference", re.I)
_QUESTION_TAIL = re.compile(
    r"(?:的|之间)?(?:区别|差异|不同|对比|比较|分别|各|是什么|是啥|怎么样|如何|哪个好|谁更|有什么|怎么|吗|呢|\?|？).*$",
    re.I,
)
_LEAD_FILLER = re.compile(r"^(?:请|帮我|麻烦|我想知道|想知道|告诉我|说说|讲讲|比较一下|对比一下|比较|对比|分别)+")


def asked_kinds(query: str) -> list[str]:
    kinds = []
    if _ASK_NUMBER.search(query):
        kinds.append("number")
    if _ASK_DATE.search(query):
        kinds.append("date")
    if _ASK_VERSION.search(query):
        kinds.append("version")
    return kinds


def has_kind(text: str, kind: str) -> bool:
    if kind == "number":
        return bool(_HAS_NUMBER_UNIT.search(text)) or (bool(_HAS_DIGIT.search(text)) and not _HAS_DATE.search(text))
    if kind == "date":
        return bool(_HAS_DATE.search(text))
    if kind == "version":
        return bool(_HAS_VERSION.search(text))
    return False


def query_objects(query: str) -> list[str]:
    """Named objects the question compares or enumerates (2+), else ``[]``. Conservative."""
    if not _MULTI_CUE.search(query) and not re.search(r"[和与及跟同、]", query):
        return []
    body = _LEAD_FILLER.sub("", query.strip())
    body = _QUESTION_TAIL.sub("", body)
    parts = [p.strip(" ，,。.：:()（）\"'“”「」") for p in _COORD_SPLIT.split(body)]
    parts = [p for p in parts if 2 <= len(p) <= 20 and not re.fullmatch(r"[\d\W]+", p)]
    # "A和B" inside a longer clause keeps the clause tail on B; trim leading clause words on A
    seen: list[str] = []
    for p in parts:
        if p not in seen:
            seen.append(p)
    return seen[:6] if len(seen) >= 2 else []


@dataclass
class Sufficiency:
    verdict: str  # sufficient | partial | insufficient | not_applicable
    asked: list[str]
    missing_kinds: list[str]
    objects: list[dict[str, Any]]
    candidates_checked: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": SUFFICIENCY_VERSION,
            "verdict": self.verdict,
            "asked": self.asked,
            "missing_kinds": self.missing_kinds,
            "objects": self.objects,
            "candidates_checked": self.candidates_checked,
            "note": "deterministic shape check on the returned candidates; a label, not a filter",
        }


def assess_sufficiency(query: str, texts: list[str], *, top_k: int = 20) -> Sufficiency:
    """Whether ``texts`` (best first) hold the kinds of evidence the question asks for."""
    checked = texts[:top_k]
    if not checked:
        return Sufficiency("insufficient", [], [], [], 0)
    kinds = asked_kinds(query)
    missing = [k for k in kinds if not any(has_kind(t, k) for t in checked)]
    objects = []
    for obj in query_objects(query):
        key = obj.casefold()
        objects.append({"object": obj, "covered": any(key in t.casefold() for t in checked)})
    uncovered = [o for o in objects if not o["covered"]]
    if not kinds and not objects:
        verdict = "not_applicable"
    elif missing or uncovered:
        verdict = "partial"
    else:
        verdict = "sufficient"
    return Sufficiency(verdict, kinds, missing, objects, len(checked))


# ------------------------------------------------------------------ D7

_VALUE_PATTERNS = {
    "date": re.compile(r"\d{4}[-/.年]\d{1,2}(?:[-/.月]\d{1,2})?|\d{1,2}月\d{1,2}[日号]"),
    "percent": re.compile(r"\d+(?:\.\d+)?\s*(?:%|％)"),
    "version": re.compile(r"(?<![\w.])v?\d+\.\d+(?:\.\d+)+(?![\w])", re.I),
    "number": re.compile(r"(?<![\w.])\d+(?:[.,]\d+)?\s*(?:元|万|亿|人|位|台|个|条|次|天|小时|分钟|倍|GB|MB|ms)"),
}


def typed_values(text: str) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for kind, rx in _VALUE_PATTERNS.items():
        vals = {re.sub(r"\s+", "", m.group(0)).lower().lstrip("v") for m in rx.finditer(text or "")}
        if vals:
            out[kind] = vals
    return out


def _bigrams(text: str) -> set[str]:
    t = re.sub(r"\s+", "", (text or "").casefold())
    return {t[i : i + 2] for i in range(len(t) - 1)}


def overlap(a: str, b: str) -> float:
    ba, bb = _bigrams(a), _bigrams(b)
    if not ba or not bb:
        return 0.0
    return len(ba & bb) / min(len(ba), len(bb))


@dataclass
class CrossLayer:
    label: str  # consistent | conflict | single_layer
    layers: list[str]
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {"version": CROSS_LAYER_VERSION, "label": self.label, "layers": self.layers, "detail": self.detail}


def assess_cross_layer(claim_layer: str, claim: str, others: dict[str, list[str]], *, min_overlap: float = 0.3) -> CrossLayer:
    """Agreement of ``claim`` (text of one layer) with the same claim at other layers.

    ``others`` maps a layer name (``fact`` / ``observation`` / ``source_text``) to the texts of
    that layer related to the claim (an observation's source facts, a fact's source chunk).
    """
    present = {k: [t for t in v if t] for k, v in others.items() if any(v)}
    layers = [claim_layer, *sorted(present)]
    if not present:
        return CrossLayer("single_layer", [claim_layer], "no related text at another layer")
    claim_vals = typed_values(claim)
    conflicts: list[str] = []
    agreed = 0
    for layer, texts in present.items():
        other_vals: dict[str, set[str]] = {}
        for t in texts:
            for kind, vals in typed_values(t).items():
                other_vals.setdefault(kind, set()).update(vals)
        layer_conflict = False
        layer_agree = False
        for kind, vals in claim_vals.items():
            if kind in other_vals:
                if vals & other_vals[kind]:
                    layer_agree = True
                else:
                    layer_conflict = True
                    conflicts.append(f"{kind}@{layer}")
        if not claim_vals:
            layer_agree = max(overlap(claim, t) for t in texts) >= min_overlap
        elif not layer_conflict and not layer_agree:
            layer_agree = max(overlap(claim, t) for t in texts) >= min_overlap
        if layer_agree and not layer_conflict:
            agreed += 1
    if conflicts:
        return CrossLayer("conflict", layers, "different values of the same type: " + ", ".join(sorted(set(conflicts))))
    if agreed == len(present):
        return CrossLayer("consistent", layers, f"{agreed} other layer(s) agree")
    return CrossLayer("single_layer", layers, "other layers present but do not clearly restate the claim")

