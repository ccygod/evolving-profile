"""Source-linked Session state and deterministic three-tier navigation summaries."""

from __future__ import annotations

import json
import re
import copy
import contextvars
from datetime import datetime, timezone

from .context_summary import BUDGETS, bounded_summary


FORM_TAG = "send_user_message_question_reply"
# Drafts made under these rules carry state_rules=CURRENT_STATE_RULES. A stored draft
# without it was made under the earlier rules and is rebuilt with them, so published
# summaries keep validating byte for byte after a rule change (2026-12-08 pilot:
# clause punctuation runs, host errors are not answers, fuller report rendering).
CURRENT_STATE_RULES = "scenario-state-rules.2026-12-08b"
_LEGACY_STATE_RULES = contextvars.ContextVar("scenario_legacy_state_rules", default=False)
FORM_PATTERN = re.compile(rf"^\s*<{FORM_TAG}>\s*(.*?)\s*</{FORM_TAG}>\s*$", re.S)
STATE_FIELDS = ("subject", "goal", "phase", "constraints", "corrections", "assistant_reports", "unresolved")
STATE_LIMITS={'text_max_chars_per_claim':180,'message_ids_min_per_claim':1,
              'message_ids_max_per_claim':4}
# Cardinality is a transport bound, not a reason to drop explicit conditions.
# The rendered full tier still independently enforces its total hard budget.
STATE_LIMITS['verbatim_text_max_chars_per_claim']=BUDGETS['session']['standard']['max_chars']
STATE_LIMITS['claims_max_per_array']=max(8,min(64,BUDGETS['session']['full']['max_chars']//80))
STATE_FIELD_ROLES={'subject':'user','goal':'user','constraints':'user','corrections':'user',
                   'assistant_reports':'assistant','unresolved':'user'}
USER_CLAIM_PROTOCOL='user_constraints_corrections_whole_source_clause.v1'
INTENT_FIELD_RULES={'covered':{'request':['subject','goal','constraints','unresolved'],
                             'constraint':['constraints'],'correction':['corrections'],
                             'acknowledgment':['subject','goal','constraints']},
                    'answered':{'request':['assistant_reports']}}


class StateValidationError(ValueError):
    """Stable public code plus bounded contract diagnostics, never claim text."""
    def __init__(self, violations):
        super().__init__('scenario_state_invalid')
        self.violations = violations

    def safe_detail(self):
        allowed_reasons={'state_shape_invalid','claim_shape_invalid','text_invalid','text_over_limit',
                         'array_invalid','array_over_limit','message_ids_invalid','message_ids_count_invalid'}
        rows=[]
        for item in self.violations if isinstance(self.violations,list) else []:
            if not isinstance(item,dict):continue
            field=item.get('field');reason=item.get('reason')
            if (not isinstance(field,str) or not re.fullmatch(
                r'state|(?:subject|goal)/(?:text|message_ids)|(?:constraints|corrections|assistant_reports|unresolved)(?:/(?:0|[1-9][0-9]{0,2})/(?:text|message_ids))?',field)
                or not isinstance(reason,str) or reason not in allowed_reasons):continue
            row={'field':field,'reason':reason}
            for key in ('actual','minimum','maximum'):
                value=item.get(key)
                if type(value) is int and 0<=value<=10**9:row[key]=value
            rows.append(row)
        maximum=max(128,4+8*STATE_LIMITS['claims_max_per_array'])
        return {'reason':'state_contract_violations','fields':list(dict.fromkeys(r['field'] for r in rows[:maximum])),
                'violations':rows[:maximum],'total_violations':len(rows),'truncated':len(rows)>maximum}


def _check_state_contract(state):
    """Collect all structural repairs in one retry; do not truncate or accept."""
    if not isinstance(state,dict) or set(state)!=set(STATE_FIELDS):
        raise StateValidationError([{'field':'state','reason':'state_shape_invalid'}])
    violations=[]
    def check_claim(value,path):
        maximum=STATE_LIMITS.get('verbatim_text_max_chars_per_claim',STATE_LIMITS['text_max_chars_per_claim']) if path.split('/')[0] in {'constraints','corrections'} else STATE_LIMITS['text_max_chars_per_claim']
        if not isinstance(value,dict) or set(value)!={'text','message_ids'}:
            violations.append({'field':path+'/text','reason':'claim_shape_invalid'});return
        text=value['text'];ids=value['message_ids']
        if not isinstance(text,str) or not text.strip():
            violations.append({'field':path+'/text','reason':'text_invalid'})
        elif len(text)>maximum:
            violations.append({'field':path+'/text','reason':'text_over_limit','actual':len(text),
                               'maximum':maximum})
        if not isinstance(ids,list):
            violations.append({'field':path+'/message_ids','reason':'message_ids_invalid'})
        elif not STATE_LIMITS['message_ids_min_per_claim']<=len(ids)<=STATE_LIMITS['message_ids_max_per_claim']:
            violations.append({'field':path+'/message_ids','reason':'message_ids_count_invalid','actual':len(ids),
                               'minimum':STATE_LIMITS['message_ids_min_per_claim'],'maximum':STATE_LIMITS['message_ids_max_per_claim']})
    for field in ('subject','goal'):check_claim(state[field],field)
    for field in ('constraints','corrections','assistant_reports','unresolved'):
        values=state[field]
        if not isinstance(values,list):violations.append({'field':field,'reason':'array_invalid'});continue
        if len(values)>STATE_LIMITS['claims_max_per_array']:
            violations.append({'field':field,'reason':'array_over_limit','actual':len(values),
                               'maximum':STATE_LIMITS['claims_max_per_array']})
        for index,value in enumerate(values[:64]):check_claim(value,f'{field}/{index}')
    if violations:raise StateValidationError(violations)
PHASE_LABELS = {"requested": "待处理", "in_progress": "讨论或执行中",
                "assistant_reported": "已答复（助手自述未独立核验）", "unknown": "状态未核实"}
CORRECTION_HINT = re.compile(r"不要|别再|别写|不是|改成|改为|更正|纠正|名字叫|正确写法|实际上")


def whole_user_clauses(text):
    """Whole sentences or explicit list items; commas never split conditions."""
    normalized=' '.join(str(text).split())
    # Proven native forms have already become exact answer text upstream.
    # An envelope still present here is literal source, not permission to
    # synthesize Q/A prose which the exact raw quote directory cannot locate.
    if FORM_PATTERN.fullmatch(str(text or '')):
        return [normalized] if normalized else []
    clauses=[normalized] if normalized else []
    segments=[];start=0
    # A run of closing marks ("吗！！", "?!") ends one sentence: splitting after the
    # first mark dropped the rest from the verbatim clause (2026-12-08, 3ef0d53c m17).
    pattern=(r'[。；;？！]|[!?](?=\s|$)' if _LEGACY_STATE_RULES.get()
             else r'[。；;？！?!]*[。；;？！](?:[。；;？！?!])*|[!?]+(?=\s|$)')
    for delimiter in re.finditer(pattern,normalized):
        segments.append(normalized[start:delimiter.end()]);start=delimiter.end()
    if start<len(normalized):segments.append(normalized[start:])
    for segment in segments:
        clause=segment.strip(' "\'“”‘’');clauses.append(clause)
        # A full stop followed by a new capitalized sentence is distinct from
        # dots inside URLs, paths, numbers and version identifiers. Preserve
        # conventional short title abbreviations rather than cutting names.
        starts=[0]
        for boundary in re.finditer(r'\.\s+(?=[A-Z])',clause):
            prefix=clause[:boundary.start()];word=re.search(r'([A-Za-z]+)$',prefix)
            if re.search(r'(?:\b[A-Za-z]\.)+[A-Za-z]$',prefix):continue
            if word and (len(word.group(1))==1 or word.group(1).lower() in {'mr','mrs','ms','dr','prof','sr','jr','vs','etc','dept','inc','ltd','corp','no','fig','approx'}):continue
            starts.append(boundary.end())
        if len(starts)>1:
            for i,start in enumerate(starts):clauses.append(clause[start:starts[i+1] if i+1<len(starts) else len(clause)].strip())
    for line in str(text).splitlines():
        match=re.match(r'^\s*(?:[-*•]|[0-9]+[.)、])\s+(.+)$',line)
        if match:clauses.append(' '.join(match.group(1).split()).strip(' "\'“”‘’'))
    # Blank-line paragraph boundaries remain selectable without deleting any
    # source. A paragraph is a quote option, never semantic sufficiency proof;
    # conditions crossing paragraphs still require the complete original.
    for paragraph in re.split(r'\n\s*\n',str(text)):
        clauses.append(' '.join(paragraph.split()).strip(' "\'“”‘’'))
    return list(dict.fromkeys(c for c in clauses if c))


def _clause_source_text(message):
    """The user text the model is shown, so a faithful quote of it can verify.

    A parseable form reply is shown as "问题：… 回答：…" (see
    project_source_messages); checking quotes against its raw JSON instead
    rejected every constraint taken from a form answer.
    """
    raw=str(message.get('text') or '')
    form_context=message.get('form_reply_context')
    if isinstance(form_context,dict) and form_context.get('schema')=='evolving-profile.native-form-answer.v1':
        return raw
    if raw.lstrip().startswith(f"<{FORM_TAG}>") and not message.get('form_reply_unverified'):
        answers=parse_form_reply(raw)
        if answers:
            return "；".join(f"问题：{item['question']} 回答：{item['answer']}" for item in answers)
    return raw


def user_clause_catalog(source):
    from source_safety import mask_text
    return [{'message_id':m['evidence_id'],'clauses':[
        {'clause_index':index,'text':mask_text(c),'eligible':len(c)<=STATE_LIMITS.get('verbatim_text_max_chars_per_claim',STATE_LIMITS['text_max_chars_per_claim']) and mask_text(c)==c}
        for index,c in enumerate(whole_user_clauses(_clause_source_text(m)))]} for m in source['messages'] if m['role']=='user']


def source_clause_transport(source,messages):
    """Lossless quote directory over already-masked projected source text.

    This is only a wire representation. Expansion/eligibility still uses the
    original host catalog, not provider-returned spans or normalized strings.
    """
    by_id={m['message_id']:m['text'] for m in messages}
    rows=user_clause_catalog(source)
    for row in rows:
        text=by_id.get(row['message_id'],'')
        for i,clause in enumerate(row['clauses']):
            words=clause['text'].split()
            match=re.search(r'\s+'.join(re.escape(w) for w in words),text) if words else None
            if not match:continue
            encoded={k:v for k,v in clause.items() if k!='text'}
            encoded.update(source_span=[match.start(),match.end()],text_normalization='whitespace_folded')
            if len(json.dumps(encoded,ensure_ascii=False))<len(json.dumps(clause,ensure_ascii=False)):
                row['clauses'][i]=encoded
    return rows


def expand_state_clause_selections(source,state):
    """Expand model-chosen whole clauses, never infer their semantic category.

    Caller checks the returned source revision first. Normal role, verbatim,
    cardinality, summary budget and independent coverage gates still follow.
    """
    if not isinstance(state,dict):return state
    catalog={m['message_id']:m['clauses'] for m in user_clause_catalog(source)}
    result=copy.deepcopy(state)
    for field in ('constraints','corrections'):
        rows=result.get(field)
        if not isinstance(rows,list):continue
        for i,row in enumerate(rows):
            if not isinstance(row,dict) or 'clause_index' not in row:continue
            ids=row.get('message_ids');index=row.get('clause_index')
            if (set(row)!={'clause_index','message_ids'} or not isinstance(ids,list) or len(ids)!=1
                or not isinstance(ids[0],str) or type(index) is not int or index<0):
                raise ValueError('scenario_state_clause_reference_invalid')
            clauses=catalog.get(ids[0],[])
            if index>=len(clauses) or clauses[index]['eligible'] is not True:
                raise ValueError('scenario_state_clause_reference_invalid')
            rows[i]={'text':clauses[index]['text'],'message_ids':list(ids)}
    return result


def state_field_catalog(source,draft,refs=None):
    refs=refs or {m['evidence_id']:m['evidence_id'] for m in source['messages']}
    result=[]
    for field,role in STATE_FIELD_ROLES.items():
        claims=[draft['state'][field]] if field in {'subject','goal'} else draft['state'][field]
        for i,claim in enumerate(claims):
            path=field+'/text' if field in {'subject','goal'} else f'{field}/{i}/text'
            result.append({'state_path':path,'role':role,'supported_message_refs':[refs[mid] for mid in claim['message_ids']],
                           'field_text':claim['text'],'summary_paths':[tier for tier in ('compact','standard','full')
                                                                     if claim['text'] in draft['summaries'][tier]]})
    return result


def parse_form_reply(text: str) -> list[dict] | None:
    match = FORM_PATTERN.fullmatch(str(text or ""))
    if not match:
        return None
    try:
        rows = json.loads(match.group(1))
    except (TypeError, ValueError):
        return None
    if not isinstance(rows, list) or not rows:
        return None
    result = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        question, answer = row.get("question"), row.get("answer")
        if not isinstance(question, str) or not question.strip() or not isinstance(answer, str) or not answer.strip():
            return None
        result.append({"question": question.strip(), "answer": answer.strip()})
    return result


# Host/transport text that is not a turn of the conversation: an assistant "reply" that
# is only a transport error, and the host's interrupt marker in a user row. They were
# read as real answers, so a turn answered only by "Request timed out" or a 429 got
# phase "assistant_reported" and every reviewer rejected it (2026-12-08: 15547278,
# 9c2710c6). The text stays in the source; only answeredness/phase ignore it.
_HOST_NON_ANSWER = re.compile(
    r"(?:Request timed out\.?|No response requested\.?|API Error:.{0,3000}"
    r"|You've hit your [^\n]{0,80}limit[^\n]{0,160}"
    r"|\[Request interrupted by user[^\]]{0,80}\])", re.S)


def is_host_non_turn(message) -> bool:
    """True for transport errors and host interrupt markers; never for real wording."""
    if not isinstance(message, dict):
        return False
    text = str(message.get("text") or "").strip()
    # A long body is allowed only for "API Error:" (it carries the provider's JSON).
    return bool(text) and len(text) <= 3200 and _HOST_NON_ANSWER.fullmatch(text) is not None


def last_conversation_message(source: dict):
    """The last message that is a real turn (host errors/interrupt markers skipped)."""
    rows = source.get("messages") or []
    if _LEGACY_STATE_RULES.get():
        return rows[-1] if rows else None
    return next((row for row in reversed(rows) if not is_host_non_turn(row)), rows[-1] if rows else None)


def project_source_messages(source: dict) -> list[dict]:
    from source_safety import mask_text

    projected = []
    for row in source.get("messages") or []:
        raw = str(row.get("text") or "")
        form_context = row.get('form_reply_context')
        if isinstance(form_context,dict) and form_context.get('schema')=='evolving-profile.native-form-answer.v1':
            body, kind = raw, 'native_structured_user_answer'
        elif raw.lstrip().startswith(f"<{FORM_TAG}>") and not row.get('form_reply_unverified'):
            answers = parse_form_reply(raw)
            if answers:
                body = "；".join(f"问题：{item['question']} 回答：{item['answer']}" for item in answers)
                kind = "structured_user_answer"
            else:
                body, kind = "[结构化表单答复无法解析，需回读原文]", "opaque_structured_reply"
        elif is_host_non_turn(row):
            body, kind = raw, "host_error_not_an_answer"
        else:
            body = raw
            kind = "user_direct" if row.get("role") == "user" else "assistant_report_only"
        if row.get("merge_projection"):
            kind = "source_linked_state_candidate"
        projected.append({"message_id": row.get("evidence_id"), "role": row.get("role"),
                          "at": row.get("at"), "turn_id": row.get("turn_id"),
                          "text": mask_text(body), "provenance_kind": kind})
        if isinstance(form_context,dict) and form_context.get('schema')=='evolving-profile.native-form-answer.v1':
            projected[-1].update(question_context=[mask_text(q) for q in form_context['questions']],
                question_authority='assistant_question_context_not_user_request')
    return projected


def source_turn_inventory(source: dict) -> list[dict]:
    """Order-only navigation, not a semantic answeredness or coverage verdict."""
    turns=[]
    for row in source.get('messages') or []:
        if row.get('role')=='user':
            turns.append({'user_message_id':row['evidence_id'],'following_assistant_candidate_ids':[]})
        elif row.get('role')=='assistant' and turns:
            turns[-1]['following_assistant_candidate_ids'].append(row['evidence_id'])
    return turns


def correction_review_hints(source: dict, limit: int = 12) -> list[dict]:
    """Focus model attention without treating keyword matches as corrections."""
    from source_safety import mask_text

    hints = []
    for row in source.get("messages") or []:
        text = str(row.get("text") or "")
        if row.get("role") != "user" or text.lstrip().startswith(f"<{FORM_TAG}>"):
            continue
        matches = list(CORRECTION_HINT.finditer(text))
        if not matches:
            continue
        last = matches[-1]
        excerpt = " ".join(text[max(0, last.start() - 80):last.end() + 120].split())
        hints.append({"message_id": row.get("evidence_id"), "excerpt": mask_text(excerpt),
                      "evidence_role": "review_hint_not_verified_claim"})
    return hints[-max(1, min(200, int(limit))):]


def _claim(value: object, source_by_id: dict, allowed_role: str, maximum=None) -> dict:
    if not isinstance(value, dict) or set(value) != {"text", "message_ids"}:
        raise ValueError("scenario_state_invalid")
    text = value.get("text")
    ids = value.get("message_ids")
    if (not isinstance(text,str) or not text.strip() or len(text)>(maximum or STATE_LIMITS['text_max_chars_per_claim'])
            or not isinstance(ids,list) or not STATE_LIMITS['message_ids_min_per_claim']<=len(ids)<=STATE_LIMITS['message_ids_max_per_claim']):
        raise ValueError("scenario_state_invalid")
    if any(not isinstance(mid, str) or mid not in source_by_id for mid in ids) or len(set(ids)) != len(ids):
        raise ValueError("scenario_evidence_id_invalid")
    if any(source_by_id[mid]["role"] != allowed_role for mid in ids):
        raise ValueError("scenario_state_role_invalid")
    return {"text": " ".join(text.split()), "message_ids": ids}


def _list_claims(value: object, source_by_id: dict, role: str, maximum=None) -> list[dict]:
    if not isinstance(value, list) or len(value) > STATE_LIMITS['claims_max_per_array']:
        raise ValueError("scenario_state_invalid")
    return [_claim(item, source_by_id, role,maximum) for item in value]


def state_partition_source(source, messages, revision):
    """Keep original earlier-user context across transport-only episode splits.

    This host-only reference never becomes an additional claim citation or a
    model verdict; bundle revalidation reconstructs it from the full source.
    """
    return {**source,'messages':messages,'source_revision':revision,
            '_scenario_parent_source':source.get('_scenario_parent_source') or source}


def source_correction_supported(source, mid, clause):
    """Narrow direct revision declarations or an exact earlier-user conflict.

    Negation words alone stay review hints. Uncertain cases preserve the
    provider category rather than manufacturing mandatory correction identity.
    """
    original=source.get('_scenario_parent_source') or source
    rows=original.get('messages') or []
    current=next((m for m in rows if m.get('evidence_id')==mid and m.get('role')=='user'),None)
    if current is None or clause not in whole_user_clauses(current['text']):return False
    if current['text'].lstrip().startswith(('>','"',"'",'“','`')):return False
    direct=(r'^(?:(?:请|现在|这里|另外)[，,：:\s]*)?(?:更正[：:]|纠正[：:]|改成|改为|修改为|替换为|撤回)',
            r'^(?:correction\s*:|replace\s+.+?\s+with\b|change\s+.+?\s+to\b)',
            r'^(?:刚才|之前|前面|上一)[^。！？\n]{0,120}(?:发错|说错|写错|撤回|忽略)')
    if any(re.search(pattern,clause,re.I) for pattern in direct):return True
    prior=[]
    for row in rows:
        if row.get('evidence_id')==mid:break
        if row.get('role')=='user' and not row['text'].lstrip().startswith(('>','"',"'",'“','`')):
            prior.extend(c.casefold() for c in whole_user_clauses(row['text']))
    negation=re.match(r'^(?:不要|别再|不再|不用|别)(?:把|再)?\s*([^。；，,！？!?]+)',clause)
    if negation:
        positive=negation.group(1).rstrip('了 ').casefold()
    else:
        negation=re.match(r"^(?:do not|don't|no longer)\s+(.+?)(?:[.;!?]|$)",clause,re.I)
        positive=re.sub(r'\s+anymore$','',negation.group(1),flags=re.I).casefold() if negation else ''
    if len(positive)<4:return False
    for previous in prior:
        for match in re.finditer(re.escape(positive),previous):
            prefix=previous[:match.start()]
            suffix=previous[match.end():]
            # An occurrence inside an earlier prohibition, question, quoted
            # example or conditional is not a positive instruction witness.
            if (re.fullmatch(r'\s*[。.!；;]?\s*',suffix) and
                (re.fullmatch(r'\s*(?:(?:请|先|现在|就|要|需要|必须|将|把|用|使用)[\s，,]*)*',prefix)
                 or re.fullmatch(r'\s*(?:(?:please|first|now|you should|you must|we will|we need to)\s+)*',prefix,re.I))):
                return True
    return False


def _normalize_correction_categories(state: dict, source: dict) -> None:
    """Move only source-demonstrated revisions; preserve initial constraints."""
    source_by_id={m['evidence_id']:m for m in source['messages']}
    constraints = state.get("constraints") or []
    corrections = state.get("corrections") or []
    existing = {(item.get("text"), tuple(item.get("message_ids") or []))
                for item in corrections if isinstance(item, dict)}
    retained = []
    for claim in constraints:
        if not isinstance(claim, dict):
            retained.append(claim)
            continue
        text = str(claim.get("text") or "")
        ids = claim.get("message_ids") or []
        is_explicit = bool(ids) and any(source_correction_supported(source,mid,text) for mid in ids)
        is_user_clause = any(
            source_by_id.get(mid, {}).get("role") == "user"
            and text in whole_user_clauses(source_by_id[mid].get("text", ""))
            for mid in ids
        )
        key = (text, tuple(ids))
        if is_explicit and is_user_clause and key not in existing:
            if len(corrections) >= STATE_LIMITS['claims_max_per_array']:
                retained.append(claim)
                continue
            corrections.append(claim)
            existing.add(key)
        else:
            retained.append(claim)
    state["constraints"] = retained
    state["corrections"] = corrections


def _ensure_explicit_corrections(state: dict, source: dict) -> None:
    """Ensure every eligible, source-visible correction has a state field.

    A model may omit a later correction while still producing a structurally
    valid state.  The omission is unsafe for the coverage contract, so add the
    exact whole user clause as a source-linked correction.  This never invents
    wording and remains bounded by the existing claim/cardinality limits.
    """
    corrections = state.get("corrections") or []
    existing = {(item.get("text"), tuple(item.get("message_ids") or []))
                for item in corrections if isinstance(item, dict)}
    maximum = STATE_LIMITS.get("verbatim_text_max_chars_per_claim", STATE_LIMITS["text_max_chars_per_claim"])
    for message in source.get("messages") or []:
        if message.get("role") != "user":
            continue
        mid = message.get("evidence_id")
        for clause in whole_user_clauses(message.get("text", "")):
            if len(clause) > maximum or not source_correction_supported(source,mid,clause):
                continue
            key = (clause, (mid,))
            if key in existing or any(mid in item['message_ids'] and clause in item['text'] for item in corrections):
                continue
            if len(corrections) >= STATE_LIMITS["claims_max_per_array"]:
                return
            corrections.append({"text": clause, "message_ids": [mid]})
            existing.add(key)
    state["corrections"] = corrections


def _render_tiers_legacy(state: dict) -> dict:
    """Rendering for drafts made before CURRENT_STATE_RULES; kept byte-identical."""
    compact_lines = [f"对象：{state['subject']['text']}", f"任务：{state['goal']['text']}",
                     f"当前阶段：{PHASE_LABELS[state['phase']]}"]
    standard_lines = list(compact_lines)
    if state["phase"] == "assistant_reported" and state["assistant_reports"]:
        report=state["assistant_reports"][-1]["text"]
        excerpt=report if len(report)<=80 else report[:80]+"…"
        compact_lines.append("最近进展（助手报告，未独立核验）："+excerpt)
    if state["unresolved"]:
        compact_lines.append("待核：" + state["unresolved"][0]["text"])
        standard_lines.append("待核：" + state["unresolved"][0]["text"])
    compact = "\n".join(compact_lines)
    for title, field in (("关键约束", "constraints"), ("后续纠正", "corrections")):
        standard_lines.extend(f"{title}：{item['text']}" for item in state[field][:3])
    if state["assistant_reports"]:
        standard_lines.append("助手报告（未独立核验）：" + state["assistant_reports"][-1]["text"])
    if len(state["unresolved"]) > 1:
        standard_lines.extend("其他待核：" + item["text"] for item in state["unresolved"][1:3])
    # Navigation may select fewer whole fields than full. Never truncate a
    # condition or reject a valid full state merely because its first three
    # long verbatim conditions cannot also fit the cheaper standard tier.
    selected=[]
    for line in standard_lines:
        candidate='\n'.join([*selected,line])
        _, receipt=bounded_summary(candidate,'session','standard')
        if not receipt['truncated'] and len(candidate)<=BUDGETS['session']['standard']['max_chars']:
            selected.append(line)
    standard = "\n".join(selected)
    full_lines = [f"对象：{state['subject']['text']} [来源:{','.join(state['subject']['message_ids'])}]",
                  f"任务：{state['goal']['text']} [来源:{','.join(state['goal']['message_ids'])}]",
                  f"当前阶段：{PHASE_LABELS[state['phase']]}"]
    for title, field in (("约束", "constraints"), ("纠正", "corrections"),
                         ("助手报告（未独立核验）", "assistant_reports"), ("未决", "unresolved")):
        for item in state[field]:
            full_lines.append(f"{title}：{item['text']} [来源:{','.join(item['message_ids'])}]")
    return {"compact": compact, "standard": standard, "full": "\n".join(full_lines)}



def _compact_fits(lines):
    text="\n".join(lines)
    return len(text)<=BUDGETS['session']['compact']['max_chars'] and not bounded_summary(text,'session','compact')[1]['truncated']


def _compact_open_line(lines,line):
    """Compact is a navigation tier: cut the open request at a marked ellipsis; full keeps it verbatim."""
    for end in range(len(line)-1,len("待核："),-1):
        trial=line[:end]+"…"
        if _compact_fits([*lines,trial]):return trial
    return "待核：见完整层"


def _render_tiers(state: dict) -> dict:
    if _LEGACY_STATE_RULES.get():
        return _render_tiers_legacy(state)
    compact_lines = [f"对象：{state['subject']['text']}", f"任务：{state['goal']['text']}",
                     f"当前阶段：{PHASE_LABELS[state['phase']]}"]
    standard_lines = list(compact_lines)
    reports=state["assistant_reports"]
    # Reports taken from the same answer as the latest one are one turn, not a history:
    # labelling some of them "此前" implied answers that never happened (2026-12-08b).
    latest_ids=set(reports[-1]["message_ids"]) if reports else set()
    latest=[r for r in reports if latest_ids & set(r["message_ids"])]
    earlier=[r for r in reports if not latest_ids & set(r["message_ids"])]
    if reports:
        # The latest answer in full when the compact budget allows it: an 80-char cut,
        # or only one of several reports from that answer, hid the actual result
        # ("最终视频已交付", "测试图生成成功") and reviewers rejected the compact tier.
        # Shown whatever the phase: a later user request does not undo what was reported.
        label="最近进展（助手报告，未独立核验）："
        # The open-request line below is part of the same compact budget: fit the progress
        # line against it, not before it (2026-12-09: 7 Sessions failed at 502-515 chars).
        tail=["待核：" + state["unresolved"][0]["text"]] if state["unresolved"] else []
        fitted=None
        candidates=[label+"；".join(r["text"] for r in latest[:count]) for count in range(len(latest),0,-1)]
        if state["phase"] == "assistant_reported":
            report=reports[-1]["text"]
            candidates.append(label+(report if len(report)<=80 else report[:80]+"…"))
        for line in candidates:
            if _compact_fits([*compact_lines,line,*tail]):
                fitted=line;break
        if fitted is not None:
            compact_lines.append(fitted)
    if state["unresolved"]:
        open_line="待核：" + state["unresolved"][0]["text"]
        compact_lines.append(open_line if _compact_fits([*compact_lines,open_line])
                             else _compact_open_line(compact_lines,open_line))
        standard_lines.append("待核：" + state["unresolved"][0]["text"])
    compact = "\n".join(compact_lines)
    for title, field in (("关键约束", "constraints"), ("后续纠正", "corrections")):
        standard_lines.extend(f"{title}：{item['text']}" for item in state[field][:3])
    if reports:
        # The latest answer first, then up to two earlier answers; the budget loop keeps whole lines.
        standard_lines.extend("最近助手报告（未独立核验）：" + item["text"] for item in latest)
        standard_lines.extend("此前助手报告（未独立核验）：" + item["text"] for item in reversed(earlier[-2:]))
    if len(state["unresolved"]) > 1:
        standard_lines.extend("其他待核：" + item["text"] for item in state["unresolved"][1:3])
    # Navigation may select fewer whole fields than full. Never truncate a
    # condition or reject a valid full state merely because its first three
    # long verbatim conditions cannot also fit the cheaper standard tier.
    selected=[]
    for line in standard_lines:
        candidate='\n'.join([*selected,line])
        _, receipt=bounded_summary(candidate,'session','standard')
        if not receipt['truncated'] and len(candidate)<=BUDGETS['session']['standard']['max_chars']:
            selected.append(line)
    standard = "\n".join(selected)
    full_lines = [f"对象：{state['subject']['text']} [来源:{','.join(state['subject']['message_ids'])}]",
                  f"任务：{state['goal']['text']} [来源:{','.join(state['goal']['message_ids'])}]",
                  f"当前阶段：{PHASE_LABELS[state['phase']]}"]
    for title, field in (("约束", "constraints"), ("纠正", "corrections"),
                         ("助手报告（未独立核验）", "assistant_reports"), ("未决", "unresolved")):
        for item in state[field]:
            full_lines.append(f"{title}：{item['text']} [来源:{','.join(item['message_ids'])}]")
    return {"compact": compact, "standard": standard, "full": "\n".join(full_lines)}


def validate_state_draft(source: dict, state: dict, *, model: str, user_claim_protocol=None,
                         state_rules=CURRENT_STATE_RULES) -> dict:
    """New drafts use CURRENT_STATE_RULES; pass state_rules=None to rebuild a stored older draft."""
    if state_rules not in {None, CURRENT_STATE_RULES}:
        raise ValueError("scenario_state_invalid")
    token = _LEGACY_STATE_RULES.set(state_rules is None)
    try:
        draft = _validate_state_draft(source, state, model=model, user_claim_protocol=user_claim_protocol)
    finally:
        _LEGACY_STATE_RULES.reset(token)
    return {**draft, "state_rules": state_rules} if state_rules is not None else draft


def _validate_state_draft(source: dict, state: dict, *, model: str, user_claim_protocol=None) -> dict:
    if source.get("status") != "complete" or not source.get("messages") or not source.get("source_revision"):
        raise ValueError("scenario_source_incomplete")
    source_by_id = {row["evidence_id"]: row for row in source["messages"]}
    # Validate provider containers before any categorisation reads them. Keep
    # rejected provider evidence intact for diagnostics and bounded repairs.
    _check_state_contract(state)
    state = copy.deepcopy(state)
    if not _LEGACY_STATE_RULES.get():
        # A transport error or interrupt marker is not something the assistant said:
        # never let a report cite it (2026-12-08b: a 524 body and a usage-limit notice
        # were filed as assistant reports). Only citations are dropped; no text is made.
        host = {row["evidence_id"] for row in source["messages"] if is_host_non_turn(row)}
        if host and isinstance(state.get("assistant_reports"), list):
            kept = []
            for claim in state["assistant_reports"]:
                if isinstance(claim, dict) and isinstance(claim.get("message_ids"), list):
                    ids = [mid for mid in claim["message_ids"] if mid not in host]
                    if not ids:
                        continue
                    claim = {**claim, "message_ids": ids}
                kept.append(claim)
            state["assistant_reports"] = kept
    # Normalize a narrow provider categorisation error before the structural
    # contract check; no text is generated, widened, or dropped.
    _normalize_correction_categories(state, source)
    # A merge projection contains compressed candidate text, not the original
    # user wording; do not manufacture a new clause from that projection.
    if not source.get("merge_projection"):
        _ensure_explicit_corrections(state, source)
    _check_state_contract(state)
    normalized = {"subject": _claim(state["subject"], source_by_id, STATE_FIELD_ROLES['subject']),
                  "goal": _claim(state["goal"], source_by_id, STATE_FIELD_ROLES['goal'])}
    phase = state.get("phase")
    if phase not in PHASE_LABELS:
        raise ValueError("scenario_state_phase_invalid")
    normalized["phase"] = phase
    for field in ('constraints','corrections','assistant_reports','unresolved'):
        maximum=STATE_LIMITS.get('verbatim_text_max_chars_per_claim',STATE_LIMITS['text_max_chars_per_claim']) if field in {'constraints','corrections'} else None
        normalized[field] = _list_claims(state[field], source_by_id, STATE_FIELD_ROLES[field],maximum)
    if user_claim_protocol not in {None,USER_CLAIM_PROTOCOL}:raise ValueError('scenario_state_invalid')
    if user_claim_protocol==USER_CLAIM_PROTOCOL:
        eligible={m['message_id']:{c['text'] for c in m['clauses'] if c['eligible']} for m in user_clause_catalog(source)}
        for field in ('constraints','corrections'):
            for claim in normalized[field]:
                if not any(claim['text'] in eligible.get(mid,set()) for mid in claim['message_ids']):
                    raise ValueError('scenario_user_claim_not_verbatim')
    positions={row['evidence_id']:i for i,row in enumerate(source['messages'])}
    normalized['assistant_reports'].sort(key=lambda claim:max(positions[mid] for mid in claim['message_ids']))
    last = last_conversation_message(source)
    if last["role"] == "user":
        if phase not in {"requested", "unknown"}:
            raise ValueError("scenario_state_phase_invalid")
    if last["role"] == "user" and parse_form_reply(last["text"]) is None:
        if not any(last["evidence_id"] in item["message_ids"] for item in normalized["unresolved"]):
            raise ValueError("scenario_state_unresolved_final_request")
    if phase == "assistant_reported" and (not normalized["assistant_reports"] or
            not any(last["evidence_id"] in item["message_ids"] for item in normalized["assistant_reports"])):
        raise ValueError("scenario_state_phase_invalid")
    tiers = _render_tiers(normalized)
    summaries = {}
    for tier, text in tiers.items():
        bounded, receipt = bounded_summary(text, "session", tier)
        if not bounded or receipt["truncated"] or len(text) > BUDGETS["session"][tier]["max_chars"]:
            raise ValueError("scenario_summary_budget_or_empty")
        summaries[tier] = bounded
    evidence = [{"statement": item["text"], "message_ids": item["message_ids"], "field": field}
                for field in ("subject", "goal") for item in [normalized[field]]]
    evidence.extend({"statement": item["text"], "message_ids": item["message_ids"], "field": field}
                    for field in ("constraints", "corrections", "assistant_reports", "unresolved")
                    for item in normalized[field])
    unknowns = [item["text"] for item in normalized["unresolved"]]
    if last["role"] == "user" and parse_form_reply(last["text"]) is None:
        unknowns.append("最后一条用户请求后未见助手最终答复。")
    return {**({'state_claim_protocol':user_claim_protocol} if user_claim_protocol is not None else {}),
            "schema": "evolving-profile.scenario-draft.v3", "context_id": "session:" + source["thread_id"],
            "context_type": "session", "status": "source_linked_draft", "review_status": "pending_independent_review",
            "source_check": "message_id_and_role_only_not_semantic_entailment",
            "source": source.get("source"), "source_files": source.get("source_files") or [],
            "source_revision": source["source_revision"], "source_message_count": len(source["messages"]),
            "summary_model": model, "generated_at": datetime.now(timezone.utc).isoformat(),
            "state": normalized, "summaries": summaries, "evidence": evidence, "unknowns": unknowns,
            "evidence_role": "context_navigation_only"}
