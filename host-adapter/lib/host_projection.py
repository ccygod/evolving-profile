"""What a tool call sends to the host Agent, as opposed to what EP records.

A tool result serves two readers. The audit trail needs every receipt, binding
and score; the Agent needs the content and whatever lets it take the next step.
Sending both to the Agent made single results larger than hosts accept (a recall
of eight candidates was 75k characters, 55% of it scoring detail), so the Agent
never saw them inline. The full value is still written to the activity ledger
and the returned-content archive before this projection runs; passing
``verbose: true`` to any tool returns it unprojected.

The rules are tables, not code paths: which top-level keys are audit-only, and
which fields of each kind of listed item the Agent acts on.
"""
from __future__ import annotations

from . import ep_time
import json
import os

try:
    from . import memory_background
except ImportError:  # pragma: no cover
    import memory_background  # type: ignore

# Receipts, identities and scoring internals: recorded by EP, not acted on.
# Deliberately kept: ``plane``/``stage`` (which memory layer a result came from,
# so external or agent-process results are never read as user history),
# ``long_term_model_created`` (a documented read-only promise) and the *state* of
# ``observability_binding`` (whether this call was attributed to the prompt).
AUDIT_ONLY_KEYS = frozenset({
    'tool_call_id', 'occurrence_id', 'host_call_id', 'mcp_request_id', 'invocation_started_at',
    'purpose', 'adapter_version', 'adapter_build_sha256', 'adapter_config_generation',
    'prompt_binding', 'relevance_audit', 'relevance_policy', 'facet_receipts',
    'record_facets', 'adaptive_hint', 'evidence_chain', 'evidence_contract',
    'history_discovery', 'scope_filter', 'source_audit', 'delivery', 'budget', 'decision_policy',
    'strategy', 'discovery_seconds', 'tool_call_count', 'source_state_checked_at',
    'selection_revision', 'selector_version', 'semantic_gate', 'foreground_model_calls',
    'confidence_semantics', 'candidate_policy', 'focus_terms',
    'negative_focus_terms', 'context_source', 'requires_receipt', 'history_receipt_required',
    'bank_detail_read', 'catalog_miss_does_not_prove_bank_absence', 'source_navigation_boundary',
    'raw_discovered_reference_count', 'source_navigation_reference_count', 'source_navigation_returned_count',
})

_MEMORY_FIELDS = ('id', 'type', 'text', 'state', 'occurred_start', 'occurred_end', 'mentioned_at',
                  'document_id', 'authority', 'invalidation_reason',
                  # annotate 档的逐条标注（legacy 档的行没有这些键，投影结果不变）
                  'confidence', 'source_authority', 'time', 'downgrade_reason', 'lifecycle',
                  # 同文折叠（recall_delivery.fold_same_text）：被折叠副本的条数与编号，不给就等于静默丢副本
                  'same_text_count', 'same_text_ids',
                  # 近似重复折叠（pack_dedupe，WP-805）：同理，被折叠的编号必须到得了模型面前
                  'near_dup_count', 'near_dup_ids')
_MEMORY_METADATA_FIELDS = ('source_role', 'statement_kind', 'origin_agent', 'project')
_PREFERENCE_FIELDS = ('id', 'revision', 'content_sha256', 'section_id', 'model_id', 'model_title', 'primary_category',
                      'text', 'content', 'applies_when', 'exceptions', 'effect_on_action', 'use_mode', 'reason')
_CATALOG_FIELDS = ('topic_id', 'id', 'title', 'abstract', 'overview', 'entities', 'time_range', 'source_count',
                   'pending_changes', 'refreshed_at', 'fact_types', 'read_more')
_NAVIGATION_FIELDS = ('memory_id', 'document_id', 'subject', 'relation', 'title')

