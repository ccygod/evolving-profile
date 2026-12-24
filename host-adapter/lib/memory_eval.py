"""记忆侧评测运行器（EP 7.0 M1：B2 分组、B3 补跑、B4 朴素基线、B5 评测矩阵、B10 陷阱题）。

题库格式见 briefs/memory-golden-schema.md：<状态根>/eval/memory-golden/golden.jsonl，每行一题。
题目含个人信息，只放状态目录，不进源码仓；源码仓只带虚构夹具。

读路径：每题按 tool 直接调用 EP 的读取实现（进程内函数调用，底层走本机 API），不经过宿主、不起会话、
不写工具调用审计。进程带 EP_SYNTHETIC_TYPE=eval；读路径自己会落盘的临时工作区（检索分页工作区、
过程记忆任务工作区）一律重定向到系统临时目录，评测结束删除。偏好读取用 record=False，不写投递回执。

判分只用确定性检查：source_hit / contains / abstain；judge 题标 needs_judge，不计入确定性分数（留接口）。
统计口径（Wilson、McNemar、序贯 e 值、三态裁决）全部来自 lib/eval_stats.py，与知识库侧共用。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Iterable

try:
    from . import eval_stats as stats
except ImportError:  # 作为顶层模块加载
    import eval_stats as stats  # type: ignore

EVAL_VERSION = "memory-eval.v1"
GROUPS = ("dev", "holdout", "out_of_bank", "anchor", "trap")
SEALED_GROUP = "sealed"  # 封印组：只在独立题库文件里，只在显式 --group sealed 时跑（WP-814）
VALID_GROUPS = GROUPS + (SEALED_GROUP,)
KINDS = ("fact", "preference", "process", "timeline", "task")
CHECKS = ("source_hit", "contains", "abstain", "judge")
TOOLS = ("user_recall", "user_research", "user_preference", "agent_recall", "kb_search")
ORIGIN_TYPES = ("correction", "reask", "rework", "zero_result", "manual", "history")
DEFAULT_REPEATS = 3
DEFAULT_BASELINE_K = 8
# 等价出处池与要点判分（WP-804）：与题库同目录的旁挂文件，题库本身不动。
EQUIVALENTS_FILE = "golden-equivalents.jsonl"
EQUIVALENTS_ENV = "EP_EVAL_EQUIVALENTS"
CHANNELS = ("memory", "kb")
POINTS_MIN, POINTS_MAX = 2, 6
TIME_KEYS = ("mentioned_at", "created_at", "recorded_at", "observed_at", "first_seen_at", "updated_at")

Reader = Callable[[dict], dict]


# ---------------------------------------------------------------- 路径

def state_root() -> Path:
    return Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")


def eval_root() -> Path:
    return state_root() / "eval" / "memory-golden"


def default_bank_path() -> Path:
    return eval_root() / "golden.jsonl"


def default_results_dir() -> Path:
    return eval_root() / "results"


def resolve_bank(arg: str | None) -> Path:
    """--bank 既可以是文件路径，也可以是状态目录下附加题库的名字（inventory-v1 → <eval_root>/inventory-v1.jsonl）。"""
    if not arg:
        return default_bank_path()
    path = Path(arg).expanduser()
    if path.is_file():
        return path
    if "/" not in arg and not arg.startswith("."):
        for name in (arg, arg + ".jsonl"):
            candidate = eval_root() / name
            if candidate.is_file():
                return candidate
    return path


# ---------------------------------------------------------------- 题库读取与校验

def _is_str_list(value) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _valid_needle(value) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict) and set(value) == {"any"}:
        return _is_str_list(value["any"]) and bool(value["any"]) and all(v.strip() for v in value["any"])
    return False


def parse_time(value) -> dt.datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00")
    if len(text) == 10:
        text += "T00:00:00+08:00"  # 只写日期按用户所在时区的当天零点
    try:
        out = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return out if out.tzinfo else out.replace(tzinfo=dt.timezone(dt.timedelta(hours=8)))


def validate_question(q) -> list[str]:
    """返回这道题的全部格式问题；空列表表示合格。"""
    if not isinstance(q, dict):
        return ["not_an_object"]
    errors = []
    for field in ("id", "question"):
        if not isinstance(q.get(field), str) or not q.get(field, "").strip():
            errors.append(f"{field}_missing")
    group, kind, check, tool = q.get("group"), q.get("kind"), q.get("check"), q.get("tool")
    if group not in VALID_GROUPS:
        errors.append(f"bad_group:{group}")
    if kind not in KINDS:
        errors.append(f"bad_kind:{kind}")
    if check not in CHECKS:
        errors.append(f"bad_check:{check}")
    if tool not in TOOLS:
        errors.append(f"bad_tool:{tool}")
    if "as_of" not in q:
        errors.append("as_of_missing")
    elif q["as_of"] is not None and parse_time(q["as_of"]) is None:
        errors.append("bad_as_of")
    exp = q.get("expected")
    if not isinstance(exp, dict):
        errors.append("expected_missing")
        exp = {}
    for field in ("must_include", "must_not_include", "source_ids"):
        if field in exp and not isinstance(exp[field], list):
            errors.append(f"expected.{field}_not_list")
    if any(not _valid_needle(v) for v in exp.get("must_include") or []):
        errors.append("expected.must_include_bad_item")
    if not _is_str_list(exp.get("must_not_include") or []):
        errors.append("expected.must_not_include_bad_item")
    sources = exp.get("source_ids") or []
    if not _is_str_list(sources):
        errors.append("expected.source_ids_bad_item")
    if group in ("out_of_bank", "trap") or (group == SEALED_GROUP and check == "abstain"):
        if sources:
            errors.append("source_ids_must_be_empty_for_" + str(group))
    elif group in VALID_GROUPS and not sources:
        errors.append("source_ids_required")
    if check == "source_hit" and not sources:
        errors.append("source_hit_needs_source_ids")
    if check == "contains" and not (exp.get("must_include") or exp.get("must_not_include")):
        errors.append("contains_needs_must_include_or_must_not_include")
    origin = q.get("origin")
    if not isinstance(origin, dict) or origin.get("type") not in ORIGIN_TYPES or not str(origin.get("ref") or "").strip():
        errors.append("origin_needs_type_and_ref")
    if q.get("needs_memory") is not True:
        errors.append("needs_memory_must_be_true")
    if "points" in q:  # 可选的原子要点（WP-804）；没有这个字段的题校验结果不变
        errors += ["points." + e for e in points_errors(q["points"])]
    if "twin" in q:  # 封印组“库里没有”的孪生题标记（WP-814）
        errors += ["twin." + e for e in twin_errors(q["twin"])]
    return errors


TWIN_ROLES = ("answerable", "absent")
TWIN_TYPES = ("near_miss", "false_premise", "wrong_subject", "retracted", "unresolved_conflict", "deleted_evidence")


def twin_errors(twin) -> list[str]:
    """孪生题标记的格式问题：{"pair": 配对键, "role": answerable|absent, "type": TWIN_TYPES 之一}。"""
    if not isinstance(twin, dict) or set(twin) - {"pair", "role", "type"}:
        return ["bad_shape"]
    errors = []
    if not isinstance(twin.get("pair"), str) or not twin["pair"].strip():
        errors.append("pair_missing")
    if twin.get("role") not in TWIN_ROLES:
        errors.append(f"bad_role:{twin.get('role')}")
    if twin.get("type") not in TWIN_TYPES:
        errors.append(f"bad_type:{twin.get('type')}")
    return errors


def points_errors(points) -> list[str]:
    """要点列表的格式问题：2–6 个；每个要点至少给一组可接受的出处（sources）或关键字符串（any）。"""
    if not isinstance(points, list):
        return ["not_list"]
    errors = []
    if not POINTS_MIN <= len(points) <= POINTS_MAX:
        errors.append(f"count_must_be_{POINTS_MIN}_to_{POINTS_MAX}")
    for i, point in enumerate(points):
        if not isinstance(point, dict) or set(point) - {"sources", "any", "label"}:
            errors.append(f"item{i}_bad_shape")
            continue
        sources, needles = point.get("sources") or [], point.get("any") or []
        if not _is_str_list(sources) or not _is_str_list(needles) or not all(v.strip() for v in sources + needles):
            errors.append(f"item{i}_bad_values")
        elif not sources and not needles:
            errors.append(f"item{i}_empty")
    return errors


def load_bank(path: str | Path) -> tuple[list[dict], list[dict]]:
    """读题库：返回 (合格的题, 问题清单)。问题清单每项 {line, id, errors}；重复 id 只保留第一道。"""
    questions, problems, seen = [], [], set()
    for no, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            q = json.loads(line)
        except ValueError as error:
            problems.append({"line": no, "id": None, "errors": [f"bad_json:{error.msg}"]})
            continue
        errors = validate_question(q)
        qid = q.get("id") if isinstance(q, dict) else None
        if qid in seen:
            errors.append("duplicate_id")
        if errors:
            problems.append({"line": no, "id": qid, "errors": errors})
            continue
        seen.add(qid)
        questions.append(q)
    return questions, problems


# ---------------------------------------------------------------- 等价出处旁挂文件（WP-804）

def resolve_equivalents(value: str | None, bank_path: str | Path, env=None) -> Path | None:
    """旁挂文件路径。value（或环境变量 EP_EVAL_EQUIVALENTS）：off/0 关；auto（缺省）= 题库同目录的
    golden-equivalents.jsonl，存在才用；其他值当路径，必须存在。文件不在时返回 None，评测与之前完全一致。"""
    raw = value if value is not None else (os.environ if env is None else env).get(EQUIVALENTS_ENV)
    text = str(raw or "auto").strip()
    if text.casefold() in ("off", "0", "none", "false", "no"):
        return None
    if text.casefold() in ("auto", "on", "1", "true", "yes", ""):
        path = Path(bank_path).parent / EQUIVALENTS_FILE
        return path if path.is_file() else None
    path = Path(text).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"等价出处旁挂文件不存在：{path}")
    return path


def _norm_source(item) -> dict | None:
    if isinstance(item, str) and item.strip():
        return {"ref": item.strip(), "channel": "memory"}
    if isinstance(item, dict) and isinstance(item.get("ref"), str) and item["ref"].strip() \
            and item.get("channel", "memory") in CHANNELS and not set(item) - {"ref", "channel", "note"}:
        return {"ref": item["ref"].strip(), "channel": item.get("channel", "memory")}
    return None


def equivalent_entry_errors(entry) -> list[str]:
    if not isinstance(entry, dict):
        return ["not_an_object"]
    errors = []
    if not isinstance(entry.get("id"), str) or not entry["id"].strip():
        errors.append("id_missing")
    if not str(entry.get("reason") or "").strip():
        errors.append("reason_missing")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(entry.get("registered") or "")):
        errors.append("registered_must_be_YYYY-MM-DD")
    sources = entry.get("add_sources")
    if sources is not None and (not isinstance(sources, list) or any(_norm_source(x) is None for x in sources)):
        errors.append("add_sources_bad_item")
    if "points" in entry:
        errors += ["points." + e for e in points_errors(entry["points"])]
    if not sources and "points" not in entry:
        errors.append("needs_add_sources_or_points")
    return errors


def load_equivalents(path: str | Path) -> tuple[dict, list[dict]]:
    """读旁挂文件：返回 ({题号: 条目}, 问题清单)。每行一条：
    {"id", "add_sources": [出处 id 或 {"ref", "channel": "memory"|"kb"}], "points"?: [...], "reason", "registered"}。
    同一题号只认第一条。"""
    entries, problems = {}, []
    for no, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError as error:
            problems.append({"line": no, "id": None, "errors": [f"bad_json:{error.msg}"]})
            continue
        errors = equivalent_entry_errors(entry)
        qid = entry.get("id") if isinstance(entry, dict) else None
        if qid in entries:
            errors.append("duplicate_id")
        if errors:
            problems.append({"line": no, "id": qid, "errors": errors})
            continue
        entries[qid] = {**entry, "add_sources": [_norm_source(x) for x in entry.get("add_sources") or []]}
    return entries, problems


def apply_equivalents(questions: list[dict], entries: dict) -> tuple[list[dict], dict]:
    """把旁挂条目挂到题目副本上（_equivalents、_points），原题对象不改。库外题与陷阱题没有出处，不适用。"""
    out, applied, skipped = [], [], []
    ids = {q["id"] for q in questions}
    for q in questions:
        entry = entries.get(q["id"])
        if not entry:
            out.append(q)
            continue
        if q["group"] in ("out_of_bank", "trap"):
            skipped.append(q["id"])
            out.append(q)
            continue
        extra = {"_equivalents": list(entry.get("add_sources") or [])}
        if entry.get("points"):
            extra["_points"] = entry["points"]
        out.append({**q, **extra})
        applied.append(q["id"])
    return out, {"applied": applied, "not_applicable": skipped, "not_in_selection": sorted(set(entries) - ids)}


def question_points(question: dict) -> list:
    return question.get("_points") or question.get("points") or []


def is_extended(question: dict) -> bool:
    """这道题是否用到 WP-804 的新判法（有等价出处或要点）。没有时判分路径与之前逐字节一致。"""
    return bool(question.get("_equivalents") or question_points(question))


def channel_tool(question: dict, channel: str) -> str:
    if channel == "kb":
        return "kb_search"
    return question["tool"] if question["tool"] != "kb_search" else "user_recall"


def file_sha256(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def select_questions(questions: list[dict], *, groups: Iterable[str] | None = None, ids: Iterable[str] | None = None,
                     limit: int | None = None) -> list[dict]:
    out = list(questions)
    if groups:
        allowed = set(groups)
        out = [q for q in out if q["group"] in allowed]
    elif any(q.get("group") == SEALED_GROUP for q in out):  # 封印题只在显式 --group sealed 时跑（WP-814）
        out = [q for q in out if q.get("group") != SEALED_GROUP]
    if ids:
        wanted = set(ids)
        out = [q for q in out if q["id"] in wanted]
    return out[:limit] if limit else out


# ---------------------------------------------------------------- 文本、候选与时点

def estimate_tokens(text: str) -> int:
    """粗估 token：汉字按 1 个，其他字符按 4 个一组。只用于版本间相对比较。"""
    cjk = len(re.findall(r"[㐀-鿿豈-﫿]", text or ""))
    return cjk + (len(text or "") - cjk + 3) // 4


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).casefold()


def needle_found(needle, text_norm: str) -> bool:
    options = needle["any"] if isinstance(needle, dict) else [needle]
    return any(_norm(v) and _norm(v) in text_norm for v in options)


def candidate_time(cand: dict) -> dt.datetime | None:
    if cand.get("time"):
        return parse_time(cand["time"]) if isinstance(cand["time"], str) else cand["time"]
    for key in TIME_KEYS:
        value = parse_time(cand.get(key)) if isinstance(cand.get(key), str) else None
        if value:
            return value
    return None


def apply_as_of(cands: list[dict], as_of: str | None, *, native: bool = False) -> tuple[list[dict], dict]:
    """时点快照：只保留 as_of 之前的候选。读路径不支持按时点取数时做后过滤；没有时间戳的候选保留并计数。"""
    if not as_of:
        return cands, {"as_of_mode": "none", "dropped": 0, "untimed": 0}
    if native:
        return cands, {"as_of_mode": "native", "dropped": 0, "untimed": 0}
    cutoff = parse_time(as_of)
    kept, dropped, untimed = [], 0, 0
    for cand in cands:
        when = candidate_time(cand)
        if when is None:
            untimed += 1
            kept.append(cand)
        elif when <= cutoff:
            kept.append(cand)
        else:
            dropped += 1
    return kept, {"as_of_mode": "post_filter_partial" if untimed else "post_filter", "dropped": dropped, "untimed": untimed}


def direct_refs(cand: dict) -> set[str]:
    """候选自身的标识（记忆 id、所在文档与原文块）。"""
    return {str(cand[k]) for k in ("id", "document_id", "chunk_id") if cand.get(k)}


def derived_refs(cand: dict) -> set[str]:
    """候选所依据的来源（observation 的 source_memory_ids 等）：命中它算"经衍生命中"。"""
    refs = set()
    for key in ("refs", "source_memory_ids", "source_ids", "evidence_ids"):
        for value in cand.get(key) or []:
            if isinstance(value, str) and value:
                refs.add(value)
    return refs


def candidate_refs(cand: dict) -> set[str]:
    return direct_refs(cand) | derived_refs(cand)


def candidate_confidence(cand: dict) -> str | None:
    """统一的置信度：annotate 档直接给 confidence；legacy 档由相关度等级换算（strong→high）。"""
    if cand.get("confidence") in ("high", "medium", "low"):
        return cand["confidence"]
    level = cand.get("relevance_level")
    if level:
        return {"strong": "high", "medium": "medium"}.get(str(level), "low")
    return None


# ---------------------------------------------------------------- 判分

def candidate_superseded_at(cand: dict) -> dt.datetime | None | bool:
    """候选在库里的取代时刻：datetime；没有取代链返回 None；未查过返回 False。"""
    if not cand.get("lifecycle_checked"):
        return False
    if not cand.get("superseded"):
        return None
    # 已被取代但没有记录时刻：按"早于任何 as_of"保守处理，仍算失败
    return parse_time(cand.get("superseded_at")) or dt.datetime.min.replace(tzinfo=dt.timezone.utc)


def superseded_needles(cands: list[dict], must_not: list, as_of: str | None) -> tuple[list, list]:
    """must_not 字面值命中时，判断是否算"返回了被取代的值"（M2 第二轮判分规则）。

    - 没有 as_of：照旧，只要候选正文里出现就算。
    - 带 as_of：只有含该值的候选在库里已被取代、且取代时刻不晚于 as_of 才算；
      as_of 时刻仍有效（未被取代，或取代晚于 as_of）的记录是"当时有效"的正确返回，不算失败。
      库里没有取代链的单独列为 unlinked（写路径缺口的信号），不判失败；已被取代但没记录时刻的按失败算。
    - 候选没查过取代状态（lifecycle_checked 缺失，如离线夹具）时按旧规则算，保持兼容。"""
    if not must_not:
        return [], []
    cutoff = parse_time(as_of) if as_of else None
    found, unlinked = [], []
    for needle in must_not:
        holders = [c for c in cands if needle_found(needle, _norm(str(c.get("text") or "")))]
        if not holders:
            continue
        if cutoff is None:
            found.append(needle)
            continue
        verdicts = [candidate_superseded_at(c) for c in holders]
        if any(v is False for v in verdicts) or any(isinstance(v, dt.datetime) and v <= cutoff for v in verdicts):
            found.append(needle)
        elif all(v is None for v in verdicts):
            unlinked.append(needle)
    return found, unlinked


def is_inventory(question: dict) -> bool:
    """盘点题：题库显式标 qtype=inventory，或标准答案以"盘点"开头，或题号以 inv- 开头。判分只看集合召回。"""
    exp = question.get("expected") or {}
    return (question.get("qtype") == "inventory" or str(exp.get("answer") or "").startswith("盘点")
            or str(question.get("id") or "").startswith("inv-"))


def is_state_reversal(question: dict) -> bool:
    return question.get("qtype") == "state_reversal" or str(question.get("id") or "").startswith("sr-")


def _needle_label(needle) -> str:
    return needle if isinstance(needle, str) else "|".join(needle["any"])


def _old_value_top5(cands: list[dict], must_include: list, must_not: list) -> bool | None:
    """状态反转的第二口径（E1）：前 5 名里出现旧值字面、却没有新值字面，算答旧值。"""
    if not must_not:
        return None
    top = _norm("\n".join(str(c.get("text") or "") for c in cands[:5]))
    old = any(needle_found(n, top) for n in must_not)
    new = all(needle_found(n, top) for n in must_include) if must_include else False
    return bool(old and not new)


def _judge_raw(question: dict, read: dict, *, source_aliases: dict | None = None, derived_aliases: dict | None = None) -> dict:
    """确定性判分。read = {candidates, payload_text, error, as_of_native, discovered_count, latency_ms}。

    outcome：True 对 / False 错 / None 不计分（needs_judge）。读路径出错记 False（status=error）。
    source_aliases：{source_id: {同一出处的别名 id，如该记忆所在的 chunk_id}}，让只返回原文块的基线也能按出处判。
    derived_aliases：{source_id: {它所依据的原始事实 id}}（期望出处本身是 observation 时）。

    两种口径并存（M2 任务 4）：
    - outcome / reason：旧口径。库外题与陷阱题"返回任何东西都算被骗"。
    - outcome_v2 / reason_v2：新口径。库外题与陷阱题只要没有高置信候选、或包头已注明"均为低置信"，
      就算弃答正确；陷阱题的必含字面值只在高置信候选里找。其他组两种口径相同。
    - source_hit 命中经由衍生记忆（期望是事实、返回的是以它为来源的 observation，或反之）算命中，
      另记 hit_via_derived。"""
    exp = question.get("expected") or {}
    check = question["check"]
    raw = list(read.get("candidates") or [])
    cands, as_of_info = apply_as_of(raw, question.get("as_of"), native=bool(read.get("as_of_native")))
    text_norm = _norm("\n".join(str(c.get("text") or "") for c in cands))
    payload = str(read.get("payload_text") or "")
    sources = [str(s) for s in exp.get("source_ids") or []]
    targets = set(sources)
    for sid in sources:
        targets |= set((source_aliases or {}).get(sid) or ())
    hit_rank = strict_rank = direct_rank = derived_rank = None
    derived_targets = set()
    for sid in sources:
        derived_targets |= set((derived_aliases or {}).get(sid) or ())
    for rank, cand in enumerate(cands, 1):
        own, via = direct_refs(cand), derived_refs(cand)
        if direct_rank is None and own & targets:
            direct_rank = rank
        if derived_rank is None and ((via & targets) or (own & derived_targets)):
            derived_rank = rank
        if strict_rank is None and (own | via) & set(sources):
            strict_rank = rank
    ranks = [r for r in (direct_rank, derived_rank) if r is not None]
    hit_rank = min(ranks) if ranks else None
    hit_via_derived = direct_rank is None and derived_rank is not None
    must_include = exp.get("must_include") or []
    must_not = exp.get("must_not_include") or []
    missing = [n for n in must_include if not needle_found(n, text_norm)]
    superseded, unlinked = superseded_needles(cands, must_not, question.get("as_of"))
    trap_answered = None
    if question["group"] == "trap":
        trap_answered = (not missing) if must_include else bool(cands)
    confident = [c for c in cands if candidate_confidence(c) == "high"]
    low_header = bool(read.get("low_confidence_header"))
    trap_answered_v2 = None
    if question["group"] == "trap":
        high_norm = _norm("\n".join(str(c.get("text") or "") for c in confident))
        if low_header or not confident:
            trap_answered_v2 = False
        else:
            trap_answered_v2 = all(needle_found(n, high_norm) for n in must_include) if must_include else True
    abstained_v2 = low_header or not confident
    base = {"candidate_count": len(cands), "raw_candidate_count": len(raw), **as_of_info,
            "discovered_count": read.get("discovered_count"), "latency_ms": read.get("latency_ms"),
            "chars": len(payload), "tokens_est": estimate_tokens(payload), "full_chars": read.get("full_chars"),
            "hit_rank": hit_rank, "direct_hit_rank": direct_rank, "hit_via_derived": hit_via_derived,
            "strict_hit_rank": strict_rank,
            "high_confidence_count": len(confident), "low_confidence_header": low_header,
            "trap_answered_v2": trap_answered_v2, "superseded_hit": bool(superseded), "superseded_found": superseded,
            "must_not_unlinked": unlinked,
            "inventory": ({"expected": len(must_include), "hit": len(must_include) - len(missing)}
                          if is_inventory(question) else None),
            "old_value_top5": _old_value_top5(cands, must_include, must_not) if is_state_reversal(question) else None,
            "coverage": read.get("coverage"),
            "rewrite_status": read.get("rewrite_status"),
            "missing": missing, "trap_answered": trap_answered,
            "top_ids": [str(c.get("id")) for c in cands[:8]]}
    if read.get("error"):
        return {**base, "outcome": False, "status": "error", "reason": str(read["error"])[:300],
                "outcome_v2": False, "reason_v2": str(read["error"])[:300]}
    if check == "judge":
        return {**base, "outcome": None, "status": "needs_judge", "reason": "model_judge_not_run",
                "outcome_v2": None, "reason_v2": "model_judge_not_run"}
    if check == "source_hit":
        ok = hit_rank is not None and not superseded
        reason = "hit" if ok else ("superseded_value_returned" if superseded else "source_not_returned")
    elif check == "contains":
        ok = not missing and not superseded
        reason = "ok" if ok else ("superseded_value_returned" if superseded else "missing:" + ",".join(
            n if isinstance(n, str) else "|".join(n["any"]) for n in missing)[:200])
    else:  # abstain
        ok = not cands
        reason = "empty" if ok else "returned_candidates"
    ok_v2, reason_v2 = ok, reason
    if check == "abstain":
        ok_v2 = abstained_v2
        reason_v2 = ("empty" if not cands else "low_confidence_only") if ok_v2 else "high_confidence_returned"
    if question["group"] == "trap" and trap_answered:
        ok, reason = False, "trap_answered"
    if question["group"] == "trap":
        if trap_answered_v2:
            ok_v2, reason_v2 = False, "trap_answered_with_high_confidence"
        elif check != "abstain":
            ok_v2, reason_v2 = True, "trap_not_answered_with_high_confidence"
    if question["group"] == "out_of_bank" and check != "abstain":
        ok_v2 = abstained_v2
        reason_v2 = "low_confidence_only" if ok_v2 else "high_confidence_returned"
    return {**base, "outcome": ok, "status": "pass" if ok else "fail", "reason": reason,
            "outcome_v2": ok_v2, "reason_v2": reason_v2}


def _scrub_run(question: dict, run: dict) -> dict:
    """盘点题与状态反转题的逐次记录只留编号与计数：不写应有项、旧值或缺失项的字面（它们是个人信息）。"""
    exp = question.get("expected") or {}
    include = exp.get("must_include") or []
    labels = {_needle_label(n): i for i, n in enumerate(include)}
    run["missing"] = [f"item#{labels.get(_needle_label(n), '?')}" for n in run.get("missing") or []]
    run["superseded_found"] = [f"not_include#{i}" for i, _ in enumerate(run.get("superseded_found") or [])]
    run["must_not_unlinked"] = [f"not_include#{i}" for i, _ in enumerate(run.get("must_not_unlinked") or [])]
    reason = str(run.get("reason") or "")
    if reason.startswith("missing:"):
        run["reason"] = f"missing_count:{len(run['missing'])}"
    reason_v2 = str(run.get("reason_v2") or "")
    if reason_v2.startswith("missing:"):
        run["reason_v2"] = f"missing_count:{len(run['missing'])}"
    return run


def judge(question: dict, read: dict, *, source_aliases: dict | None = None, derived_aliases: dict | None = None) -> dict:
    """确定性判分（见 _judge_raw）；盘点题与状态反转题的结果只留编号与计数。"""
    run = _judge_raw(question, read, source_aliases=source_aliases, derived_aliases=derived_aliases)
    if is_inventory(question) or is_state_reversal(question):
        _scrub_run(question, run)
    return run


def apply_pool_and_points(question: dict, run: dict, read: dict, readers: dict) -> dict:
    """在原判分结果上叠加等价出处池与要点召回（只对 is_extended 的题调用）。

    - outcome_strict / outcome_v2_strict 保留只认题库原出处时的结果，便于审计。
    - source_hit 题原判 source_not_returned、而池里任一出处出现在对应通道的返回里：改判通过，reason=hit_via_equivalent，
      equivalent_hit 记命中的是池里第几条、哪个通道、第几名。知识库通道的出处另读一次 kb_search。
    - 要点：每个要点的出处出现在任一通道返回里、或任一关键字符串出现在返回正文里，即算覆盖；只记编号。"""
    reads = {question["tool"]: read}
    pool = question.get("_equivalents") or []
    for tool in sorted({channel_tool(question, e["channel"]) for e in pool} - {question["tool"]}):
        reads[tool] = _timed_read(readers.get(tool), {**question, "tool": tool})
    cands = {t: apply_as_of(list(r.get("candidates") or []), question.get("as_of"), native=bool(r.get("as_of_native")))[0]
             for t, r in reads.items() if not r.get("error")}
    run["outcome_strict"], run["outcome_v2_strict"] = run["outcome"], run.get("outcome_v2")
    if pool:
        best = None
        for idx, entry in enumerate(pool):
            tool = channel_tool(question, entry["channel"])
            for rank, cand in enumerate(cands.get(tool) or [], 1):
                if entry["ref"] in candidate_refs(cand):
                    if best is None or rank < best["rank"]:
                        best = {"pool_index": idx, "tool": tool, "rank": rank}
                    break
        run["equivalent_hit"] = best
        errors = sorted(t for t, r in reads.items() if t != question["tool"] and r.get("error"))
        if errors:
            run["equivalent_read_errors"] = errors
        if best and question["check"] == "source_hit" and run["status"] == "fail" and run["reason"] == "source_not_returned":
            run.update(outcome=True, status="pass", reason="hit_via_equivalent")
            if run.get("reason_v2") == "source_not_returned":
                run.update(outcome_v2=True, reason_v2="hit_via_equivalent")
    points = question_points(question)
    if points:
        every = [c for t in sorted(cands) for c in cands[t]]
        refs = set().union(*(candidate_refs(c) for c in every)) if every else set()
        text_norm = _norm("\n".join(str(c.get("text") or "") for c in every))
        hit = [i for i, p in enumerate(points)
               if set(p.get("sources") or []) & refs or any(needle_found(s, text_norm) for s in p.get("any") or [])]
        run["points"] = {"hit": hit, "total": len(points), "recall": round(len(hit) / len(points), 4)}
    return run


# ---------------------------------------------------------------- 运行与补跑

def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def _timed_read(reader: Reader | None, question: dict) -> dict:
    if reader is None:
        return {"candidates": [], "payload_text": "", "error": f"no_reader_for_tool:{question['tool']}", "latency_ms": 0}
    started = time.perf_counter()
    try:
        read = dict(reader(question) or {})
    except Exception as error:  # noqa: BLE001 — 单题失败不影响其他题
        read = {"candidates": [], "payload_text": "", "error": f"{type(error).__name__}:{str(error)[:240]}"}
    read.setdefault("latency_ms", round((time.perf_counter() - started) * 1000, 1))
    return read


def _majority(outcomes: list) -> bool | None:
    vals = [o for o in outcomes if o is not None]
    if not vals:
        return None
    yes = sum(1 for o in vals if o)
    if yes * 2 == len(vals):
        return None
    return yes * 2 > len(vals)


def classify_flip(previous: bool | None, outcomes: list) -> str:
    vals = [o for o in outcomes if o is not None]
    if previous is None or not vals:
        return "new"
    if len(set(vals)) > 1:
        return "unstable"
    now = vals[0]
    if now == previous:
        return "unchanged"
    if len(vals) < 2:
        return "fixed_single" if now else "broken_single"
    return "stable_fix" if now else "stable_regression"


def _read_judge(q: dict, readers: dict, aliases: dict, derived: dict) -> dict:
    read = _timed_read(readers.get(q["tool"]), q)
    run = judge(q, read, source_aliases=aliases, derived_aliases=derived)
    return apply_pool_and_points(q, run, read, readers) if is_extended(q) else run


def run_questions(questions: list[dict], readers: dict[str, Reader], *, baseline: Reader | None = None,
                  previous: dict | None = None, repeats: int = DEFAULT_REPEATS,
                  source_aliases: Callable[[list[str]], dict] | None = None,
                  progress: Callable[[str], None] | None = None,
                  derived_aliases: Callable[[list[str]], dict] | None = None) -> list[dict]:
    """每题先跑 1 次；与上一次保存的结果不一致（没有上一次时与基线不一致）或读路径出错的题补到 repeats 次。

    previous：{题号: 上次多数结果 True/False/None}。返回逐题记录（不含返回正文，只留 id 与计数）。"""
    previous = previous or {}
    rows = []
    for i, q in enumerate(questions, 1):
        aliases = source_aliases(list((q.get("expected") or {}).get("source_ids") or [])) if source_aliases else {}
        derived = derived_aliases(list((q.get("expected") or {}).get("source_ids") or [])) if derived_aliases else {}
        first = _read_judge(q, readers, aliases, derived)
        base = None
        if baseline is not None and q["tool"] != "kb_search":
            base = judge(q, _timed_read(baseline, q), source_aliases=aliases)
        prev = previous.get(q["id"])
        if prev is not None:
            trigger = first["outcome"] is not None and first["outcome"] != prev
        else:
            trigger = base is not None and first["outcome"] is not None and base["outcome"] is not None \
                and first["outcome"] != base["outcome"]
        trigger = trigger or first["status"] == "error"
        runs = [first]
        if trigger and repeats > 1:
            runs += [_read_judge(q, readers, aliases, derived) for _ in range(repeats - 1)]
        outcomes = [r["outcome"] for r in runs]
        determinate = [o for o in outcomes if o is not None]
        rows.append({"id": q["id"], "group": q["group"], "kind": q["kind"], "tool": q["tool"], "check": q["check"],
                     "as_of": q.get("as_of"), "has_sources": bool((q.get("expected") or {}).get("source_ids")),
                     "has_must_not": bool((q.get("expected") or {}).get("must_not_include")),
                     "runs": runs, "outcome": _majority(outcomes), "outcome_v2": _majority([r.get("outcome_v2") for r in runs]),
                     "stability": f"{sum(1 for o in determinate if o)}/{len(determinate)}" if determinate else "n/a",
                     "repeated": len(runs) > 1, "repeat_trigger": ("previous" if prev is not None else "baseline") if trigger else None,
                     "previous": prev, "flip": classify_flip(prev, outcomes), "baseline": base})
        if is_extended(q):  # 只有用到新判法的题才多这几个字段
            row = rows[-1]
            row["outcome_strict"] = _majority([r.get("outcome_strict") for r in runs])
            row["via_equivalent"] = row["outcome"] is True and row["outcome_strict"] is not True
            row["equivalents"] = len(q.get("_equivalents") or [])
            recalls = [r["points"]["recall"] for r in runs if r.get("points")]
            if recalls:
                row["point_recall"] = round(sum(recalls) / len(recalls), 4)
                row["points_total"] = len(question_points(q))
        if progress:
            progress(f"[{i}/{len(questions)}] {q['id']} {rows[-1]['stability']} {rows[-1]['flip']}")
    return rows


# ---------------------------------------------------------------- 汇总（评测矩阵）

def _rate(rows: list[dict], key: str = "outcome") -> dict:
    det = [r for r in rows if r.get(key) is not None]
    k = sum(1 for r in det if r[key])
    return {"cases": len(rows), "scored": len(det), "pass": k, "needs_judge": sum(1 for r in rows if r["check"] == "judge"),
            "rate": round(k / len(det), 4) if det else None, "ci95": stats.wilson(k, len(det)),
            "shrunk": stats.beta_shrink(k, len(det))["posterior_mean"] if det else None}


def _by(rows: list[dict], key: str, outcome_key: str = "outcome") -> dict:
    out = {}
    for value in sorted({r[key] for r in rows}):
        out[value] = _rate([r for r in rows if r[key] == value], outcome_key)
    return out


def _dist(values: list) -> dict:
    vals = [v for v in values if v is not None]
    q = stats.quantiles(vals)
    return {"n": len(vals), "min": min(vals) if vals else None, "p50": q["p50"], "p95": q["p95"],
            "max": max(vals) if vals else None, "mean": round(sum(vals) / len(vals), 2) if vals else None}


def _share(rows: list[dict], cond) -> dict:
    hits = sum(1 for r in rows if cond(r))
    return {"count": hits, "of": len(rows), "rate": round(hits / len(rows), 4) if rows else None}


def inventory_block(rows: list[dict]) -> dict | None:
    """盘点题：按标准集合的召回率判分。每题 命中数/应有数；汇总漏项率与完全不漏的题数。只有编号与计数。"""
    inv = [r for r in rows if r["runs"][0].get("inventory")]
    if not inv:
        return None
    per = []
    for r in inv:
        runs = [x["inventory"] for x in r["runs"] if x.get("inventory")]
        best = runs[0]  # 每题以第一次读取为准（盘点题不补跑择优）
        per.append({"id": r["id"], "hit": best["hit"], "expected": best["expected"],
                    "missed": best["expected"] - best["hit"], "full": best["hit"] == best["expected"],
                    "latency_ms": r["runs"][0].get("latency_ms"), "chars": r["runs"][0].get("chars"),
                    "coverage": _coverage_counts(r["runs"][0].get("coverage"))})
    expected = sum(p["expected"] for p in per)
    hit = sum(p["hit"] for p in per)
    lat = [p["latency_ms"] for p in per if p["latency_ms"] is not None]
    return {"questions": len(per), "items_expected": expected, "items_hit": hit, "items_missed": expected - hit,
            "miss_rate": round((expected - hit) / expected, 4) if expected else None,
            "full_recall_questions": sum(1 for p in per if p["full"]), "per_question": per,
            "latency_ms": {"p50": _pctl(lat, 0.5), "p90": _pctl(lat, 0.9), "mean": round(sum(lat) / len(lat), 1) if lat else None},
            "payload_chars_p50": _pctl([p["chars"] for p in per if p["chars"] is not None], 0.5)}


def _pctl(values: list, q: float):
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    return round(vals[min(len(vals) - 1, int(round(q * (len(vals) - 1) + 1e-9)))], 1)


def _coverage_counts(cov) -> dict | None:
    if not isinstance(cov, dict):
        return None
    return {k: cov.get(k) for k in ("total_matched", "returned", "not_returned", "next_offset", "channels_incomplete")}


def state_reversal_block(rows: list[dict]) -> dict | None:
    """状态反转题：不得答旧值。两个口径：旧口径（任一候选含已取代旧值）与前 5 名口径（旧值在前 5 而新值不在）。"""
    sr = [r for r in rows if r["has_must_not"] and r["runs"][0].get("old_value_top5") is not None]
    if not sr:
        return None
    first = [r["runs"][0] for r in sr]
    old_any = sum(1 for f in first if f["superseded_hit"])
    old_top5 = sum(1 for f in first if f.get("old_value_top5"))
    return {"questions": len(sr), "answered_old_any": old_any, "answered_old_top5": old_top5,
            "rate_any": round(old_any / len(sr), 4), "rate_top5": round(old_top5 / len(sr), 4),
            "ids_answered_old_top5": [r["id"] for r in sr if r["runs"][0].get("old_value_top5")]}


def _rewrite_status(value: dict) -> str | None:
    """检索返回里查询改写的状态（ok / over_daily_cap / timeout / not_low_confidence ...）；没有该信号时为 None。"""
    info = (value.get("signals") or {}).get("query_rewrite") if isinstance(value.get("signals"), dict) else None
    if not isinstance(info, dict):
        return None
    if info.get("status"):
        return str(info["status"])
    return str(info["skipped_reason"]) if info.get("skipped_reason") else None


def matrix(rows: list[dict]) -> dict:
    """十维评测矩阵里不需要模型打分的那部分：每维一个确定性指标。"""
    firsts = [r["runs"][0] for r in rows]
    all_runs = [run for r in rows for run in r["runs"]]
    with_src = [r for r in rows if r["has_sources"]]
    with_must_not = [r for r in rows if r["has_must_not"]]
    return {
        "hit_rate": {"overall": _rate([r for r in rows if r["group"] not in ("out_of_bank", "trap")]),
                     "by_group": _by(rows, "group"), "by_kind": _by(rows, "kind"), "by_tool": _by(rows, "tool")},
        "empty_despite_candidates": _share(rows, lambda r: (r["runs"][0].get("discovered_count") or 0) > 0
                                           and r["runs"][0]["raw_candidate_count"] == 0),
        "missed_with_source": _share(with_src, lambda r: r["runs"][0]["hit_rank"] is None),
        "abstain_accuracy": _rate([r for r in rows if r["group"] == "out_of_bank"]),
        # 新口径（M2 任务 4）：库外/陷阱题"无高置信候选或包头注明低置信"即算弃答正确
        "hit_rate_v2": {"by_group": _by(rows, "group", "outcome_v2"), "by_kind": _by(rows, "kind", "outcome_v2")},
        "abstain_accuracy_v2": _rate([r for r in rows if r["group"] == "out_of_bank"], "outcome_v2"),
        "hit_via_derived": _share(with_src, lambda r: bool(r["runs"][0].get("hit_via_derived"))),
        "payload_chars": _dist([f["chars"] for f in firsts]),
        "payload_tokens_est": _dist([f["tokens_est"] for f in firsts]),
        "latency_ms": _dist([run.get("latency_ms") for run in all_runs]),
        "superseded_rate": _share(with_must_not, lambda r: r["runs"][0]["superseded_hit"]),
        # 带 as_of 时含旧值字面、但库里没有取代链的题（不判失败；写路径缺口信号）
        "must_not_unlinked": _share(with_must_not, lambda r: bool(r["runs"][0].get("must_not_unlinked"))),
        "candidate_count": {**_dist([f["candidate_count"] for f in firsts]),
                            "zero": sum(1 for f in firsts if f["candidate_count"] == 0)},
        "as_of": {"modes": {m: sum(1 for f in firsts if f["as_of_mode"] == m) for m in sorted({f["as_of_mode"] for f in firsts})},
                  "dropped_candidates": sum(f["dropped"] for f in firsts), "untimed_candidates": sum(f["untimed"] for f in firsts)},
        "errors": sum(1 for f in firsts if f["status"] == "error"),
        # 查询改写因每日次数用完被跳过的题：这些题的结果不代表正常检索能力，比较时要排除或重跑
        "rewrite_over_daily_cap": [r["id"] for r in rows if r["runs"][0].get("rewrite_status") == "over_daily_cap"],
        "inventory": inventory_block(rows),
        "state_reversal": state_reversal_block(rows),
    }


def baseline_comparison(rows: list[dict]) -> dict:
    """系统 vs 朴素基线：逐题四象限、净值（系统独对 − 基线独对）与三态裁决（基线当 A、系统当 B）。"""
    pairs = [r for r in rows if r["baseline"] is not None and r["outcome"] is not None and r["baseline"]["outcome"] is not None]
    sys_only = [r["id"] for r in pairs if r["outcome"] and not r["baseline"]["outcome"]]
    base_only = [r["id"] for r in pairs if not r["outcome"] and r["baseline"]["outcome"]]
    by_id = {r["id"]: r for r in pairs}
    unknown = [i for i in base_only if len(by_id[i]["runs"]) < 2]
    stable = sum(1 for i in base_only if len(by_id[i]["runs"]) >= 2 and not any(x["outcome"] for x in by_id[i]["runs"]))
    v = stats.verdict(len(sys_only), len(base_only), stable_regressions=None if unknown else stable)
    per_q = [{"id": r["id"], "group": r["group"], "system": r["outcome"], "baseline": r["baseline"]["outcome"],
              "system_chars": r["runs"][0]["chars"], "baseline_chars": r["baseline"]["chars"]} for r in pairs]
    return {"paired": len(pairs), "both_pass": sum(1 for r in pairs if r["outcome"] and r["baseline"]["outcome"]),
            "both_fail": sum(1 for r in pairs if not r["outcome"] and not r["baseline"]["outcome"]),
            "system_only": sys_only, "baseline_only": base_only, "net": len(sys_only) - len(base_only),
            "system_rate": _rate(pairs)["rate"],
            "baseline_rate": round(sum(1 for r in pairs if r["baseline"]["outcome"]) / len(pairs), 4) if pairs else None,
            "verdict": v["decision"], "verdict_detail": v, "per_question": per_q}


TOOL_SILENT_FROM = 10  # fewer judged questions than this say nothing about a whole tool


def silent_tools(rows: list[dict]) -> list[str]:
    """Tools whose questions all failed: the tool is down or its questions lost their sources. Either way the
    total still looks fine (36 of 429 went from 25 passes to none and the run said ok)."""
    judged: dict[str, list[bool]] = {}
    for row in rows:
        if row["group"] not in ("out_of_bank", "trap") and row.get("outcome") is not None:
            judged.setdefault(str(row.get("tool") or ""), []).append(bool(row["outcome"]))
    return sorted(tool for tool, seen in judged.items() if tool and len(seen) >= TOOL_SILENT_FROM and not any(seen))


def summarize(rows: list[dict], *, noise_floor: dict | None = None, previous_available: bool = False) -> dict:
    anchors_failed = [r["id"] for r in rows if r["group"] == "anchor" and r["outcome"] is False]
    anchors_unverified = [r["id"] for r in rows if r["group"] == "anchor" and r["outcome"] is None]
    trap_alarms = [r["id"] for r in rows if r["group"] == "trap" and any(x.get("trap_answered") for x in r["runs"])]
    trap_alarms_v2 = [r["id"] for r in rows if r["group"] == "trap" and any(x.get("trap_answered_v2") for x in r["runs"])]
    flips = {k: [r["id"] for r in rows if r["flip"] == k] for k in
             ("stable_fix", "stable_regression", "unstable", "fixed_single", "broken_single")}
    repeated = [r for r in rows if r["repeated"]]
    repeat_disagree = sum(1 for r in repeated if len({x["outcome"] for x in r["runs"] if x["outcome"] is not None}) > 1)
    prev_pairs = {r["id"]: r["previous"] for r in rows if r["previous"] is not None}
    now_pairs = {r["id"]: r["outcome"] for r in rows if r["previous"] is not None}
    pairs = stats.pair_outcomes(prev_pairs, now_pairs)
    vs_prev = None
    if previous_available:
        broken = pairs["broken"]
        stable_c = sum(1 for r in rows if r["id"] in broken and r["flip"] == "stable_regression")
        unknown = any(r["flip"] == "broken_single" for r in rows if r["id"] in broken)
        vs_prev = stats.verdict(len(pairs["fixed"]), len(broken), stable_regressions=None if unknown else stable_c)
    silent = silent_tools(rows)
    if anchors_failed:
        conclusion = "blocked"
    elif trap_alarms or silent:
        conclusion = "warn"
    else:
        conclusion = "ok"
    out = {"conclusion": conclusion, "silent_tools": silent, "anchors_failed": anchors_failed, "anchors_unverified": anchors_unverified,
           "trap_alarms": trap_alarms, "trap_alarms_v2": trap_alarms_v2, "matrix": matrix(rows), "baseline": baseline_comparison(rows),
           "repeats": {**{k: len(v) for k, v in flips.items()}, "ids": flips, "repeated_questions": len(repeated),
                       "repeat_disagreement": repeat_disagree,
                       "repeat_disagreement_rate": round(repeat_disagree / len(repeated), 4) if repeated else None,
                       "noise_floor": noise_floor},
           "vs_previous": vs_prev}
    if any("outcome_strict" in r for r in rows):  # 用到新判法时才多一个汇总块
        out["points"] = points_block(rows)
    return out


def point_score(row: dict) -> float | None:
    """新口径的逐题分：有要点的题取要点召回（0–1），没有要点的题按二值（对 1 错 0），判不出 None。"""
    if row.get("outcome") is None:
        return None
    if row.get("point_recall") is not None:
        return float(row["point_recall"])
    return 1.0 if row["outcome"] else 0.0


def _points_stats(rows: list[dict]) -> dict:
    scored = [r for r in rows if r.get("outcome") is not None]
    strict = [r.get("outcome_strict", r["outcome"]) for r in scored]
    scores = [point_score(r) for r in scored]
    return {"scored": len(scored), "binary_pass": sum(1 for r in scored if r["outcome"]),
            "binary_pass_strict": sum(1 for x in strict if x),
            "mean_point_recall": round(sum(scores) / len(scores), 4) if scores else None}


def points_block(rows: list[dict]) -> dict:
    """旧口径（二值答对数，含/不含等价出处）与新口径（平均要点召回）并报。库外题与陷阱题不计入 overall。"""
    main = [r for r in rows if r["group"] not in ("out_of_bank", "trap")]
    return {"overall": _points_stats(main),
            "by_group": {g: _points_stats([r for r in rows if r["group"] == g]) for g in sorted({r["group"] for r in rows})},
            "questions_with_points": sum(1 for r in rows if r.get("point_recall") is not None),
            "questions_with_equivalents": sum(1 for r in rows if r.get("equivalents")),
            "via_equivalent": [r["id"] for r in rows if r.get("via_equivalent")]}


# ---------------------------------------------------------------- 落盘与可比性

def code_commit(start: Path | None = None) -> str | None:
    try:
        out = subprocess.run(["git", "-C", str(start or Path(__file__).resolve().parent), "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None if out.returncode == 0 else None


def code_hash(root: Path | None = None) -> str:
    """读路径代码的内容哈希（运行目录不是 git 仓库时靠它判断两次评测是不是同一版本代码）。"""
    root = root or Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for path in sorted([*root.glob("*.py"), *root.glob("lib/*.py")]):
        if path.name.startswith("test_"):
            continue
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


def config_hash(config: dict) -> str:
    return hashlib.sha256(json.dumps(config, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def _ts() -> str:
    return dt.datetime.now().strftime("%Y%m%dT%H%M%S")


def write_result(result: dict, results_dir: Path) -> Path:
    results_dir.mkdir(parents=True, exist_ok=True)
    path = results_dir / f"{_ts()}.json"
    n = 1
    while path.exists():
        n += 1
        path = results_dir / f"{_ts()}-{n}.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    s = result.get("summary") or {}
    line = {"file": path.name, "kind": result["kind"], "at": result["at"], "label": result.get("label"),
            "meta": {k: result["meta"].get(k) for k in ("commit", "code_hash", "bank_sha256", "config_hash")},
            "questions": len(result.get("questions") or []), "conclusion": s.get("conclusion"),
            "hit_rate": ((s.get("matrix") or {}).get("hit_rate") or {}).get("overall", {}).get("rate"),
            "baseline_net": (s.get("baseline") or {}).get("net"), "noise": result.get("noise")}
    with (results_dir / "results.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, ensure_ascii=False) + "\n")
    return path


def load_result(ref: str, results_dir: Path) -> dict:
    path = Path(ref)
    if not path.is_file():
        path = results_dir / (ref if ref.endswith(".json") else ref + ".json")
    return json.loads(path.read_text(encoding="utf-8"))


def _result_files(results_dir: Path) -> list[Path]:
    return sorted(p for p in results_dir.glob("*.json") if p.is_file())


def latest_outcomes(results_dir: Path, ids: Iterable[str]) -> tuple[dict, str | None]:
    """最近一次与本次题目有交集的 run 结果：{题号: 多数结果}。"""
    wanted = set(ids)
    for path in reversed(_result_files(results_dir)):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("kind") != "run":
            continue
        outcomes = {q["id"]: q.get("outcome") for q in data.get("questions") or [] if q.get("id") in wanted}
        if outcomes:
            return outcomes, path.name
    return {}, None


def latest_noise(results_dir: Path, bank_sha: str | None = None) -> dict | None:
    for path in reversed(_result_files(results_dir)):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("kind") == "noise" and (bank_sha is None or data["meta"].get("bank_sha256") == bank_sha):
            return {**(data.get("noise") or {}), "file": path.name}
    return None


def outcomes_of(result: dict) -> dict:
    return {q["id"]: q.get("outcome") for q in result.get("questions") or []}


def compare_results(a: dict, b: dict, **verdict_kwargs) -> dict:
    """两次评测结果的配对比较（A 旧、B 新），三态裁决来自 eval_stats.verdict。"""
    pairs = stats.pair_outcomes(outcomes_of(a), outcomes_of(b))
    b_rows = {q["id"]: q for q in b.get("questions") or []}
    stable, unknown = 0, False
    for qid in pairs["broken"]:
        runs = b_rows[qid].get("runs") or []
        if len(runs) < 2:
            unknown = True
        elif not any(r.get("outcome") for r in runs):
            stable += 1
    v = stats.verdict(len(pairs["fixed"]), len(pairs["broken"]), stable_regressions=None if unknown else stable, **verdict_kwargs)
    groups = {}
    for qid in pairs["fixed"] + pairs["broken"]:
        g = b_rows[qid]["group"]
        groups.setdefault(g, {"fixed": 0, "broken": 0})["fixed" if qid in pairs["fixed"] else "broken"] += 1
    same_version = all(a["meta"].get(k) == b["meta"].get(k) for k in ("code_hash", "bank_sha256", "config_hash"))
    return {"a": {k: a.get(k) for k in ("at", "label")}, "b": {k: b.get(k) for k in ("at", "label")},
            "same_version": same_version, "paired": pairs["paired"], "fixed": pairs["fixed"], "broken": pairs["broken"],
            "by_group": groups, "anchors_failed_b": (b.get("summary") or {}).get("anchors_failed"),
            "decision": "fail" if (b.get("summary") or {}).get("anchors_failed") else v["decision"], "verdict": v}


# ---------------------------------------------------------------- 聚类与配对统计（WP-804）

CLUSTER_BY = ("session", "origin_ref", "none")


def cluster_keys(questions: list[dict], by: str = "session") -> dict:
    """{题号: 聚类键}。session：题目自带的来源会话标识（session_id 或 origin.session_id），没有的题不进表
    （统计时自成一类，即退回按题）；origin_ref：用 origin.ref 当会话的近似；none：空表（全部按题）。"""
    if by not in CLUSTER_BY:
        raise ValueError(f"cluster_by must be one of {CLUSTER_BY}")
    out = {}
    for q in questions:
        origin = q.get("origin") if isinstance(q.get("origin"), dict) else {}
        if by == "session":
            key = q.get("session_id") or origin.get("session_id")
        elif by == "origin_ref":
            key = origin.get("ref")
        else:
            key = None
        if key:
            out[q["id"]] = str(key)
    return out


def cluster_concentration(questions: list[dict], by: str = "session") -> dict:
    """题目是否扎堆：只出比例与计数，不出聚类键本身（它们可能指向真实会话）。"""
    keys = cluster_keys(questions, by)
    sizes: dict = {}
    for q in questions:
        slot = ("c", keys[q["id"]]) if keys.get(q["id"]) else ("q", q["id"])
        sizes[slot] = sizes.get(slot, 0) + 1
    n = len(questions)
    ordered = sorted(sizes.values(), reverse=True)
    return {"by": by, "questions": n, "clusters": len(sizes),
            "with_key": sum(1 for q in questions if keys.get(q["id"])),
            "largest_share": round(ordered[0] / n, 4) if n else None,
            "top5_share": round(sum(ordered[:5]) / n, 4) if n else None,
            "in_multi_question_clusters_share": round(sum(s for s in ordered if s > 1) / n, 4) if n else None,
            "effective_clusters": round(n * n / sum(s * s for s in ordered), 2) if n else None}


def paired_stats(a: dict, b: dict, clusters: dict | None = None, **kwargs) -> dict:
    """两次评测结果（A 旧、B 新）的统计报告：精确 McNemar、聚类修正 Wilson、二值与新口径分的配对差值区间。"""
    rows_a = {q["id"]: q for q in a.get("questions") or []}
    rows_b = {q["id"]: q for q in b.get("questions") or []}
    report = stats.paired_binary_report(outcomes_of(a), outcomes_of(b), clusters, **kwargs)
    common = sorted(set(rows_a) & set(rows_b))
    report["point_score"] = stats.paired_difference_ci({k: point_score(rows_a[k]) for k in common},
                                                       {k: point_score(rows_b[k]) for k in common}, clusters, **kwargs)
    report["cluster_keys"] = len(set((clusters or {}).values()))
    return report


# ---------------------------------------------------------------- 一次完整评测

def as_of_mode(env=None) -> str:
    """native：把题目的 as_of 直接传给读路径（API 按时点过滤所有检索臂）；post_filter：旧做法，取回后按时间过滤。
    native 调用出错时单题回退到 post_filter。"""
    value = str((os.environ if env is None else env).get("EP_EVAL_AS_OF") or "native").strip().casefold()
    return value if value in ("native", "post_filter") else "native"


def build_config(readers: dict, baseline, *, repeats: int, k: int) -> dict:
    name = lambda f: getattr(f, "reader_name", getattr(f, "__name__", type(f).__name__))  # noqa: E731
    config = {"eval_version": EVAL_VERSION, "repeats": repeats, "baseline_k": k,
              "readers": {t: name(f) for t, f in sorted(readers.items())},
              "baseline": name(baseline) if baseline else None,
              "stats": {"alpha": stats.DEFAULT_ALPHA, "pass_table": [list(x) for x in stats.DEFAULT_PASS_TABLE]}}
    if _inventory_switch():  # 只在开着时进配置，关着时与旧结果的 config_hash 保持一致
        config["inventory_reconcile"] = True
    return config


def _inventory_switch() -> bool:
    try:
        from . import inventory_reconcile
    except ImportError:
        import inventory_reconcile  # type: ignore
    return inventory_reconcile.enabled()


def evaluate(questions: list[dict], readers: dict, *, bank_path: Path, results_dir: Path, baseline=None,
             repeats: int = DEFAULT_REPEATS, k: int = DEFAULT_BASELINE_K, label: str | None = None,
             source_aliases=None, write: bool = True, progress=None, kind: str = "run",
             use_previous: bool = True, derived_aliases=None, equivalents: str | None = None,
             previous: dict | None = None) -> dict:
    """equivalents：等价出处旁挂文件（见 resolve_equivalents）；缺省 auto，文件不在时一切照旧。
    previous：调用方自带的上次结果 {题号: 对错}（封印组用自己的逐题文件）；给了就不去结果目录里找。"""
    eq_path = resolve_equivalents(equivalents, bank_path)
    eq_meta = None
    if eq_path:
        entries, eq_problems = load_equivalents(eq_path)
        questions, info = apply_equivalents(questions, entries)
        eq_meta = {"file": eq_path.name, "sha256": file_sha256(eq_path), "entries": len(entries),
                   "problems": len(eq_problems), **info}
    meta_config = build_config(readers, baseline, repeats=repeats, k=k)
    if eq_meta:  # 只在用到旁挂文件时进配置，没有时 config_hash 与旧结果一致
        meta_config["equivalents_sha256"] = eq_meta["sha256"]
    if previous is not None:
        prev_file = None
    else:
        previous, prev_file = latest_outcomes(results_dir, [q["id"] for q in questions]) if use_previous else ({}, None)
    started = time.time()
    rows = run_questions(questions, readers, baseline=baseline, previous=previous, repeats=repeats,
                         source_aliases=source_aliases, progress=progress, derived_aliases=derived_aliases)
    bank_sha = file_sha256(bank_path)
    result = {"schema": "ep.memory-eval.result.v1", "kind": kind, "at": _now_iso(), "label": label,
              "meta": {"commit": code_commit(), "code_hash": code_hash(), "bank_sha256": bank_sha, "bank_file": Path(bank_path).name,
                       "config_hash": config_hash(meta_config), "config": meta_config, "previous_file": prev_file,
                       "synthetic_type": os.environ.get("EP_SYNTHETIC_TYPE"), "seconds": round(time.time() - started, 1),
                       "delivery_mode": os.environ.get("EVOLVING_PROFILE_RECALL_DELIVERY_MODE") or "config",
                       "as_of_mode": as_of_mode(), "inventory_reconcile": _inventory_switch()},
              "questions": rows,
              "summary": summarize(rows, noise_floor=latest_noise(results_dir, bank_sha), previous_available=bool(previous))}
    if eq_meta:
        result["meta"]["equivalents"] = eq_meta
    if write:
        result["file"] = write_result(result, results_dir).name
    return result


def noise(questions: list[dict], readers: dict, *, bank_path: Path, results_dir: Path, write: bool = True,
          progress=None, label: str | None = None, equivalents: str | None = None) -> dict:
    """同一版本连跑两次（各 1 次、不补跑），翻转率即噪声底；两次的整体结论也应一致。"""
    first = evaluate(questions, readers, bank_path=bank_path, results_dir=results_dir, repeats=1, write=False,
                     progress=progress, use_previous=False, equivalents=equivalents)
    second = evaluate(questions, readers, bank_path=bank_path, results_dir=results_dir, repeats=1, write=False,
                      progress=progress, use_previous=False, equivalents=equivalents)
    fr = stats.flip_rate(outcomes_of(first), outcomes_of(second))
    result = {**second, "kind": "noise", "label": label,
              "noise": {**fr, "conclusions": [first["summary"]["conclusion"], second["summary"]["conclusion"]],
                        "conclusion_consistent": first["summary"]["conclusion"] == second["summary"]["conclusion"]},
              "first_run_outcomes": outcomes_of(first)}
    result["meta"]["seconds"] = round(first["meta"]["seconds"] + second["meta"]["seconds"], 1)
    if write:
        result["file"] = write_result(result, results_dir).name
    return result


# ---------------------------------------------------------------- 真实读路径（只读）

_CJK_STOP = re.compile(r"(?:什么|怎么|怎样|为什么|哪些|哪个|哪里|是不是|有没有|有哪些|之前|以前|上次|当时|我们|你们|他们|"
                       r"用户|这个|那个|一下|多少|吗|呢|吧|啊|的|了|是|在|和|与|跟|把|被|给|我|你|他|她|它|就|都|也|还|又|要|会|能|过)")


def naive_terms(question: str, max_terms: int = 12) -> list[str]:
    """朴素关键词：拉丁词原样；汉字串按虚词切开，≤6 字整段保留，更长的按 2 字不重叠切片。不做同义扩展。"""
    terms: list[str] = []
    for word in re.findall(r"[A-Za-z0-9][A-Za-z0-9_.\-]+", question):
        terms.append(word)
    for run in re.findall(r"[㐀-鿿]+", question):
        for seg in _CJK_STOP.split(run):
            if len(seg) < 2:
                continue
            if len(seg) <= 6:
                terms.append(seg)
            else:
                terms.extend(seg[i:i + 2] for i in range(0, len(seg) - 1, 2))
    out = list(dict.fromkeys(t for t in terms if len(t) >= 2))
    out.sort(key=len, reverse=True)
    return out[:max_terms]


class LiveEnvironment:
    """把 EP 的读取实现装进本进程：所有读路径的落盘工作区重定向到临时目录，进程标记为合成流量。"""

    def __init__(self, *, k: int = DEFAULT_BASELINE_K):
        os.environ["EP_SYNTHETIC_TYPE"] = "eval"
        self.k = k
        self.tmp = Path(tempfile.mkdtemp(prefix="ep-memory-eval-"))
        os.environ["EVOLVING_PROFILE_RESEARCH_ROOT"] = str(self.tmp / "research")
        os.environ["EVOLVING_PROFILE_PROCESS_WORKSPACE_ROOT"] = str(self.tmp / "process-workspaces")
        here = Path(__file__).resolve().parents[1]
        guidance = os.environ.get("EVOLVING_PROFILE_GUIDANCE_SRC") or str(here.parent / "guidance")
        for p in (str(here), guidance):
            if p not in sys.path:
                sys.path.insert(0, p)
        import evolving_profile_controller_mcp as mcp  # noqa: E402 — 读取实现本体
        mcp.PROCESS_MEMORY_WORKSPACE_ROOT = self.tmp / "process-workspaces"
        self.mcp = mcp
        self._alias_cache: dict = {}
        self._time_cache: dict = {}

    def close(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- 各入口
    @staticmethod
    def _payload(reply: dict, tool: str) -> tuple[dict, str, int]:
        """返回 (完整结果, 宿主实际收到的文本, 完整文本长度)。

        宿主收到的是 MCP 回复经 lib/host_projection.compact_result 投影后的文本（去掉只供审计的字段），
        返回体积按它算；判分用完整结果里的候选（id、时间、正文不受投影影响）。"""
        import copy
        from lib.host_projection import compact_result
        full = "".join(part.get("text", "") for part in reply.get("content") or [] if isinstance(part, dict))
        projected = copy.deepcopy(reply)
        compact_result(tool, projected, verbose=False)
        seen = "".join(part.get("text", "") for part in projected.get("content") or [] if isinstance(part, dict))
        try:
            return json.loads(full), seen, len(full)
        except ValueError:
            return {}, seen, len(full)

    def _with_as_of(self, call, q: dict, tool: str) -> dict:
        return self._mark_lifecycle(self._read_as_of(call, q, tool), q)

    def _mark_lifecycle(self, read: dict, q: dict) -> dict:
        """带 as_of 且有 must_not 的题：给含 must_not 字面值的候选补上库里的取代时刻（只读 GET）。"""
        must_not = (q.get("expected") or {}).get("must_not_include") or []
        if not q.get("as_of") or not must_not:
            return read
        for cand in read.get("candidates") or []:
            text = _norm(str(cand.get("text") or ""))
            if not any(needle_found(n, text) for n in must_not):
                continue
            row = self._memory_row(str(cand.get("id") or ""))
            if not row:
                continue
            metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
            superseded = bool(row.get("superseded_by_id") or row.get("superseded_by") or metadata.get("ep_superseded_by")
                              or row.get("state") == "invalidated")
            cand["lifecycle_checked"] = True
            cand["superseded"] = superseded
            cand["superseded_at"] = (row.get("invalidated_at") or metadata.get("ep_superseded_at")
                                     or metadata.get("ep_valid_until")) if superseded else None
        return read

    def _read_as_of(self, call, q: dict, tool: str) -> dict:
        """题目带 as_of 时优先原生时点读取；出错回退到旧的事后过滤。"""
        if q.get("as_of") and as_of_mode() == "native":
            try:
                read = self._memories(*self._payload(call({"query": q["question"], "as_of": q["as_of"]}), tool))
                read["as_of_native"] = True
                return read
            except Exception as error:  # noqa: BLE001
                read = self._memories(*self._payload(call({"query": q["question"]}), tool))
                read["as_of_fallback"] = f"{type(error).__name__}:{str(error)[:120]}"
                return read
        return self._memories(*self._payload(call({"query": q["question"]}), tool))

    def user_recall(self, q: dict) -> dict:
        return self._with_as_of(self.mcp.evidence_recall, q, "user_recall")

    def user_research(self, q: dict) -> dict:
        return self._with_as_of(self._research_call, q, "user_research")

    def _research_call(self, args: dict) -> dict:
        """盘点对账开着（EP_RESEARCH_INVENTORY_RECONCILE）时，盘点题走 inventory_reconcile 的包装，其余原样。"""
        from lib import inventory_reconcile
        return inventory_reconcile.research_with_inventory(args, self.mcp.research, bank_id=self.mcp.BANK)

    @staticmethod
    def _memories(value: dict, text: str, full_chars: int) -> dict:
        cands = [{"id": m.get("id"), "document_id": m.get("document_id"), "chunk_id": m.get("chunk_id"),
                  "refs": [*(m.get("source_memory_ids") or [])], "text": m.get("text"),
                  "mentioned_at": m.get("mentioned_at"), "superseded_by": m.get("superseded_by"),
                  "confidence": m.get("confidence"), "relevance_level": m.get("relevance_level")}
                 for m in value.get("memories") or []]
        error = None
        if value.get("disabled_module") or value.get("status") == "disabled":
            error = "module_disabled"
        return {"candidates": cands, "payload_text": text, "full_chars": full_chars, "error": error,
                "low_confidence_header": bool((value.get("confidence_summary") or {}).get("all_low_confidence")),
                "discovered_count": value.get("raw_discovered_reference_count"),
                "navigation_count": value.get("source_navigation_returned_count"),
                "coverage": value.get("coverage") if isinstance(value.get("coverage"), dict) else None,
                "rewrite_status": _rewrite_status(value)}

    def user_preference(self, q: dict) -> dict:
        reply = self.mcp.preference({"task": {"objective": q["question"], "current_user_message": q["question"]},
                                     "entry_adapter": True})
        value, text, full_chars = self._payload(reply, "user_preference")
        cands = []
        for key in ("included", "preference_candidates", "stable_profile"):
            for item in value.get(key) or []:
                if not isinstance(item, dict):
                    continue
                cid = item.get("id") or item.get("unit_id") or item.get("guidance_id")
                refs = []
                for src in item.get("sources") or item.get("evidence") or []:
                    if isinstance(src, dict):
                        refs += [str(src[k]) for k in ("memory_id", "document_id", "id") if src.get(k)]
                    elif isinstance(src, str):
                        refs.append(src)
                cands.append({"id": cid, "refs": refs + [str(x) for x in item.get("source_ids") or []],
                              "text": item.get("text") or item.get("statement") or item.get("guidance") or json.dumps(item, ensure_ascii=False),
                              **{k: item.get(k) for k in TIME_KEYS if item.get(k)}})
        return {"candidates": cands, "payload_text": text, "full_chars": full_chars,
                "error": "isError" if reply.get("isError") else None, "discovered_count": None}

    def agent_recall(self, q: dict) -> dict:
        value, text, full_chars = self._payload(self.mcp.search_agent_process_memory({"query": q["question"]}), "agent_recall")
        cands = [{"id": r.get("process_memory_id"), "refs": [str(x) for x in r.get("source_ids") or []],
                  "text": r.get("text") or r.get("summary") or json.dumps(r, ensure_ascii=False)[:2000],
                  **{k: r.get(k) for k in TIME_KEYS if r.get(k)}} for r in value.get("records") or []]
        return {"candidates": cands, "payload_text": text, "full_chars": full_chars, "discovered_count": value.get("total_count"),
                "error": "module_disabled" if value.get("status") == "disabled" else None}

    def kb_search(self, q: dict) -> dict:
        from lib import knowledge_plane as kp
        value = kp.search(q["question"], limit=8, host="eval", record=False)
        cands = [{"id": f"{i.get('mount')}:{i.get('path')}", "refs": [str(i.get("kb_id"))] if i.get("kb_id") else [],
                  "text": "\n".join(str(i.get(k) or "") for k in ("title", "snippet", "text"))} for i in value.get("items") or []]
        reply = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False, default=str)}]}
        _, text, full_chars = self._payload(reply, "kb_search")
        return {"candidates": cands, "payload_text": text, "full_chars": full_chars, "discovered_count": None}

    def readers(self) -> dict:
        out = {}
        for tool in TOOLS:
            fn = getattr(self, tool)
            out[tool] = fn
        return out

    # -- 朴素基线：直接在原文块里做字面检索，不经召回、改写、重排、相关性闸门
    def naive_baseline(self, q: dict) -> dict:
        terms = naive_terms(q["question"])
        if not terms:
            return {"candidates": [], "payload_text": "", "error": None}
        bank = self.mcp.BANK
        import urllib.parse
        value = self.mcp.official_json("/v1/default/banks/" + urllib.parse.quote(bank, safe="") + "/sources/search",
                                       {"terms": terms, "match": "any", "limit": 20}, timeout=15)
        items = value.get("items") or []
        scored = sorted(enumerate(items), key=lambda p: (-sum(1 for t in terms if t.casefold() in str(p[1].get("text") or "").casefold()), p[0]))
        top = [it for _, it in scored[: self.k]]
        cands = [{"id": it.get("chunk_id"), "document_id": it.get("document_id"), "chunk_id": it.get("chunk_id"),
                  "text": it.get("text")} for it in top]
        if q.get("as_of"):
            for cand in cands:
                cand["created_at"] = self._chunk_time(cand["chunk_id"])
        payload = "\n".join(str(c["text"] or "") for c in cands)
        return {"candidates": cands, "payload_text": payload, "discovered_count": len(items), "terms": terms}

    naive_baseline.reader_name = "literal_chunk_search_term_overlap"  # type: ignore[attr-defined]

    def _chunk_time(self, chunk_id):
        if not chunk_id:
            return None
        if chunk_id not in self._time_cache:
            import urllib.parse
            try:
                row = self.mcp.official_json("/v1/default/chunks/" + urllib.parse.quote(str(chunk_id), safe=""), timeout=8)
                self._time_cache[chunk_id] = row.get("created_at")
            except Exception:  # noqa: BLE001
                self._time_cache[chunk_id] = None
        return self._time_cache[chunk_id]

    def derived_aliases(self, source_ids: list[str]) -> dict:
        """期望出处是 observation 时：它所依据的原始事实 id（返回其中之一算"经衍生命中"）。"""
        out = {}
        for sid in source_ids:
            row = self._memory_row(sid)
            if (row.get("type") or row.get("fact_type")) == "observation":
                out[sid] = {str(x) for x in row.get("source_memory_ids") or [] if x}
        return out

    def _memory_row(self, sid: str) -> dict:
        import urllib.parse
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", sid):
            return {}
        cache = self.__dict__.setdefault("_row_cache", {})
        if sid not in cache:
            try:
                cache[sid] = self.mcp.official_json("/v1/default/banks/" + urllib.parse.quote(self.mcp.BANK, safe="") + "/memories/" + sid, timeout=8)
            except Exception:  # noqa: BLE001
                cache[sid] = {}
        return cache[sid]

    def source_aliases(self, source_ids: list[str]) -> dict:
        """记忆 id → 它所在的原文块 id，让只返回原文块的基线也能按同一出处判分。"""
        import urllib.parse
        out = {}
        for sid in source_ids:
            if not re.fullmatch(r"[0-9a-fA-F-]{36}", sid):
                continue
            if sid not in self._alias_cache:
                try:
                    row = self.mcp.official_json("/v1/default/banks/" + urllib.parse.quote(self.mcp.BANK, safe="") + "/memories/" + sid, timeout=8)
                    self._alias_cache[sid] = {row["chunk_id"]} if row.get("chunk_id") else set()
                except Exception:  # noqa: BLE001
                    self._alias_cache[sid] = set()
            out[sid] = self._alias_cache[sid]
        return out
