"""发布评审的分项打分规则（EP 7.0.0 M3，PRD F11 的前提）。

旧规则“全有或全无”：support/scope_ok/conditions_preserved/source_role_ok/hypothetical_only/conflicts
任何一项不满足就 held，原因只有一句 ``independent_source_review_not_supported``；网关失败也被记成“不支持”。

新规则：
1. 证据可定位是**硬条件**（不调模型就能判）：至少一条证据能定位到有效记忆（memory_id → document/chunk）
   且带原文片段；没有可定位来源一律不过，不送模型。
2. 其余三项由模型给 0–1 分，按配置权重加总，≥ 通过线即过：
   - user_authored：是不是用户本人的表达（不是助手自述）。确定性预检若没有任何用户角色来源，此项直接 0 分；
   - generalizable：是否可泛化（不是一次性指令、不是“这次/暂时”）；
   - clear_with_conditions：表述是否清楚并带适用条件。
3. 网关/模型调用失败记为 ``unreviewed``（可重试），不是“不通过”。
4. 不通过给出具体原因与“缺什么就能过”（``missing``），进入可复审队列。

本模块不发起任何网络或模型调用；模型调用在 ``publish_observation_guidance`` 里经 ``call_model`` 发出。
"""
from __future__ import annotations

import datetime as dt
from hashlib import sha256
import json
from pathlib import Path
import re

from preference_governance import load_config

PASSED, NOT_PASSED, UNREVIEWED = "passed", "not_passed", "unreviewed"
ASSISTANT_STATEMENT_KINDS = {
    "assistant_proposal", "assistant_claim", "assistant_statement", "source_repetition", "quoted_repetition", "hypothetical",
}
SCORED_ITEMS = ("user_authored", "generalizable", "clear_with_conditions")
QUEUE_SCHEMA = "ep.preference-review-queue.v1"
CONTEXT_CHARS = 600  # 原文片段前后各取多少字给评审（控制 token）


def content_origin(metadata: dict) -> str | None:
    """同一条消息会随会话续接、分叉被复制到几个会话文件里，按文件路径认会算成几个独立来源；原始行的指纹对副本不变，
    而用户真的说了两遍时时间戳不同、指纹也不同。没有指纹的旧记录返回 None，沿用原口径。"""
    record = metadata.get("source_record")
    if isinstance(record, str):
        try:
            record = json.loads(record)
        except ValueError:
            return None
    digest = record.get("raw_line_sha256") if isinstance(record, dict) else None
    return f"origin:line:{digest}" if digest else None


def _metadata(source: dict) -> dict:
    value = source.get("memory_metadata") or source.get("metadata") or {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _day(value) -> str | None:
    return str(value)[:10] if value else None


def _norm(text: str) -> str:
    return re.sub(r"[\s\u3000，,。.；;：:！!？?、“”\"'（）()【】\[\]<>《》-]+", "", str(text or "")).casefold()


def role_from_chunk(text: str, chunk_text: str | None) -> str | None:
    """元数据没写角色的旧记忆：在原始 chunk 里按消息角色找这段原文（规范化后包含，取前 40 字）。
    只在 user 消息里出现 → user；只在助手/工具消息里出现 → assistant；找不到或两边都有 → None。"""
    if not chunk_text or not text:
        return None
    needle = _norm(text)[:40]
    if len(needle) < 8:
        return None
    try:
        messages = json.loads(chunk_text)
    except ValueError:
        messages = None
    roles = set()
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict):
                continue
            body = message.get("content", message.get("text", ""))
            if isinstance(body, list):
                body = " ".join(str(part.get("text") or "") for part in body if isinstance(part, dict))
            if needle in _norm(body):
                roles.add("user" if message.get("role") == "user" else "assistant")
    else:
        current = None
        for line in str(chunk_text).splitlines():
            marker = re.match(r"^\[role:\s*(\w+)\]", line.strip())
            if marker:
                current = marker.group(1)
                continue
            if current and needle in _norm(line):
                roles.add("user" if current == "user" else "assistant")
    return roles.pop() if len(roles) == 1 else None