# Tools whose listed items are projected, and how. Drill-down tools (catalog_read,
# read_source, read_preference_unit, read_research pages of sources) are absent on
# purpose: their job is to return the detail the listing left out.
_MEMORY_TOOLS = frozenset({'recall', 'research', 'user_recall', 'user_research', 'read_research', 'find_sources'})
_PREFERENCE_TOOLS = frozenset({'user_preference', 'get_preference', 'get_task_guidance', 'refresh_runtime_guidance'})
_CATALOG_LIST_TOOLS = frozenset({'catalog_list', 'catalog_search'})
# 过程记忆（Agent 过去怎么做）列表：每条带 30 多个版本号、打分明细和信封副本，
# 8 条记录 4.7 万字里正文只占 1 万。读全文用 read_agent_process_memory，不在这里投影。
_PROCESS_TOOLS = frozenset({'agent_recall', 'agent_research', 'search_agent_process_memory', 'research_agent_process_memory'})
_PROCESS_AUDIT_FIELDS = frozenset({
    'schema_version', 'taxonomy_version', 'dimension_registry_version', 'evaluation_set_version',
    'selection_exposure', 'memory_envelope', 'recall_match_audit', 'relevance_match_signals',
    'environment_fingerprint', 'model_capability_fingerprint', 'readback_boundary', 'readback_tool',
    'created_at', 'scope_status', 'temporal_role', 'truth_status',
})
_PROCESS_READBACK = {'tool': 'read_agent_process_memory',
                     'note': 'pm_* 编号是 Agent 过程记忆，用 read_agent_process_memory 读全文，不要传给用户记忆的 read_source'}

_EMPTY = (None, '', [], {})
CATALOG_OVERVIEW_CHARS = 240


def full_response_requested(verbose: bool = False) -> bool:
    return bool(verbose) or os.environ.get('EVOLVING_PROFILE_MCP_RESPONSE', 'compact').strip().lower() == 'full'


def _pick(row: dict, fields) -> dict:
    return {key: row[key] for key in fields if row.get(key) not in _EMPTY}


def _memory(row):
    if not isinstance(row, dict):
        return row
    item = _pick(row, _MEMORY_FIELDS)
    metadata = row.get('metadata') if isinstance(row.get('metadata'), dict) else {}
    item.update(_pick(metadata, _MEMORY_METADATA_FIELDS))
    about = memory_background.background(row)
    if about:
        item['background'] = about
    relevance = row.get('relevance')
    level = relevance.get('level') if isinstance(relevance, dict) else relevance
    if level not in _EMPTY:
        item['relevance'] = level
    return item


def _preference(row):
    if not isinstance(row, dict):
        return row
    item = _pick(row, _PREFERENCE_FIELDS)
    # user_id names the owner of the whole registry; only narrower scope is news.
    scope = {key: value for key, value in (row.get('scope') or {}).items() if key != 'user_id' and value not in _EMPTY}
    if scope:
        item['scope'] = scope
    reason = row.get('selection_reason')
    if isinstance(reason, dict):
        if reason.get('tier'):
            item['match'] = reason['tier']
        if reason.get('applicability_risks'):
            item['applicability_risks'] = reason['applicability_risks']
    validity = (row.get('preference_audit') or {}).get('validity_kind')
    if validity and validity != 'stable':
        item['validity'] = validity
    return item


def _catalog(row):
    if not isinstance(row, dict):
        return row
    item = _pick(row, _CATALOG_FIELDS)
    # A listing is for choosing where to look; catalog_read returns the whole overview.
    overview = item.get('overview')
    if isinstance(overview, str) and len(overview) > CATALOG_OVERVIEW_CHARS:
        item['overview'] = overview[:CATALOG_OVERVIEW_CHARS].rstrip() + '…'
    if item.get('pending_changes') == 0:
        item.pop('pending_changes')
    coverage = row.get('coverage')
    if isinstance(coverage, dict) and coverage.get('total') is not None:
        item['coverage'] = {key: coverage[key] for key in ('total', 'sampled') if coverage.get(key) is not None}
    review = row.get('review')
    if isinstance(review, dict) and review.get('state'):
        item['review'] = _pick(review, ('state', 'reason'))
    for key in ('children', 'source_locators'):
        if isinstance(row.get(key), list) and row[key]:
            item[key.rstrip('s') + '_count'] = len(row[key])
    return item


def _scenario_followup(value):
    if not isinstance(value, dict):
        return value
    result = _pick(value, ('decision', 'reason'))
    scenarios = [_pick(row, ('scenario_id', 'navigation_title', 'status')) for row in value.get('scenarios') or [] if isinstance(row, dict)]
    if scenarios:
        result['scenarios'] = scenarios
    return result


def _advisories(value: dict, result: dict) -> None:
    """Two audit records double as warnings to the Agent; keep only the warning."""
    scope = value.get('query_scope_audit')
    result.pop('query_scope_audit', None)
    # The query names amounts or splits the user's prompt did not: say which.
    if isinstance(scope, dict) and scope.get('status') == 'review_added_anchors':
        result['query_scope_audit'] = _pick(scope, ('status', 'added_amounts_wan', 'added_budget_splits', 'next_action', 'boundary'))
    review = value.get('jev_review')
    result.pop('jev_review', None)
    answers = review.get('answers') if isinstance(review, dict) else None
    if isinstance(answers, dict) and answers:
        result['jev_review'] = {'status': review.get('status'), 'effect': review.get('effect') or 'advisory',
                                'answers': {key: ({'choice': item.get('choice')} if isinstance(item, dict) else item) for key, item in answers.items()}}


