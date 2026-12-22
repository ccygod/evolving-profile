#!/usr/bin/env python3
"""Forced UserPromptSubmit task-guidance entry check.

This is the host adapter boundary for the guidance MCP implementation.  It
invokes the same read-only GuidanceRepository selector used by
``get_preference`` and records that the check happened.  It does not run
historical recall, research, source reads, or long-term publication.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
import re
from pathlib import Path
import sys
import uuid
from lib.instruction_entry import VERSION, instruction_block, instruction_receipt
from lib.content import extract_task_user_request
from task_state import TaskStateStore
from lib import ep_paths as _ep_paths
from lib.quiet_failures import note as _note_quiet
from lib.memory_policy import classify_memory_policy
from entry_navigation import build_navigation_map

GUIDANCE_SRC = Path(os.environ.get("EVOLVING_PROFILE_GUIDANCE_SRC", str(Path(__file__).resolve().parents[1] / "guidance")))
GUIDANCE_CONFIG = Path(os.environ.get("EVOLVING_PROFILE_GUIDANCE_CONFIG", str(Path.home() / ".evolving-profile/guidance-v1/guidance-v1.json")))
# None = 跟 EVOLVING_PROFILE_STATE_ROOT（调用时读取）；测试可直接给它赋路径
RECEIPT_ROOT = None
MAX_TOKENS = 5000
MAX_CANDIDATES = 6
MAX_CONTEXT_CHARS = 6500
AGENT_ENTRY_MAX_CONTEXT_CHARS = 12000
PROMPT_INGRESS = None
TASK_STATE_ROOT = None


def receipt_root() -> Path:
    return Path(RECEIPT_ROOT) if RECEIPT_ROOT else _ep_paths.audit_root() / "guidance-entry-receipts"


def prompt_ingress() -> Path:
    return Path(PROMPT_INGRESS) if PROMPT_INGRESS else _ep_paths.audit_root() / "prompt-ingress.jsonl"


def task_state_root() -> Path:
    return Path(TASK_STATE_ROOT) if TASK_STATE_ROOT else _ep_paths.state_root() / "task-state"


# A very short message in a session that already has an active task is almost
# always a follow-up to it ("加重试", "修配置和残留"), whatever words it happens
# to use. The bound stays low on purpose: a sentence long enough to name its own
# object ("检查本机哪些历史项目、缓存和备份待删除") is a task in its own right.
SHORT_FOLLOWUP_MAX_CHARS = 12
# Guidance already delivered in this session is not sent again until this many
# prompts later, or until the host compacts or restarts the conversation.
REDELIVER_AFTER_PROMPTS = 12


def row_identity(row: dict) -> str:
    """偏好条目用自己的编号；心智模型的章节没有编号，章节名（mechanism）又几乎都一样，用完整模型编号。"""
    if row.get('id'):
        return str(row['id'])
    section = str(row.get('section_id') or '')
    if row.get('model_id'):
        return str(row['model_id']) + ('' if section in ('', 'mechanism') else '#' + section)
    return section


class SessionDeliveryLedger:
    """Which guidance bodies this session's Agent has already been given.

    Re-sending an unchanged record every prompt costs context and teaches the
    Agent to skim the block. The ledger is a per-session cache of delivery, not
    memory: it expires with the session, is cleared on compaction, and a changed
    revision is always delivered again.
    """
    def __init__(self, root: Path, session_id: str):
        self.path = Path(root) / (hashlib.sha256(str(session_id).encode()).hexdigest() + '.delivered.json')
        try:
            value = json.loads(self.path.read_text(encoding='utf-8'))
            self.prompt_count = int(value.get('prompt_count') or 0)
            self.items = dict(value.get('items') or {})
        except (OSError, ValueError, TypeError):
            self.prompt_count, self.items = 0, {}
        self.prompt_count += 1

    @staticmethod
    def _key(row: dict) -> str:
        return row_identity(row)

    @staticmethod
    def _revision(row: dict) -> str:
        return str(row.get('revision') or row.get('model_revision') or row.get('content_sha256') or '')

    def still_delivered(self, row: dict) -> bool:
        entry = self.items.get(self._key(row))
        return bool(entry and entry.get('revision') == self._revision(row)
                    and self.prompt_count - int(entry.get('at_prompt') or 0) < REDELIVER_AFTER_PROMPTS)

    def mark(self, rows) -> None:
        for row in rows:
            if self._key(row):
                self.items[self._key(row)] = {'revision': self._revision(row), 'at_prompt': self.prompt_count}

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix('.tmp')
            temporary.write_text(json.dumps({'prompt_count': self.prompt_count, 'items': self.items}, ensure_ascii=False), encoding='utf-8')
            temporary.replace(self.path)
        except OSError:
            pass


def withdraw_delivery(session_id: str, identities, root: Path | None = None) -> int:
    """限长降级把正文换成摘要或编号的偏好，本轮没有把全文送达：撤掉送达记录，下一轮照常再送。
    送达记录在限长之前就写了，不撤的话之后每轮只说“此前已送达且未变化”，模型却从没见过正文。"""
    ids = {str(value) for value in identities or ()}
    if not session_id or not ids:
        return 0
    ledger = SessionDeliveryLedger(Path(root or task_state_root()), session_id)
    ledger.prompt_count = max(0, ledger.prompt_count - 1)  # 读入时加了一，这里不是新的一轮
    hit = [key for key in ids if ledger.items.pop(key, None) is not None]
    if hit:
        ledger.save()
    return len(hit)


def reset_session_delivery(session_id: str, root: Path | None = None) -> None:
    """Forget what was delivered: the host dropped or rewrote the conversation."""
    try:
        (Path(root or task_state_root()) / (hashlib.sha256(str(session_id).encode()).hexdigest() + '.delivered.json')).unlink(missing_ok=True)
    except OSError:
        pass
    try:
        from lib.injection_layout import reset as reset_injection_ledger
        reset_injection_ledger(Path(root or task_state_root()), session_id)
    except Exception as quiet_exc:
        _note_quiet("guidance_entry.reset_session_delivery", quiet_exc)


def _continuation_only(text: str) -> bool:
    value=re.sub(r'[\s，。！？!?、,]+','',str(text or ''))
    simple=bool(re.fullmatch(r'(?:那|你|就|赶紧|啊|吧|好|好的|可以|继续|接着|执行|开工|开始|处理|不要停|别停|都完事儿了吗)+',value))
    referenced=bool(re.fullmatch(r'(?:那)?(?:你)?(?:就)?按(?:你|上面|刚才)(?:的)?(?:建议|方案|思路)(?:的)?(?:执行|处理|继续|做)(?:吧|啊)?',value))
    repair=bool(re.fullmatch(r'(?:那|这个|这件事|刚才|上面|上述)?(?:你)?(?:建议)?(?:怎么|如何)?(?:修|修改|改|优化|处理|做|解决|推进)(?:好|完|下|一下)?(?:呢|啊|吧)?',value))
    return simple or referenced or repair


def _active_context(hook_input: dict, current_prompt: str) -> str:
    supplied = str(hook_input.get("memory_full_prompt") or "").strip()
    if supplied:
        return supplied
    session_id = str(hook_input.get("session_id") or "").strip()
    if not session_id or not prompt_ingress().is_file():
        return ""
    try:
        # Read a bounded tail: it contains the most recent ingress rows while
        # avoiding a full history scan at UserPromptSubmit.
        with prompt_ingress().open("rb") as stream:
            stream.seek(0, 2)
            stream.seek(max(0, stream.tell() - 512_000))
            rows = stream.read().decode("utf-8", errors="ignore").splitlines()
        recent=[]
        for raw in reversed(rows):
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if str(row.get("session_id") or "") != session_id:
                continue
            # Rows recorded before envelope stripping can hold a host event or
            # a leading reminder; only what the user wrote is context.
            prior = extract_task_user_request(str(row.get("prompt_preview") or row.get("prompt") or "")).strip()
            if prior and prior != current_prompt and not _continuation_only(prior) and prior not in recent:
                recent.append(prior[:1200])
                if len(recent)>=3:break
        if recent:return "最近用户前文（仅消解本轮指代，不继承旧授权）：\n" + "\n".join(reversed(recent))
    except OSError:
        pass
    return ""


def _phase(prompt: str) -> str:
    value = str(prompt or "")
    if any(term in value for term in ("验收", "测试", "验证", "回归", "审计", "核对")):
        return "verify"
    if any(term in value for term in ("交付", "发布", "发送", "写成", "整理成")):
        return "deliver"
    if any(term in value for term in ("分析", "判断", "比较", "为什么", "原因", "权衡")):
        return "analyze"
    if any(term in value for term in ("解释", "讲讲", "怎么理解", "机制", "原理")):
        return "understand"
    return "execute" if any(term in value for term in ("继续", "修复", "修改", "推进", "开始", "开工")) else "understand"


def simple_self_contained(prompt: str) -> bool:
    value = "".join(str(prompt or "").split()).casefold()
    return value in {"你好", "您好", "嗨", "hi", "hello", "hey", "谢谢", "谢谢你", "好的", "收到"}


def preference_memory_policy(prompt: str, requested: str = "allowed") -> str:
    classified = classify_memory_policy(prompt)["guidance_memory_policy"]
    return "forbidden" if requested == "forbidden" or classified == "forbidden" else "allowed"

def configured_candidate_limit() -> int:
    try:
        value = json.loads((Path.home() / ".evolving-profile/config/guidance-settings.json").read_text(encoding="utf-8"))
        return max(1, min(20, int(value.get("max_candidates", MAX_CANDIDATES))))
    except (OSError, ValueError, TypeError):
        return MAX_CANDIDATES


def build_request(hook_input: dict, prompt: str, context_ref: str, *, memory_policy: str = "allowed") -> dict:
    value = str(prompt or "").strip()
    normalized = re.sub(r"\s+", "", value).casefold()
    active_context = _active_context(hook_input, value) if classify_memory_policy(value)['history_allowed'] else ''
    if re.search(r'换个话题|另一个问题|新任务',value) or simple_self_contained(value):active_context=''
    explicit_continuation = _continuation_only(value) or value.startswith(("继续", "接着")) or bool(
        active_context and re.match(r"^(?:开工|开始执行|开始修|按(?:你|上面|刚才).{0,8}(?:建议|方案|思路))", value)
    )
    # A compact “再检查下” is a continuation only when the host supplied a
    # bounded active-task reconstruction. Without that evidence it remains a
    # self-contained request rather than inheriting arbitrary prior work.
    recheck_continuation = bool(
        active_context
        and len(normalized) <= 96
        and any(marker in normalized for marker in ("再检查", "再检察", "检查下", "检察下"))
    )
    referential_followup = bool(active_context and (
        re.match(r'^(?:那|那么|所以|还有|另外|再|还是|刚才|上面|上述|这个|这次)', value)
        or re.search(r'为什么(?:你)?(?:没|不)(?:用|查|读)|你(?:漏了|没查|没用|没读)',value)))
    short_followup = bool(active_context and 0 < len(normalized) <= SHORT_FOLLOWUP_MAX_CHARS)
    continuation = explicit_continuation or recheck_continuation or referential_followup or short_followup
    if not continuation:
        active_context = ""
    phase = _phase(value)
    return {
        "context_ref": context_ref,
        "check_id": context_ref.removeprefix('entry:') if context_ref.startswith('entry:') else None,
        "task": {
            "objective": value or "本轮用户消息入口检查",
            "current_user_message": value,
            "context_summary": active_context[:6000],
            "previous_user_messages": [],
            "continuation": continuation,
            "phase": phase,
            "current_constraints": ["当前用户 Prompt 优先", "多维度偏好仅作 advisory reference"],
            "domains": [],
            "media": [],
            "resolved_entities": [],
            "unresolved_references": [],
        },
        "loaded": [],
        "memory_policy": preference_memory_policy(value, memory_policy),
        "max_tokens": MAX_TOKENS,
        "max_candidates": configured_candidate_limit(),
        "entry_adapter": True,
        # Production entry: same semantic mode as the MCP user_preference tool
        # (mcp_runtime.preference_semantic_mode), so both paths agree.
        "semantic_recall": _production_semantic_mode(),
    }


def _production_semantic_mode() -> str:
    if str(GUIDANCE_SRC) not in sys.path:
        sys.path.insert(0, str(GUIDANCE_SRC))
    try:
        from mcp_runtime import preference_semantic_mode
        return preference_semantic_mode()
    except Exception as quiet_exc:
        _note_quiet("guidance_entry._production_semantic_mode", quiet_exc)
        return "local"


def _call_preference(request: dict) -> dict:
    if str(GUIDANCE_SRC) not in sys.path:
        sys.path.insert(0, str(GUIDANCE_SRC))
    script_root = str(Path(__file__).resolve().parent)
    if script_root not in sys.path:
        sys.path.insert(0, script_root)
    # Call the same implementation behind the registered
    # mcp__evolving_profile_controller__get_preference tool. The stdio server is a
    # line-oriented process and must not be imported from a Hook (it would
    # consume the Hook stdin); the entry adapter uses its underlying runtime
    # function directly and records the boundary separately.
    from mcp_runtime import load_repository, get_preference_response
    return get_preference_response(load_repository(GUIDANCE_CONFIG), request, record=False)


# Test/replay compatibility only; current entry path calls _call_preference.
_call_task_guidance = _call_preference


def _entry_relevant(prompt: str, item: dict) -> bool:
    """Drop narrow topic guidance when the entry query has no matching anchor."""
    query = "".join(str(prompt or "").split()).casefold()
    text = "".join(" ".join(str(item.get(key) or "") for key in ("text", "applies_when", "exceptions")).split()).casefold()
    # The current Evolving Profile product supersedes a narrow earlier rule
    # that required preserving the original Hindsight product wholesale. Keep
    # it in the registry for historical audit, but do not inject it as current
    # guidance merely because the prompt mentions the memory system.
    obsolete_markers = ("原版hindsight", "完整保留", "严禁删减", "轻量原型", "替代memory.md", "绕过hook")
    if "evolvingprofile" in query and "hindsight" in text and sum(marker in text for marker in obsolete_markers) >= 2:
        return False
    # Avoid returning a PPT/Word/Excel-specific preference for a generic UI
    # or test task. The task can still page the original result if needed.
    narrow = re.findall(r"[a-z][a-z0-9+.#-]{2,}", text)
    for token in narrow:
        if token.upper() in {"PPT", "PPTX", "WORD", "EXCEL", "PDF", "DOCX"} and token not in query:
            return False
    return True


ANNOTATE_MIN_CANDIDATES = 12
POINTER_CHARS = 36


def entry_relevance_enabled(environ=None) -> bool:
    """按本轮相关度挑候选偏好（EP_ENTRY_PREF_RELEVANCE，默认开）。

    只关“挑选”这一步：候选全部展开，排布、去重、候选数都不变。injection.mode=legacy 会把它们一起关掉，
    没法单独比较这一步还有没有用，所以另设这个窄开关（机制退役也只动它）。"""
    value = str((os.environ if environ is None else environ).get('EP_ENTRY_PREF_RELEVANCE', '1')).strip().casefold()
    return value not in {'0', 'off', 'false', 'no'}


def _preference_relevance(prompt: str, row: dict, *, context: str = '', task: dict | None = None, host: str | None = None) -> str:
    """与主动检索共用的相关度判定（lib/recall_relevance.classify_candidate，PRD C3），
    再补偏好自带作用范围（applies_when / scope）与提问、任务目标的匹配：任一命中就算相关。
    F7：偏好带治理字段（governance，开关 governance_view_fields 打开后才有）时，先按治理字段判
    （scope 的项目/领域/媒介、tier、applies_when、exceptions、补偿类只给目标宿主），字面判定只作兜底；
    补偿类对非目标宿主返回 'hidden'（不注入）。字段不存在时与原来一致。"""
    from lib.recall_relevance import classify_candidate, preference_scope_signal, governance_relevance
    gov = row.get('governance') if isinstance(row.get('governance'), dict) else None
    if gov:
        try:
            verdict = governance_relevance(gov, prompt, context=context, task=task, host=host)
            if not verdict['visible']:
                return 'hidden'
            if verdict['level'] not in ('none', 'unknown'):
                return verdict['level']
        except Exception as quiet_exc:  # noqa: BLE001
            _note_quiet("guidance_entry._preference_relevance", quiet_exc)
    text = ' '.join(str(row.get(key) or '') for key in ('text', 'content', 'applies_when', 'exceptions'))
    try:
        level = classify_candidate(prompt, {'text': text})['level']
        if level in ('none', 'unknown') and preference_scope_signal(row, prompt, context=context, task=task)['matched']:
            return 'weak'
        return level
    except Exception as quiet_exc:  # noqa: BLE001 — 判定失败按相关处理，宁多勿漏
        _note_quiet("guidance_entry._preference_relevance", quiet_exc)
        return 'weak'


DEFAULT_EFFECT = '在适用范围内作为多维度偏好参考，不扩张执行授权。'  # 发布流程的默认值；页脚已说过不扩大授权


def _informative(field: str, value) -> bool:
    """每条都一样、不带信息的字段不写：只有 user_id 的作用范围、默认的行动影响。"""
    if field == 'scope' and isinstance(value, dict):
        return any(v for k, v in value.items() if k != 'user_id')
    return bool(value) and not (field == 'effect_on_action' and value == DEFAULT_EFFECT)


def _hard_predicate_lines(result: dict, host: str | None) -> list[tuple[str, str]]:
    """顶层 hard_predicates[]（用户明确的禁令与“忘掉某事”）：不参与相关度筛选，每轮都给相关宿主。"""
    from lib.recall_relevance import governance_line, governance_relevance
    lines = []
    for row in result.get('hard_predicates') or []:
        if not isinstance(row, dict):
            continue
        gov = row.get('governance') if isinstance(row.get('governance'), dict) else {}
        try:
            if not governance_relevance(gov, '', host=host)['visible']:
                continue
        except Exception as quiet_exc:  # noqa: BLE001
            _note_quiet("guidance_entry._hard_predicate_lines", quiet_exc)
        tier = row.get('prohibition_tier') if isinstance(row.get('prohibition_tier'), dict) else {}
        kind = '硬约束（动作边界）' if tier.get('tier') == 'action_bound' else '硬约束'
        identity = str(row.get('id') or '')
        lines.append((identity, governance_line(identity, gov, kind, fallback_text=str(row.get('text') or ''))))
    return lines


def _pointer(row: dict) -> str:
    when = row.get('applies_when')
    when = '、'.join(map(str, when)) if isinstance(when, list) else str(when or row.get('text') or '')
    when = when.replace('<', '&lt;').replace('\n', ' ')
    return str(row.get('id') or '') + '（' + (when[:POINTER_CHARS] + ('…' if len(when) > POINTER_CHARS else '')) + '）'


def render_entry(result: dict, prompt: str = "", *, max_chars=None, include_instruction=True, ledger=None,
                 relevance: bool = False, context: str = "", task: dict | None = None,
                 expand_limit: int | None = None, pick: str | None = None, host: str | None = None) -> tuple[str, dict]:
    """Pack whole records; the receipt describes exactly the emitted bodies.

    With a ``ledger``, records the session already holds are named in one line
    instead of repeated, and an entry with nothing new to say renders as ''.
    With ``relevance`` (annotate 档, PRD C2/C3)，候选偏好按与本轮提问的相关度选：相关的全文注入，
    判为无关的不占正文位置，只列编号与适用条件摘要，仍可用 read_preference_unit 读取。
    分档投递（J15）给出 ``expand_limit`` 时，相关的候选偏好最多展开这么多条，其余同样只列编号（宁多勿漏：编号照给）；
    ``pick=all_relevant_with_scores``（强档）在每条后标相关度，交给模型取舍。两者为 None 时行为不变。
    """
    budget = MAX_CONTEXT_CHARS if max_chars is None else max(0, int(max_chars))
    manual = instruction_block('user-prompt-submit') + '\n' if include_instruction else ''
    stable, included, models, bodies = [], [], [], []
    selected_ids = {str(row.get('id')) for row in result.get('included') or []}
    deferred = [{k:v for k,v in row.items() if k in ('id','revision','section_id','reason')}
                for row in result.get('deferred') or []]
    start = f'<evolving_profile_guidance_entry version="{VERSION}" mode="forced_task_guidance_check">\n'
    footer = '\n候选需核对条件和例外；未读内容可用 Get Preference 分页或 read_preference_unit 补读。当前要求优先，查询不扩大授权。\n</evolving_profile_guidance_entry>'
    used = len(manual) + len(start) + len(footer) + 260
    groups = (('候选偏好', result.get('included') or [], included),
              ('稳定协作骨架', [x for x in result.get('stable_profile') or [] if str(x.get('id')) not in selected_ids], stable),
              ('融合心智模型', result.get('model_sections') or [], models))
    repeated, pointers, hidden = [], [], []
    hard_rows = _hard_predicate_lines(result, host) if result.get('hard_predicates') else []
    hard_ids, hard_lines = {identity for identity, _ in hard_rows}, [line for _, line in hard_rows]
    if hard_lines:
        tiers = result.get('prohibition_tiers') if isinstance(result.get('prohibition_tiers'), dict) else None
        if tiers is not None:
            # 禁令分档（WP-803）开着：全局红线每轮都给，动作边界类只在本轮命中对应动作时带出
            actions = '、'.join(str(v) for v in tiers.get('turn_action_labels') or [])
            head = '用户明确的硬约束（全局红线每轮都给' + ('；按本轮动作“' + actions + '”带出相关禁令' if actions else '') + '）：\n'
        else:
            head = '用户明确的硬约束（不经相关度筛选，每轮都给）：\n'
        hard_block = head + '\n'.join(hard_lines) + '\n'
        used += len(hard_block)
    else:
        hard_block = ''
    for kind, rows, emitted in groups:
        for row in rows:
            identity = row_identity(row)
            text = str(row.get('text') or row.get('content') or '')
            if identity in hard_ids:
                continue  # 同一条已作为硬约束全文给出，不再以候选身份重复
            if ledger is not None and text and ledger.still_delivered(row):
                repeated.append(identity)
                continue
            level = None
            gov = row.get('governance') if isinstance(row.get('governance'), dict) else None
            if gov and gov.get('kind') == 'assistant_compensation':
                from lib.recall_relevance import governance_relevance
                if not governance_relevance(gov, prompt, host=host)['visible']:
                    hidden.append(identity)
                    continue
            if relevance and kind == '候选偏好':
                level = _preference_relevance(prompt, row, context=context, task=task, host=host)
                if level == 'hidden':
                    hidden.append(identity)
                    continue
                if level in ('none', 'unknown'):
                    pointers.append(row)
                    continue
                if expand_limit is not None and len(included) >= int(expand_limit):
                    pointers.append(row)
                    continue
            if gov:
                from lib.recall_relevance import governance_line
                body = governance_line(identity, gov, kind, fallback_text=text)
            else:
                body = f'- {kind} {identity}：{text}'
            if level and pick == 'all_relevant_with_scores':
                body += f'（相关度={level}）'
            for field, label in (() if gov else (('scope','作用范围'),('applies_when','适用条件'),('exceptions','例外'),('effect_on_action','行动影响'))):
                if _informative(field, row.get(field)):
                    body += '\n  ' + label + '：' + json.dumps(row[field], ensure_ascii=False)
            # Escape structural markup from stored content; never cut a record.
            body = body.replace('<', '&lt;')
            if not text or used + len(body) + 1 > budget:
                deferred.append({'id':identity,'revision':row.get('revision'),'reason':'entry_body_budget'})
                continue
            bodies.append(body); emitted.append(row); used += len(body) + 1
    coverage = 'partial_entry_body_with_deferred' if deferred else str(result.get('coverage') or 'unknown')
    summary = f'coverage={coverage}；{len(stable)} 条稳定协作骨架；{len(included)} 条候选偏好已写入本轮上下文；{len(models)} 个模型章节；{len(deferred)} 条未读。\n'
    if repeated:
        summary += f'另有 {len(repeated)} 条本会话此前已送达且未变化，仍然有效，不再重复。\n'
    pointer_line = ''
    if pointers:
        pointer_line = ('\n另有 ' + str(len(pointers)) + ' 条候选偏好与本轮提问字面关联不明显，未展开：'
                        + '；'.join(_pointer(row) for row in pointers) + '。需要时用 read_preference_unit 按编号读。')
        if used + len(pointer_line) > budget:
            pointer_line = '\n另有 ' + str(len(pointers)) + ' 条候选偏好与本轮提问字面关联不明显，未展开；可用 Get Preference 读取。'
    value = manual + start + summary + hard_block + '\n'.join(bodies) + pointer_line + footer
    if ledger is not None and not bodies and not deferred and not pointers and not hard_block:
        # Nothing new for the Agent to read: say nothing rather than a header.
        value = manual
    if len(value) > budget:
        value = ''
        stable, included, models = [], [], []
        coverage = 'entry_budget_unavailable'
    if ledger is not None and value:
        ledger.mark(stable + included + models)
    extra = {'withheld_low_relevance': [str(row.get('id') or '') for row in pointers]} if relevance else {}
    if hidden:
        extra['hidden_other_host'] = hidden
    if hard_lines:
        extra['hard_predicates'] = [str(row.get('id') or '') for row in result.get('hard_predicates') or [] if isinstance(row, dict)]
        if isinstance(result.get('prohibition_tiers'), dict):
            extra['prohibition_tiers'] = {k: result['prohibition_tiers'].get(k) for k in
                                          ('turn_actions', 'global', 'global_truncated', 'action_bound_carried')}
    return value, {'stable_profile':stable,'included':included,'preference_candidates':included,**extra,
        'model_sections':models,'deferred':deferred,'coverage':coverage,'already_delivered_this_session':repeated,
        'budget':dict(result.get('budget') or {}),'next_cursor':result.get('next_cursor')}


def _entry_host(hook_input=None):
    try:
        from lib.host_identity import resolve_host_id
        return resolve_host_id('recall', hook_input if isinstance(hook_input, dict) else None)
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("guidance_entry._entry_host", quiet_exc)
        return None


def _tier_injection(hook_input=None) -> dict:
    """分档投递（J15）开着时本轮模型档的 injection 参数；关着时 {}（行为不变）。"""
    try:
        from lib.recall_delivery import tier_delivery
        tier = tier_delivery(hook_input=hook_input if isinstance(hook_input, dict) else None, entry='recall')
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("guidance_entry._tier_injection", quiet_exc)
        tier = None
    return dict((tier or {}).get('injection') or {})


def _injection_annotate() -> bool:
    try:
        from lib.injection_layout import injection_mode
        return injection_mode() == 'annotate'
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("guidance_entry._injection_annotate", quiet_exc)
        return False


def format_context(result: dict, prompt: str = "") -> str:
    return render_entry(result, prompt)[0]


SLIM_OBJECTIVE_CHARS = 400


def _slim_enabled() -> bool:
    try:
        from lib.injection_layout import slim_enabled
        return slim_enabled()
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("guidance_entry._slim_enabled", quiet_exc)
        return False


def _slim_task_state(block: dict, state_file: str) -> dict:
    """新任务的状态就是用户刚说的那句话，整块不发；续问只给上一轮目标和进展，每句原话只出现一次。"""
    objective, message = block.get('current_objective'), block.get('current_message')
    working = {key: value for key, value in (block.get('working_state') or {}).items()
               if value not in (None, '', [], {}) and not (key == 'goal' and value in (objective, message))
               and not (key == 'status' and value == 'active')}
    progress = {key: block[key] for key in ('constraints', 'completed', 'unresolved', 'objects', 'source_versions') if block.get(key)}
    if working:
        progress['working_state'] = working
    if not block.get('continuation') and not progress:
        return {}
    out = {'continuation': bool(block.get('continuation')), 'authority': block.get('authority')}
    if objective and objective != message:
        out['current_objective'] = objective
        if len(str(objective)) > SLIM_OBJECTIVE_CHARS:
            out['current_objective'] = str(objective)[:SLIM_OBJECTIVE_CHARS] + '…'
            out.update(projection_truncated=True, full_state_file=state_file)
    if len(out) == 2 and not progress:
        return {}
    return {**out, **progress}


def _task_state_context(task_state: dict, session_id: str, budget: int) -> str:
    """Bound a duplicate task preview without cutting the manual/map or JSON."""
    start, end = '\n<evolving_profile_task_state>\n', '\n</evolving_profile_task_state>'
    fields = ('current_objective','current_message','continuation','continuation_context','source','authority','version',
              'update_reason','expires_at','constraints','completed','unresolved','objects','source_versions',
              'working_state_schema','working_state')
    block = {key:task_state[key] for key in fields if task_state.get(key) is not None}
    state_file = str(task_state_root() / (hashlib.sha256(session_id.encode()).hexdigest()+'.json'))
    if _slim_enabled():
        block = _slim_task_state(block, state_file)
        if not block:
            return ''

    def render(value):
        return start + json.dumps(value, ensure_ascii=False, separators=(',', ':')).replace('<', '\\u003c') + end

    full = render(block)
    if len(full) <= budget:
        return full
    # Full state remains in the local task store and the entry receipt. The
    # current user message is already visible to the Agent, so do not repeat it.
    block.pop('current_message', None)
    block.update(projection_truncated=True, full_state_file=state_file)
    for limit in (160, 80, 40):
        preview = {key:(value if key in ('version','continuation','projection_truncated','full_state_file')
                        else (str(value) if isinstance(value,str) else json.dumps(value,ensure_ascii=False))[:limit])
                   for key,value in block.items()}
        rendered = render(preview)
        if len(rendered) <= budget:
            return rendered
    return render({key:block[key] for key in ('version','projection_truncated','full_state_file') if key in block})

def _fit_entry_base(context: str, budget: int) -> str:
    """Shorten only L0 navigation lines while preserving complete XML blocks."""
    if len(context) <= budget:
        return context
    match = re.search(r'(<evolving_profile_navigation_map[^>]*>)([\s\S]*?)(</evolving_profile_navigation_map>)', context)
    if not match:
        return context[:budget]
    before, after = context[:match.start()], context[match.end():]
    allowance = max(200, budget - len(before) - len(after) - len(match.group(1)) - len(match.group(3)) - 60)
    body = match.group(2)
    compact = body[:allowance].rsplit('\n', 1)[0] + '\nL0 其余目录已按预算截断；仍可使用 catalog/recall/research 下钻。\n'
    return before + match.group(1) + compact + match.group(3) + after


def prepare_agent_owned_entry(hook_input: dict, prompt: str, *, memory_policy: str = "allowed") -> dict:
    """Supply L0 navigation plus a bounded Get Preference candidate packet."""
    invocation=str(hook_input.get('hook_invocation_id') or uuid.uuid4().hex)
    request=build_request(hook_input,prompt,'entry:'+invocation,memory_policy=memory_policy)
    policy=classify_memory_policy(prompt)
    policy['guidance_memory_policy']=request['memory_policy']
    navigation_context,navigation=build_navigation_map(GUIDANCE_CONFIG,policy)
    task_state=None;session_id=str(hook_input.get('session_id') or '').strip()
    if session_id:
        try:
            task_state=TaskStateStore(task_state_root()).record(
                session_id,prompt,hook_input.get('turn_id'),invocation,
                continuation=bool(request['task'].get('continuation')) and policy['history_allowed'],
            )
        except OSError:task_state=None
    context=instruction_block('user-prompt-submit',hook_input=hook_input)+'\n'+navigation_context+'\n'+(
        '<evolving_profile_guidance_entry version="'+VERSION+'" mode="navigation_plus_get_preference_candidate_packet">'
        '入口已提供轻量偏好与Bank地图，并附带有界的Get Preference候选包；候选仍由当前Agent结合完整Prompt判断是否展开或采用。'
        'Get Preference不是完整偏好注入；需要时继续按ID补读。'
        '据证据缺口调用catalog/recall/research/read_source；不得仅因当前上下文看似足够而跳过地图检查。'
        '</evolving_profile_guidance_entry>'
    )
    context = _fit_entry_base(context, AGENT_ENTRY_MAX_CONTEXT_CHARS - MAX_CONTEXT_CHARS - 400)
    guidance_result=None;guidance_rendered={'stable_profile':[],'included':[],'preference_candidates':[],'model_sections':[],'deferred':[],'coverage':'not_requested'}
    if request.get('memory_policy') != 'forbidden' and not simple_self_contained(prompt):
        try:
            candidate_request=dict(request,max_tokens=5000)
            relevance=_injection_annotate()
            if relevance:
                # 相关的都给：候选数不设成每轮固定的小上限，按相关度决定展开还是只列编号
                candidate_request['max_candidates']=max(int(candidate_request.get('max_candidates') or 0),ANNOTATE_MIN_CANDIDATES)
            guidance_result=_call_preference(candidate_request)
            remaining=max(0,AGENT_ENTRY_MAX_CONTEXT_CHARS-len(context)-400)
            ledger=SessionDeliveryLedger(task_state_root(),session_id) if session_id else None
            goal=str((task_state or {}).get('current_objective') or '')
            tier_injection=_tier_injection(hook_input)
            guidance_context,guidance_rendered=render_entry(guidance_result,prompt,max_chars=remaining,include_instruction=False,ledger=ledger,
                relevance=relevance and entry_relevance_enabled(),context=goal if goal!=prompt else '',task=dict(request.get('task') or {},cwd=hook_input.get('cwd')) if isinstance(hook_input,dict) and hook_input.get('cwd') else request.get('task'),
                expand_limit=tier_injection.get('preference_expand_limit') if relevance else None,
                pick=tier_injection.get('preference_pick') if relevance else None,
                host=_entry_host(hook_input))
            if remaining and guidance_context:
                context += '\n' + guidance_context
            if ledger is not None:
                ledger.save()
        except Exception as quiet_exc:
            _note_quiet("guidance_entry.prepare_agent_owned_entry", quiet_exc)
            guidance_result={'coverage':'unavailable','included':[],'deferred':[]}
            guidance_rendered['coverage']='unavailable'
    if task_state:
        context+=_task_state_context(task_state,session_id,AGENT_ENTRY_MAX_CONTEXT_CHARS-len(context))
    receipt={
        'schema':'hindsight.guidance-entry-check.v1','kind':'preference_entry_check','tool_name':'user_preference',
        'invocation_mode':'navigation_plus_get_preference_candidate_packet','delivery_stage':'navigation_and_guidance_candidates_prepared',
        'host_visibility':'hook_context_pending','at':datetime.now(timezone.utc).isoformat(),
        'session_id':hook_input.get('session_id'),'turn_id':hook_input.get('turn_id'),'hook_invocation_id':invocation,
        'request':request,'task_state':task_state,'instruction':instruction_receipt(),'navigation_map':navigation,
        'rendered_guidance':guidance_rendered,
        'stable_profile_count':len(guidance_rendered.get('stable_profile') or []),'preference_candidate_count':len(guidance_rendered.get('preference_candidates') or []),'selection_revision':(guidance_result or {}).get('selection_revision'),'coverage':guidance_rendered.get('coverage') or 'not_requested',
        'included_count':len((guidance_result or {}).get('included') or []),'entry_context_included_count':len(guidance_rendered.get('included') or []),'model_section_count':len(guidance_rendered.get('model_sections') or []),'deferred_count':len(guidance_rendered.get('deferred') or []),
        'result':guidance_result,'context_chars':len(context),'context_sha256':hashlib.sha256(context.encode()).hexdigest(),'error':None,
    }
    try:
        receipt_root().mkdir(parents=True,exist_ok=True);target=receipt_root()/(hashlib.sha256(invocation.encode()).hexdigest()+'.json');temporary=target.with_suffix('.tmp')
        temporary.write_text(json.dumps(receipt,ensure_ascii=False,indent=2),encoding='utf-8');temporary.replace(target)
    except OSError:pass
    return {'result':None,'context':context,'receipt':receipt}


def run_entry_check(hook_input: dict, prompt: str, *, memory_policy: str = "allowed") -> dict:
    invocation = str(hook_input.get("hook_invocation_id") or uuid.uuid4().hex)
    request = build_request(hook_input, prompt, "entry:" + invocation, memory_policy=memory_policy)
    task_state = None
    session_id = str(hook_input.get("session_id") or "").strip()
    if session_id:
        try:
            task_state = TaskStateStore(task_state_root()).record(
                session_id, prompt, hook_input.get("turn_id"), invocation,
                continuation=bool(request["task"].get("continuation")),
            )
            request["task"]["task_state"] = {
                key: task_state.get(key) for key in (
                    "current_objective", "current_message", "continuation",
                    "continuation_context", "source", "authority", "version",
                    "update_reason", "expires_at", "constraints", "completed",
                    "unresolved", "objects", "source_versions", "working_state_schema", "working_state",
                )
            }
        except OSError:
            task_state = None
    started = datetime.now(timezone.utc).isoformat()
    try:
        result = _call_preference(request)
        error = None
    except Exception as exc:  # Entry check must never block the user turn.
        result = {"coverage": "unavailable", "included": [], "model_sections": [], "deferred": [], "errors": [type(exc).__name__]}
        error = type(exc).__name__
    context, rendered = render_entry(result, prompt)
    if task_state:
        task_block = {
            key: task_state.get(key) for key in (
                "current_objective", "current_message", "continuation",
                "continuation_context", "source", "authority", "version",
                "update_reason", "expires_at", "constraints", "completed",
                "unresolved", "objects", "source_versions", "working_state_schema", "working_state",
            )
        }
        context += "\n<evolving_profile_task_state>\n" + json.dumps(task_block, ensure_ascii=False) + "\n</evolving_profile_task_state>"
    receipt = {
        "schema": "hindsight.guidance-entry-check.v1",
        "kind": "guidance_entry_check",
        "tool_name": "user_preference",
        "invocation_mode": "codex_UserPromptSubmit_entry_adapter",
        "delivery_stage": "entry_selected_then_hook_context_prepared",
        "host_visibility": "hook_context_pending",
        "at": started,
        "session_id": hook_input.get("session_id"),
        "turn_id": hook_input.get("turn_id"),
        "hook_invocation_id": invocation,
        "request": request,
        "task_state": task_state,
        "instruction": instruction_receipt(),
        "rendered_guidance": rendered,
        "stable_profile_count": len(rendered.get('stable_profile') or []),
        "preference_candidate_count": len(rendered.get('preference_candidates') or []),
        "selection_revision": result.get("selection_revision"),
        "coverage": rendered['coverage'],
        "included_count": len(result.get("included") or []),
        "entry_context_included_count": len(rendered['included']),
        "model_section_count": len(rendered['model_sections']),
        "deferred_count": len(rendered['deferred']),
        "result": result,
        "context_sha256": hashlib.sha256(context.encode("utf-8")).hexdigest(),
        "error": error,
    }
    try:
        receipt_root().mkdir(parents=True, exist_ok=True)
        target = receipt_root() / (hashlib.sha256(invocation.encode()).hexdigest() + ".json")
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(target)
    except OSError:
        pass
    return {"result": result, "context": context, "receipt": receipt}