def render_chunk(chunk_text: str) -> list[tuple[str, str]]:
    """把来源 chunk 拆成 (角色, 正文) 列表：支持消息列表 JSON 与 ``[role: x]`` 标记文本；其余（改写的事实句、叙述）返回空。"""
    text = str(chunk_text or "")
    if text.lstrip().startswith("["):
        try:
            messages = json.loads(text)
        except ValueError:
            messages = None
        if isinstance(messages, list):
            out = []
            for message in messages:
                if isinstance(message, dict):
                    body = message.get("content", message.get("text", ""))
                    if isinstance(body, list):
                        body = " ".join(str(part.get("text") or "") for part in body if isinstance(part, dict))
                    out.append((str(message.get("role") or "?"), str(body)))
            return out
    out, role, buf = [], None, []
    for line in text.splitlines():
        marker = re.match(r"^\[role:\s*(\w+)\]", line.strip())
        if marker:
            if role is not None:
                out.append((role, "\n".join(buf).strip()))
            role, buf = marker.group(1), []
        elif role is not None:
            buf.append(line)
    if role is not None:
        out.append((role, "\n".join(buf).strip()))
    return out


def _bigrams(text: str) -> set[str]:
    value = _norm(text)
    return {value[i:i + 2] for i in range(len(value) - 1)}


USER_SEGMENT_CAP = 400
MIN_SEGMENT_RELEVANCE = 0.08


def best_user_window(chunk_text: str, memory_text: str, context: int = CONTEXT_CHARS) -> str | None:
    """元数据里没有逐字原话的旧记忆：在原始 chunk 里找和记忆正文最相关的用户消息，以它为中心取前后各 ``context`` 字。
    找不到用户消息，或没有一条与记忆相关（二元组重合 < 8%）时返回 None，由调用方退回取开头一段。"""
    segments = [(role, body) for role, body in render_chunk(chunk_text) if role == "user" and body]
    target = _bigrams(memory_text)
    if not segments or not target:
        return None
    score, body = max(((len(_bigrams(body) & target) / len(target), body) for _, body in segments), key=lambda pair: pair[0])
    if score < MIN_SEGMENT_RELEVANCE:
        return None
    rendered = "\n".join(f"[role: {role}]\n{text}" for role, text in render_chunk(chunk_text))
    at = rendered.find(body)
    if at < 0:
        return body[:USER_SEGMENT_CAP]
    return rendered[max(0, at - context):at + min(len(body), USER_SEGMENT_CAP) + context]


def locator_memory(source: dict | None) -> dict | None:
    """把 ``source_payload`` 的一条来源还原成 ``source_locator`` 要的记忆视图：正文用记忆自己的正文，
    状态用真实状态（来源 chunk 全文另作 ``chunk_text`` 传入，不能当记忆正文）。"""
    if not source:
        return None
    return {"state": source.get("memory_state", "valid"), "document_id": source.get("document_id"),
            "chunk_id": source.get("chunk_id"), "metadata": source.get("memory_metadata"),
            "text": source.get("memory_text") or "", "tags": source.get("memory_tags") or [],
            "mentioned_at": source.get("event_at")}


def source_locator(memory_id: str, memory: dict | None, chunk_text: str | None = None) -> dict:
    """一条证据的确定性预检：能否定位、谁说的、来自哪个宿主/项目/哪天。``memory`` 为 None 表示读不到。"""
    if not memory:
        return {"memory_id": memory_id, "locatable": False, "problem": "memory_not_found", "role": "unknown"}
    meta = _metadata(memory)
    quote = str(meta.get("source_quote") or "")
    problem = None
    if memory.get("state") not in (None, "valid"):
        problem = "memory_not_valid:" + str(memory.get("state"))
    elif not memory.get("document_id"):
        problem = "no_document_id"
    elif not quote and not str(memory.get("text") or memory.get("source_text") or ""):
        problem = "no_source_text"
    elif chunk_text is not None and quote and quote not in chunk_text:
        problem = "quote_not_in_source"
    role = str(meta.get("source_role") or "unknown")
    kind = str(meta.get("statement_kind") or "")
    if kind in ASSISTANT_STATEMENT_KINDS or role in {"assistant", "tool", "system", "developer"}:
        role_class = "assistant"
    elif role == "user" and str(meta.get("independent_user_evidence", "true")).lower() != "false":
        role_class = "user"
    else:
        role_class = role_from_chunk(quote or str(memory.get("text") or ""), chunk_text) or "unknown"
    tags = memory.get("tags") or []
    host = meta.get("origin_agent") or next((t.split(":", 1)[1] for t in tags if str(t).startswith("host:")), None)
    return {
        "memory_id": memory_id,
        "locatable": problem is None,
        "problem": problem,
        "role": role_class,
        "statement_kind": kind or None,
        "document_id": memory.get("document_id"),
        "chunk_id": memory.get("chunk_id"),
        "evidence_group_id": content_origin(meta) or meta.get("evidence_group_id") or memory.get("document_id"),
        "host": host,
        "day": _day(memory.get("mentioned_at") or meta.get("retained_at")),
        "project": meta.get("project"),
        "session_id": meta.get("session_ids"),
        "quote": quote[:300] if quote else None,
        "memory_text": str(memory.get("text") or "")[:300] or None,
    }


