"""发布前最后一道守门：引文是不是本人说的、引文撑不撑得住条文、是不是已撤下或已有的条目。

三步，前两步是规则，不调模型：

1. ``own_words``：引文所在的整条消息若是宿主或智能体写的（skill 说明、定时任务提示、压缩摘要、钩子标签、
   别的智能体转来的话），引文就不是本人原话。拿不准的（整段粘贴的文档、用第三人称说“用户……”）标 ``unsure`` 交给模型。
2. ``matching_withdrawn``：和已撤下的条目是同一主张、又没有新的本人原话时，不得重新发布。
3. ``judge``：模型只看条文和引文本身（不给上下文，免得替条文找补），判断支持程度；写过头的给出收窄后的条文并复核一次；
   同时认出与现有条目重复的，改为给现有条目补证据。

模型不可用（预算触线、网关失败、输出不合格式）时返回 ``PENDING``：不放行也不丢弃，记进待定文件，由
``guidance_worker`` 按递增间隔自动重试，不需要人工。

开关 ``evidence_gate``（``preference_governance.json`` 的 switches，或环境变量 ``EP_PREF_EVIDENCE_GATE``）；键缺失时为开。
"""
from __future__ import annotations

from collections import Counter
import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import sys

from preference_backfill import run_model, similarity
from preference_governance import load_config, switch

SWITCH = "evidence_gate"
OWN, NOT_OWN, UNSURE = "own", "not_own", "unsure"
PASS, HELD, PENDING, DUPLICATE = "pass", "held", "pending", "duplicate"
PENDING_SCHEMA = "ep.preference-evidence-pending.v1"
CALLER = "preference_evidence_gate"
# 同一主张在不同轮次的提炼里措辞会变；撤下的条目按这个相似度认“同一内容”，更远的改写交给模型认。
SAME_CLAIM_SIMILARITY = 0.5
# 本库 55 组已核对的重复里，前 12 条能覆盖 47 组，前 20 条 51 组，前 30 条 53 组。
NEAREST_EXISTING = 20
RETRY_BASE_SECONDS, RETRY_CAP_SECONDS = 900, 86400


def enabled(config: dict | None = None) -> bool:
    config = config or load_config()
    if SWITCH not in config.get("switches", {}) and not str(os.environ.get("EP_PREF_" + SWITCH.upper()) or "").strip():
        return True  # 线上配置文件由部署保留，新开关可能还没写进去；缺键不能等于关掉守门
    return switch(SWITCH, config)


# ---- 1. 是不是本人说的 ------------------------------------------------------------------------------

_HOST_TAG = re.compile(r"\s*<(?!pasted_content\b)[a-z][\w-]*(?:\s[^>]*)?>")
_HOST_MESSAGE = re.compile(
    r"\s*(?:Base directory for this skill:|\[SCHEDULED TASK|This session is being continued from a previous conversation"
    r"|\[(?:assistant|tool|system|developer)\]|\[SYSTEM NOTIFICATION|Stop hook feedback|# AGENTS\.md instructions"
    r"|Another Claude session sent a message)", re.I)
_ABOUT_USER = re.compile(r"(?:用户|\bthe user\b)(?:的)?(?:偏好|明确|没有明说|要求|不在意|希望|倾向|指令|prefers|wants|asked)", re.I)
_FIRST_PERSON = re.compile(r"我|咱|\b(?:I|my|me)\b")
_DOC_LINE = re.compile(r"^\s*(?:#{1,6}\s|[-*]\s+\*\*|\d+\.\s+\*\*|```)", re.M)


def _authored_part(message: str) -> str | None:
    """整条消息里本人写的部分（复用宿主信封的统一解析）；解析器不可用时返回 None。"""
    host = str(Path(__file__).resolve().parents[1] / "host-adapter")
    if host not in sys.path:
        sys.path.append(host)
    try:
        from lib.content import extract_user_request, is_relayed_agent_message, is_synthetic_codex_user_message
    except ImportError:
        return None
    if is_relayed_agent_message(message) or is_synthetic_codex_user_message(message):
        return ""
    return extract_user_request(message)