# annotate 档逐条瘦身（M2 第二轮）：逐条重复的字段提到包头说一次。legacy 档的结果没有 delivery_mode=annotate，不受影响。
_ROW_DEFAULT_KEYS = ('confidence', 'source_authority', 'type', 'downgrade_reason', 'project',
                     'source_role', 'statement_kind', 'origin_agent')
_DATE_KEYS = ('mentioned_at', 'occurred_start', 'occurred_end')


def _slim_annotate_rows(rows: list) -> dict:
    """就地瘦身 annotate 档的候选行，返回要放进包头的说明。"""
    rows = [row for row in rows if isinstance(row, dict)]
    header = {}
    if not rows:
        return header
    defaults = {}
    for key in _ROW_DEFAULT_KEYS:
        values = [json.dumps(row.get(key), ensure_ascii=False, sort_keys=True) for row in rows if row.get(key) not in _EMPTY]
        if len(values) < 2:
            continue
        common, count = max(((v, values.count(v)) for v in set(values)), key=lambda t: (t[1], t[0]))
        # 只有过半的行取同一个值才提到包头；否则没有该字段的行要补 null，反而更长
        if count < 2 or count * 2 <= len(rows):
            continue
        defaults[key] = json.loads(common)
        for row in rows:
            if row.get(key) not in _EMPTY and json.dumps(row.get(key), ensure_ascii=False, sort_keys=True) == common:
                row.pop(key)
            elif row.get(key) in _EMPTY:
                row[key] = None  # 明确"没有这个字段"，不套用默认值
    if defaults:
        header['row_defaults'] = defaults
    docs = {}
    for row in rows:
        if row.get('document_id'):
            docs.setdefault(str(row['document_id']), []).append(row)
    aliases = {}
    for doc_id, members in docs.items():
        if len(members) > 1:
            alias = 'd' + str(len(aliases) + 1)
            aliases[alias] = doc_id
            for row in members:
                row['doc'] = alias
        for row in members:
            row.pop('document_id', None)
    if aliases:
        header['documents'] = aliases
    # 项目名同理：多条共用的换成短别名（p1、p2…），全名在包头 projects 里
    names = {}
    for row in rows:
        if isinstance(row.get('project'), str) and len(row['project']) > 4:
            names.setdefault(row['project'], []).append(row)
    projects = {}
    for name, members in names.items():
        if len(members) > 1:
            alias = 'p' + str(len(projects) + 1)
            projects[alias] = name
            for row in members:
                row['project'] = alias
    if projects:
        header['projects'] = projects
    for row in rows:
        for key in _DATE_KEYS:
            if isinstance(row.get(key), str) and len(row[key]) > 10:
                row[key] = ep_time.day_of(row[key]) or row[key][:10]
    header['row_format'] = ('未写出的字段取 row_defaults 里的值，写成 null 表示该条没有此字段；doc 相同的条目出自同一文档'
                            '（documents 给出文档 id），没有 doc 的条目各自来自不同文档；project 写成 p1 这类别名时全名见 projects；时间只保留日期。'
                            'text 以“…”结尾的是摘句，需要全文时用 read_source(memory_id)。')
    return header


def _process_record(row):
    if not isinstance(row, dict):
        return row
    item = {key: value for key, value in row.items() if key not in _PROCESS_AUDIT_FIELDS and value not in _EMPTY}
    integrity = row.get('source_integrity')
    if isinstance(integrity, dict):
        item['source_integrity'] = integrity.get('status')
    context = row.get('primary_context')
    if isinstance(context, dict):
        item['primary_context'] = _pick(context, ('project', 'session_id'))
    return item