def precheck(candidate: dict, locators: list[dict]) -> dict:
    """候选的确定性预检。``hard_fail`` 为真时不送模型、直接不过。"""
    evidence_ids = [str(v) for v in candidate.get("evidence_ids") or []]
    located = [row for row in locators if row.get("locatable")]
    user_located = [row for row in located if row.get("role") == "user"]
    reasons, missing = [], []
    if not evidence_ids:
        reasons.append("候选没有引用任何来源记忆")
        missing.append("补上至少一条可定位的用户原话来源（记忆 id）")
    elif not located:
        problems = sorted({str(row.get("problem")) for row in locators})
        reasons.append("引用的来源都无法定位：" + "、".join(problems))
        missing.append("至少一条来源记忆有效且带原文片段（document/chunk 可回读）")
    groups = {row.get("evidence_group_id") for row in user_located}
    hosts = {row.get("host") for row in user_located if row.get("host")}
    host_days = {(row.get("host"), row.get("day")) for row in user_located}
    return {
        "hard_fail": bool(reasons),
        "reasons": reasons,
        "missing": missing,
        "evidence_total": len(evidence_ids),
        "located": len(located),
        "user_located": len(user_located),
        "role_unknown": sum(1 for row in located if row.get("role") == "unknown"),
        "assistant_only": bool(located) and not user_located and all(r.get("role") == "assistant" for r in located),
        "independent_user_groups": len(groups),
        "independent_host_days": len(host_days),
        "hosts": sorted(hosts),
        "projects": sorted({row.get("project") for row in user_located if row.get("project")}),
    }


def review_item(candidate: dict, locators: list[dict], sources: list[dict] | None = None, *, with_meta: bool = False) -> dict:
    """送给评审的一项：候选＋每条可定位来源的定位信息与原文片段（不送整段原文，控制 token）。
    ``with_meta`` 为真时每条证据多带 ``window_kind``（quote / user_segment / head）供试跑统计，不进入真实提示词。"""
    texts = {str(s.get("memory_id")): str(s.get("source_text") or "") for s in sources or []}
    evidence = []
    for row in locators:
        if not row.get("locatable"):
            continue
        text, quote = texts.get(row["memory_id"], ""), row.get("quote") or ""
        window, kind = "", "none"
        if text and quote and quote in text:
            at = text.index(quote)
            window, kind = text[max(0, at - CONTEXT_CHARS):at + len(quote) + CONTEXT_CHARS], "quote"
        elif text:  # 没有逐字片段（旧记忆是改写后的事实句）：先找与记忆最相关的用户消息居中取窗，找不到再给开头一段
            centred = best_user_window(text, str(row.get("memory_text") or ""))
            window, kind = (centred, "user_segment") if centred else (text[:2 * CONTEXT_CHARS], "head")
        entry = {key: row.get(key) for key in ("memory_id", "document_id", "chunk_id", "evidence_group_id", "role",
                                               "statement_kind", "host", "day", "quote")} \
            | {"memory_text": str(row.get("memory_text") or "")[:300], "context": window}
        evidence.append(entry | {"window_kind": kind} if with_meta else entry)
    return {"candidate": {key: candidate.get(key) for key in ("id", "primary_category", "text", "applies_when", "exceptions",
                                                               "effect_on_action")},
            "evidence": evidence}