def _flat(text: str) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def own_words(quote: str, message: str | None = None) -> tuple[str, str]:
    """(own / not_own / unsure, 原因)。``message`` 是引文所在的整条用户消息，没有时只看引文本身。"""
    quote = str(quote or "")
    if not quote.strip():
        return NOT_OWN, "empty_quote"
    if _HOST_TAG.match(quote) or _HOST_MESSAGE.match(quote):
        return NOT_OWN, "quote_is_host_text"
    if message:
        if _HOST_MESSAGE.match(message):
            return NOT_OWN, "message_is_host_text"
        authored = _authored_part(message)
        if authored is not None and _flat(quote) not in _flat(authored):
            return NOT_OWN, "quote_outside_authored_text"
    if _ABOUT_USER.search(quote) and not _FIRST_PERSON.search(quote):
        return UNSURE, "speaks_about_the_user"
    if len(_DOC_LINE.findall(quote)) >= 1 or (message and len(_DOC_LINE.findall(message)) >= 3):
        return UNSURE, "looks_like_a_document"
    return OWN, "user_message"


def user_demanded(unit: dict) -> bool:
    """能不能当硬约束：必须是本人明说的要求，且至少有一条引文不是程序或智能体写的。推断出来的规律再像禁令也只是参考。"""
    if unit.get("nature") not in {"explicit_requirement", "declared_preference"}:
        return False
    quotes = [ref.get("quote") for ref in unit.get("evidence_refs") or [] if isinstance(ref, dict) and ref.get("quote")]
    return not quotes or any(own_words(quote)[0] == OWN for quote in quotes)


# ---- 2. 已撤下的条目 --------------------------------------------------------------------------------

def _quote_key(text: str) -> str:
    return re.sub(r"[^0-9a-z一-鿿]+", "", str(text or "").casefold())


def has_new_quote(quotes: list[str], unit: dict) -> bool:
    """有没有撤下时还没用过的原话（互相包含的算同一段）。"""
    old = [_quote_key(ref.get("quote")) for ref in unit.get("evidence_refs") or [] if isinstance(ref, dict)]
    return any(key and not any(key in o or (o and o in key) for o in old) for key in map(_quote_key, quotes))


def matching_withdrawn(text: str, quotes: list[str], withdrawn: list[dict], unit_id: str | None = None) -> dict | None:
    """挡住重新发布的那条撤下记录；没有则 None。有新的本人原话就不挡——那是新的支持，照常走评审。"""
    for unit in withdrawn:
        same = similarity(text, unit.get("text")) >= SAME_CLAIM_SIMILARITY or (
            unit_id is not None and unit.get("id") == unit_id)
        if same and not has_new_quote(quotes, unit):
            return unit
    return None


def nearest(text: str, units: list[dict], limit: int) -> list[dict]:
    """按词面（按稀有度加权的二、三字词）取最像的几条给模型比对。只用来缩小范围，不拿分数下结论：
    实测同义条目之间的词面和向量相似度都不高，单靠分数认不出来。"""
    from recall_first import corpus, terms
    docs = [terms(corpus(unit)) for unit in units]
    df = Counter(term for doc in docs for term in doc)
    query = terms(text)

    def score(doc: set[str]) -> float:
        return sum(math.log(1 + len(docs) / df[term]) for term in doc & query) / math.sqrt(1 + len(doc))
    ranked = sorted(zip(units, docs), key=lambda pair: -score(pair[1]))
    return [unit for unit, doc in ranked[:limit] if doc & query]


# ---- 3. 引文撑不撑得住条文 ----------------------------------------------------------------------------