def project(tool: str, value):
    """The Agent-facing form of one tool result. Non-dict values pass through."""
    if not isinstance(value, dict):
        return value
    result = {key: item for key, item in value.items() if key not in AUDIT_ONLY_KEYS and item not in _EMPTY}
    _advisories(value, result)
    binding = value.get('observability_binding')
    if isinstance(binding, dict) and binding.get('state'):
        result['observability_binding'] = {'state': binding['state']}
    if tool in _MEMORY_TOOLS:
        if isinstance(result.get('memories'), list):
            result['memories'] = [_memory(row) for row in result['memories']]
            result.pop('delivery_compact_rows', None)
            judged = result.pop('delivery_judged', False)
            low = [row for row in result['memories'] if judged and row.get('confidence') == 'low']
            if value.get('delivery_mode') == 'annotate' and value.get('delivery_compact_rows'):
                header = _slim_annotate_rows([row for row in result['memories'] if not any(row is other for other in low)])
                for row in low:
                    # 关系不大的只留编号、日期和短句；其余字段按编号回读时都在
                    for key in set(row) - {'id', 'text', 'mentioned_at', 'confidence'}:
                        row.pop(key)
                    if isinstance(row.get('mentioned_at'), str):
                        row['mentioned_at'] = ep_time.day_of(row['mentioned_at']) or row['mentioned_at'][:10]
                if low and header:
                    header['row_format'] += 'confidence 为 low 的只有编号、日期和短句，不套用 row_defaults。'
                summary = result.get('confidence_summary')
                if isinstance(summary, dict) and header:
                    result['confidence_summary'] = {**summary, **header}
                elif header:
                    result['row_format'] = header
        if isinstance(result.get('source_navigation'), list):
            result['source_navigation'] = [_pick(row, _NAVIGATION_FIELDS) if isinstance(row, dict) else row
                                           for row in result['source_navigation']]
        if 'scenario_followup' in result:
            result['scenario_followup'] = _scenario_followup(result['scenario_followup'])
        if (value.get('guidance_view') or {}).get('status') == 'view_unavailable':
            result.pop('guidance_view', None)
    elif tool in _PREFERENCE_TOOLS:
        for key in ('stable_profile', 'included', 'model_sections', 'already_loaded_valid'):
            if isinstance(result.get(key), list):
                result[key] = [_preference(row) for row in result[key]]
        # Same rows as ``included`` under a second name.
        result.pop('preference_candidates', None)
        receipt = value.get('delivery_receipt')
        if isinstance(receipt, dict):
            # The host-side receipt check reads exactly these three fields.
            result['delivery_receipt'] = _pick(receipt, ('occurrence_id', 'record_ids', 'content_sha256'))
    elif tool in _CATALOG_LIST_TOOLS:
        if isinstance(result.get('items'), list):
            result['items'] = [_catalog(row) for row in result['items']]
    elif tool in _PROCESS_TOOLS:
        for key in ('records', 'results'):
            if isinstance(result.get(key), list):
                result[key] = [_process_record(row) for row in result[key]]
                result['readback'] = _PROCESS_READBACK
        if isinstance(result.get('workspace'), dict):
            result['workspace'] = _pick(result['workspace'], ('workspace_id', 'candidate_count', 'selected_count'))
        gate = result.get('research_gate')
        if isinstance(gate, dict):
            result['research_gate'] = _pick(gate, ('status', 'needs_research', 'recommended_tool', 'reasons'))
        followup = result.get('scenario_followup')
        if isinstance(followup, dict):
            slim = _scenario_followup(followup)
            contexts = [_pick(row, ('session_id', 'process_memory_ids')) for row in followup.get('unresolved_contexts') or [] if isinstance(row, dict)]
            if contexts:
                slim['unresolved_contexts'] = contexts
            result['scenario_followup'] = slim
    elif tool == 'memory_check':
        if isinstance(result.get('catalog_hints'), list):
            result['catalog_hints'] = [_pick(row, ('topic_id', 'title', 'time_range', 'source_count')) if isinstance(row, dict) else row
                                       for row in result['catalog_hints']]
        result.pop('catalog_probe', None)
    return result


def compact_result(tool: str, result, *, verbose: bool = False) -> bool:
    """Project the text blocks of an MCP tool result in place. Returns whether anything changed.

    Error results and non-JSON text are left alone: a failure should arrive whole.
    """
    if full_response_requested(verbose) or not isinstance(result, dict) or result.get('isError'):
        return False
    changed = False
    for block in result.get('content') or []:
        if not isinstance(block, dict) or block.get('type') != 'text':
            continue
        try:
            value = json.loads(block.get('text') or '')
        except (ValueError, TypeError):
            continue
        if isinstance(value, dict):
            block['text'] = json.dumps(project(tool, value), ensure_ascii=False, separators=(',', ':'))
            changed = True
    return changed