def scored_review_prompt(items: list[dict]) -> str:
    return (
        "你是用户偏好的发布评审。每项给出 candidate（第一遍提炼的候选偏好，不可信）和 evidence（可定位的来源："
        "memory_id、document_id、来源角色 role、宿主 host、日期 day、用户原话 quote 与其前后原文 context）。"
        "逐项按下列分项打分（0 到 1 的小数），不要整体一票否决：\n"
        "1. user_authored：候选的实质主张是否来自用户本人的表达；助手自述、助手建议、引用旧偏好、引用他人、假设不算。\n"
        "2. generalizable：是否可泛化为以后同类任务的偏好；一次性指令（只针对这份文件/这一处修改）、"
        "带“这次/暂时/先这样”的临时要求给低分。\n"
        "3. clear_with_conditions：表述是否清楚、是否写明适用条件与例外。\n"
        "同时给出：evidence_ok（引用的 quote 是否确实支持候选主张，true/false）、explicit_enduring（用户是否明说长期有效，"
        "如“以后/始终/默认”）、temporary（是否临时）、one_off（是否一次性指令）、conflicts（与候选矛盾的原文，没有则空列表）、"
        "reason（一两句中文理由）、missing（不通过时：缺什么就能过，如“需要第二次在别的任务里出现的用户原话”）、"
        "evidence（支持主张的引文列表 [{memory_id, quote}]，quote 必须是 context 里连续的 15 到 160 字原文，不得拼接改写）。\n"
        "只返回 JSON：{\"results\":[{\"id\":\"...\",\"evidence_ok\":true,\"user_authored\":0.0,\"generalizable\":0.0,"
        "\"clear_with_conditions\":0.0,\"explicit_enduring\":false,\"temporary\":false,\"one_off\":false,\"conflicts\":[],"
        "\"evidence\":[],\"reason\":\"\",\"missing\":\"\"}]}。每个输入恰好一项。\n输入：\n"
        + json.dumps(items, ensure_ascii=False)
    )


def _score(value) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def verdict(row: dict | None, check: dict, config: dict | None = None) -> dict:
    """把一项模型评审（或纯预检结果）合成为结论。``row`` 为 None 表示只按预检裁决（硬条件不过）。"""
    config = config or load_config()
    review = config["review"]
    if check.get("hard_fail") or row is None:
        return {"status": NOT_PASSED, "score": 0.0, "scores": {}, "hard_condition": "evidence_locatable",
                "reasons": check.get("reasons") or ["证据硬条件未满足"], "missing": check.get("missing") or [],
                "model_reviewed": False}
    scores = {key: _score(row.get(key)) for key in SCORED_ITEMS}
    reasons, missing = [], []
    if check.get("assistant_only"):
        scores["user_authored"] = 0.0
        reasons.append("可定位的来源全是助手的话，没有用户本人的原话")
        missing.append("找到用户本人说过这条偏好的原话")
    if row.get("evidence_ok") is False:
        reasons.append("引用的原文不支持候选主张")
        missing.append("换成确实支持该主张的用户原话")
    # 写入防线（F1）：一次性指令不升格、临时要求不记成永久——这两条是否决项，不靠分数抵消。
    vetoed = False
    if row.get("one_off") is True:
        scores["generalizable"] = 0.0
        vetoed = True
        reasons.append("一次性指令，不升格为偏好")
        missing.append("在别的任务里再次出现的同类要求")
    if row.get("temporary") is True and row.get("explicit_enduring") is not True:
        scores["generalizable"] = 0.0
        vetoed = True
        reasons.append("临时要求（这次/暂时），不记成永久偏好")
        missing.append("用户说明长期有效，或之后再次提出")
    min_authored = float(review.get("min_user_authored", 0.5))  # 地板：另两项满分时 0.25 也能过线，这里单独设门槛
    total = round(sum(scores[key] * float(review["weights"][key]) for key in SCORED_ITEMS), 3)
    passed = (total >= float(review["pass_line"]) and row.get("evidence_ok") is not False and scores["user_authored"] >= min_authored
              and not vetoed and not check.get("assistant_only"))
    conflicts = row.get("conflicts") if isinstance(row.get("conflicts"), list) else []
    if not passed:
        for key in SCORED_ITEMS:
            if scores[key] < 0.5:
                reasons.append({"user_authored": "不是用户本人的表达", "generalizable": "不可泛化",
                                "clear_with_conditions": "表述不清或缺适用条件"}[key] + f"（{scores[key]:.2f}）")
        if row.get("reason"):
            reasons.append(str(row["reason"])[:300])
        if row.get("missing"):
            missing.append(str(row["missing"])[:300])
    return {"status": PASSED if passed else NOT_PASSED, "score": total, "scores": scores, "hard_condition": None,
            "reasons": reasons, "missing": missing, "conflicts": conflicts, "model_reviewed": True,
            "explicit_enduring": row.get("explicit_enduring") is True, "evidence": row.get("evidence") or [],
            "reason": str(row.get("reason") or "")[:500]}