def gate_prompt(items: list[dict]) -> str:
    return (
        "你核对“用户偏好”条文是否站得住。每项有 claim（条文、适用条件、例外）、quotes（支持它的原话，author_flag 是程序的初判）、"
        "withdrawn（以前撤下的条目）、existing（现有条目）。只根据 quotes 里的字面意思判断，不要替条文找理由。\n"
        "1. own_words：quotes 是不是用户本人对助手说的话。引用的说明文档、skill 或程序配置、别的智能体写的总结或交接、"
        "第三人称转述“用户偏好……”，都不是。author_flag 为 unsure 的，只有看得出是本人口气（口语、第一人称、情绪）才算 true。\n"
        "2. standing：quotes 是否表达了以后还成立的要求、习惯或不满。考题式提问（“请说明……应如何”“我现在要验收……”）、"
        "只是请教或讨论、只对这一次有效的操作指令，都算 false。对做法的抱怨和纠正算 true。\n"
        "3. support：full＝条文每个实质主张都有原话支持；partial＝主体成立，但有原话没说的内容、范围或语气写过头；none＝不支持。"
        "意思相同、用词不同算支持；适用条件的合理概括、与原话不矛盾的例外，都不算写过头。\n"
        "4. narrowed：support 为 partial 时，给出只保留有原话支持内容的 {text, applies_when, exceptions}，用平实的中文；否则为 null。\n"
        "5. same_as_withdrawn / same_as_existing：与哪一条说的是同一个要求（填 id），没有填 null。只是话题相近不算。\n"
        "只返回 JSON：{\"results\":[{\"id\":\"...\",\"own_words\":true,\"standing\":true,\"support\":\"full\",\"narrowed\":null,"
        "\"same_as_withdrawn\":null,\"same_as_existing\":null,\"reason\":\"一句中文\"}]}。每个输入恰好一项。\n输入：\n"
        + json.dumps(items, ensure_ascii=False))


def _claim(candidate: dict) -> dict:
    return {key: candidate.get(key) for key in ("text", "applies_when", "exceptions")}


def _brief(units: list[dict]) -> list[dict]:
    return [{"id": unit.get("id"), "text": str(unit.get("text") or "")[:220]} for unit in units]


def _valid(row: dict) -> bool:
    return (isinstance(row.get("own_words"), bool) and isinstance(row.get("standing"), bool)
            and row.get("support") in {"full", "partial", "none"})


def _pending(reason: str) -> dict:
    return {"status": PENDING, "reason": reason}


def judge(candidate: dict, quotes: list[dict], cfg: dict, *, withdrawn: list[dict] = (), existing: list[dict] = (),
          call=None) -> dict:
    """``quotes``：[{quote, author_flag}]。返回 {status, reason, candidate?, duplicate_of?, review}。不抛模型类异常。"""
    text = str(candidate.get("text") or "")
    item = {"id": str(candidate.get("id")), "claim": _claim(candidate), "quotes": quotes,
            "withdrawn": _brief(nearest(text, list(withdrawn), 5)), "existing": _brief(nearest(text, list(existing), NEAREST_EXISTING))}
    try:
        row = run_model(gate_prompt([item]), {item["id"]}, cfg, caller=CALLER, call=call)[0]
        if not _valid(row):
            return _pending("model_output_incomplete")
        if not row["own_words"]:
            return {"status": HELD, "reason": "quote_not_user_words", "review": row}
        if not row["standing"]:
            return {"status": HELD, "reason": "quote_is_not_a_standing_request", "review": row}
        if row["support"] == "none":
            return {"status": HELD, "reason": "quote_does_not_support_text", "review": row}
        blocked = next((unit for unit in withdrawn if unit.get("id") == row.get("same_as_withdrawn")), None)
        if blocked and not has_new_quote([q["quote"] for q in quotes], blocked):
            return {"status": HELD, "reason": "withdrawn_without_new_evidence:" + str(blocked["id"]), "review": row}
        twin = next((unit for unit in existing if unit.get("id") == row.get("same_as_existing")), None)
        if twin:
            return {"status": DUPLICATE, "reason": "same_requirement_already_active", "duplicate_of": twin["id"], "review": row}
        if row["support"] == "full":
            return {"status": PASS, "reason": "supported", "candidate": candidate, "review": row}
        narrowed = row.get("narrowed")
        if not isinstance(narrowed, dict) or not str(narrowed.get("text") or "").strip():
            return _pending("narrowed_text_missing")
        reworded = {**candidate, "text": str(narrowed["text"]).strip(),
                    **{key: [str(v) for v in narrowed[key]] for key in ("applies_when", "exceptions")
                       if isinstance(narrowed.get(key), list)}}
        again = run_model(gate_prompt([{**item, "claim": _claim(reworded), "withdrawn": [], "existing": []}]), {item["id"]}, cfg,
                          caller=CALLER, call=call)[0]
        if not _valid(again):
            return _pending("model_output_incomplete")
        # 引文没变，“是不是本人说的、是不是长期要求”第一次已经判过；这里只复核收窄后的条文。
        if again["support"] == "full":
            return {"status": PASS, "reason": "narrowed_to_quotes", "candidate": reworded, "review": row}
        return {"status": HELD, "reason": "narrowed_text_still_unsupported", "review": again}
    except Exception as error:  # 预算触线、网关、解析失败都一样：没判断过，不是不通过
        return _pending("model_unavailable:" + type(error).__name__)


# ---- 待定与自动重试 ------------------------------------------------------------------------------------

def load_pending(path: str | Path) -> dict[str, dict]:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if value.get("schema") != PENDING_SCHEMA or not isinstance(value.get("items"), dict):
        raise ValueError("preference_evidence_pending_schema")
    return value["items"]


def save_pending(path: str | Path, waiting: dict[str, str], settled: set[str], *, now: float) -> dict[str, dict]:
    """记下仍待定的候选（id → 原因），移出已有结论的。重试间隔 15 分钟起翻倍，最长一天；没有次数上限，不丢弃。"""
    from observation_rebuild import atomic
    items = {key: value for key, value in load_pending(path).items() if key not in settled}
    for identifier, reason in waiting.items():
        attempts = int((items.get(identifier) or {}).get("attempts") or 0) + 1
        items[identifier] = {"reason": reason, "attempts": attempts,
                             "first_at": (items.get(identifier) or {}).get("first_at") or dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat(),
                             "next_at": now + min(RETRY_CAP_SECONDS, RETRY_BASE_SECONDS * 2 ** min(attempts - 1, 10))}
    if items or Path(path).exists():
        atomic(Path(path), {"schema": PENDING_SCHEMA, "items": items}, compact=True)
    return items


def due(path: str | Path, now: float) -> list[str]:
    return sorted(key for key, value in load_pending(path).items() if float(value.get("next_at") or 0) <= now)


def add_evidence(repo, unit_id: str, refs: list[dict]) -> dict:
    """重复的候选不新建条目，只把新的原话补到现有条目上（派生修订，可回退）。"""
    from preference_governance import evidence_strength, evidence_times
    unit = next(row for row in repo.active_units() if row["id"] == unit_id)
    known = {(ref.get("memory_id"), _quote_key(ref.get("quote"))) for ref in unit.get("evidence_refs") or []}
    fresh = [ref for ref in refs if (ref.get("memory_id"), _quote_key(ref.get("quote"))) not in known]
    if not fresh:
        return {"unit_id": unit_id, "added": 0}
    payload = {**unit, "evidence_refs": [*(unit.get("evidence_refs") or []), *fresh]}
    payload["source_family_ids"] = sorted({*(unit.get("source_family_ids") or []),
                                           *(str(ref["evidence_group_id"]) for ref in fresh if ref.get("evidence_group_id"))})
    if isinstance(unit.get("governance"), dict):
        first, last = evidence_times(payload)
        payload["governance"] = {**unit["governance"], "first_seen_at": first, "last_confirmed_at": last,
                                 "evidence_strength": evidence_strength(payload)}
    receipt = repo.write_derived_revision(unit_id, unit["revision"], payload, reason="repeated_evidence")
    return {**receipt, "added": len(fresh)}