def unreviewed(candidate_id: str, error: str) -> dict:
    """网关/模型调用失败：未评审，可重试；不是“不通过”。"""
    return {"id": candidate_id, "status": UNREVIEWED, "retryable": True, "reason": "provider_error:" + str(error)[:120],
            "at": dt.datetime.now(dt.timezone.utc).isoformat()}


def as_semantic_review(candidate_id: str, result: dict) -> dict:
    """通过的分项评审转成既有发布链路（``publication_review``）认的旧格式；旧链路的原文回读与独立来源校验照旧执行。"""
    return {"id": candidate_id, "support": "supported", "scope_ok": True, "conditions_preserved": True,
            "source_role_ok": True, "hypothetical_only": False, "conflicts": [],
            "evidence": [e for e in result.get("evidence") or [] if isinstance(e, dict)],
            "reason": result.get("reason") or "", "scored_review": {k: result.get(k) for k in ("score", "scores", "status")}}


def is_provider_error(review: dict | None) -> bool:
    reason = str((review or {}).get("reason") or "")
    return reason.startswith("provider_output_unrecoverable") or reason.startswith("provider_error")


def classify_legacy_review(review: dict) -> dict:
    """旧规则评审结果的原因分类（只读分析用）。"""
    if is_provider_error(review):
        return {"bucket": "provider_error", "failed_flags": []}
    flags = []
    if review.get("support") != "supported":
        flags.append("support=" + str(review.get("support")))
    for key in ("scope_ok", "conditions_preserved", "source_role_ok"):
        if review.get(key) is not True:
            flags.append(key)
    if review.get("hypothetical_only") is not False:
        flags.append("hypothetical_only")
    if review.get("conflicts"):
        flags.append("conflicts")
    bucket = "model_" + str(review.get("support") or "missing")
    return {"bucket": bucket, "failed_flags": flags}


# ---- 可复审队列 ---------------------------------------------------------------------------------

def queue_entry(candidate: dict, result: dict, key: str | None = None) -> dict:
    return {"id": candidate.get("id"), "status": result.get("status"), "review_key": key,
            "text_sha256": sha256(str(candidate.get("text") or "").encode("utf-8")).hexdigest()[:16],
            "score": result.get("score"), "scores": result.get("scores"), "reasons": result.get("reasons") or [],
            "missing": result.get("missing") or [], "retryable": result.get("status") == UNREVIEWED or bool(result.get("missing")),
            "queued_at": dt.datetime.now(dt.timezone.utc).isoformat()}


def merge_queue(path: str | Path, entries: dict[str, dict], resolved: set[str] | None = None) -> dict:
    """合并写入可复审队列（同 id 以新的为准；已发布的移出）。调用方负责加锁与原子写。"""
    path = Path(path)
    try:
        current = json.loads(path.read_text(encoding="utf-8"))
        items = current.get("items") if current.get("schema") == QUEUE_SCHEMA else {}
    except (OSError, ValueError):
        items = {}
    items = dict(items or {})
    items.update(entries)
    for done in resolved or set():
        items.pop(done, None)
    return {"schema": QUEUE_SCHEMA, "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(), "items": items}
