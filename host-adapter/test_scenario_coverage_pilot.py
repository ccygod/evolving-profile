"""2026-12-08 pilot: coverage by construction. Clause punctuation, host errors that are not
answers, fuller report rendering, rule versioning for stored drafts, and the gap ledger."""
import copy
import io
import json
import uuid

import pytest

from lib.context_incremental import read_session_source
from lib.scenario_coverage_ledger import episode_gaps, fill_coverage_gaps
from lib.scenario_episodes import partition_source, validate_episode_bundle
from lib.scenario_model import validate_session_draft
from lib.scenario_state_v3 import (CURRENT_STATE_RULES, is_host_non_turn, state_partition_source,
                                   user_clause_catalog, validate_state_draft, whole_user_clauses)

CONFIG = {'base_url': 'https://fixture.invalid', 'api_key': 'test', 'model': 'fixture'}


def make_source(tmp_path, turns):
    sid = str(uuid.uuid4()); root = tmp_path / 'sessions'; root.mkdir()
    rows = [{'type': 'session_meta', 'payload': {'id': sid, 'cwd': '/project'}}]
    for i, (role, text) in enumerate(turns):
        rows.append({'type': 'response_item', 'timestamp': f'2026-10-01T00:{i:02d}:00Z',
                     'payload': {'type': 'message', 'role': role, 'phase': 'final_answer',
                                 'content': [{'type': 'input_text' if role == 'user' else 'output_text', 'text': text}]}})
    (root / f'rollout-test-{sid}.jsonl').write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n')
    return read_session_source(sid, root, max_chars=60000)


def one_episode_bundle(source, state, **draft_kwargs):
    part = partition_source(source, [])[0]
    sub = state_partition_source(source, part['_messages'], part['source_revision'])
    draft = validate_state_draft(sub, state, model='fake-generator', **draft_kwargs)
    users = [m['evidence_id'] for m in source['messages'] if m['role'] == 'user']
    episode = {**{k: v for k, v in part.items() if k != '_messages'}, 'draft': draft,
               'title': draft['state']['subject']['text'][:120], 'title_authority': 'navigation_label_not_verified_fact'}
    return validate_episode_bundle(source, {
        'schema': 'evolving-profile.scenario-episode-bundle.v1', 'status': 'source_linked_episode_draft',
        'thread_id': source['thread_id'], 'parent_source_revision': source['source_revision'], 'chunk_count': 1,
        'boundary_decisions': [{'message_id': u, 'decision': 'same_episode', 'method': 'model_boundary_review'} for u in users[1:]],
        'unresolved_boundary_ids': [], 'episodes': [episode]})


def fake_model(answers, seen=None):
    """Return the queued JSON answers in order, one per request."""
    queue = list(answers)

    def opener(request, **_):
        if seen is not None:
            seen.append(json.loads(request.data)['messages'][0]['content'])
        content = json.dumps(queue.pop(0), ensure_ascii=False)
        return io.BytesIO(json.dumps({'choices': [{'finish_reason': 'stop', 'message': {'content': content}}]}).encode())
    return opener


# P1a ----------------------------------------------------------------------------------

def test_a_run_of_closing_marks_stays_in_its_clause():
    clauses = whole_user_clauses('全都提取！录音音频转文字的连接我不是都发你了吗！！')
    assert '录音音频转文字的连接我不是都发你了吗！！' in clauses
    assert '录音音频转文字的连接我不是都发你了吗！' not in clauses
    assert '真的吗？！' in whole_user_clauses('真的吗？！好的。')


# P1b ----------------------------------------------------------------------------------

@pytest.mark.parametrize('text', ['Request timed out', 'No response requested.', '[Request interrupted by user]',
                                  'API Error: Request rejected (429) · 当前上游模型限流，请稍后重试。 (request id: x)'])
def test_host_errors_and_interrupt_markers_are_not_turns(text):
    assert is_host_non_turn({'role': 'assistant', 'text': text})


def test_real_answers_mentioning_errors_are_still_turns():
    assert not is_host_non_turn({'role': 'assistant', 'text': '我查了一下，API Error 的原因是密钥过期，已经换好了。下一步是重跑测试。' * 30})
    assert not is_host_non_turn({'role': 'assistant', 'text': '请求超时了，我稍后再试'})


def test_a_request_answered_only_by_a_timeout_is_still_requested(tmp_path):
    source = make_source(tmp_path, [('user', '修改实验台示意图'), ('assistant', 'Request timed out')])
    sid = source['messages']
    base = {'subject': {'text': '实验台示意图', 'message_ids': [sid[0]['evidence_id']]},
            'goal': {'text': '修改实验台示意图', 'message_ids': [sid[0]['evidence_id']]},
            'constraints': [], 'corrections': [], 'assistant_reports': [],
            'unresolved': [{'text': '修改实验台示意图', 'message_ids': [sid[0]['evidence_id']]}]}
    draft = validate_state_draft(source, {**base, 'phase': 'requested'}, model='t')
    assert '最后一条用户请求后未见助手最终答复。' in draft['unknowns']
    with pytest.raises(ValueError):
        validate_state_draft(source, {**base, 'phase': 'assistant_reported', 'unresolved': [],
                                      'assistant_reports': [{'text': 'Request timed out', 'message_ids': [sid[1]['evidence_id']]}]},
                             model='t')


# Rule versioning ------------------------------------------------------------------------

def test_new_drafts_carry_the_rules_and_old_drafts_rebuild_with_the_old_ones(tmp_path):
    source = make_source(tmp_path, [('user', '做视频'), ('assistant', '最终视频已交付，含中文旁白和字幕'), ('user', '再改一下音量')])
    ids = [m['evidence_id'] for m in source['messages']]
    state = {'subject': {'text': '视频', 'message_ids': [ids[0]]}, 'goal': {'text': '再改一下音量', 'message_ids': [ids[2]]},
             'phase': 'requested', 'constraints': [], 'corrections': [],
             'assistant_reports': [{'text': '最终视频已交付，含中文旁白和字幕', 'message_ids': [ids[1]]}],
             'unresolved': [{'text': '再改一下音量', 'message_ids': [ids[2]]}]}
    new = validate_state_draft(source, state, model='t')
    old = validate_state_draft(source, state, model='t', state_rules=None)
    assert new['state_rules'] == CURRENT_STATE_RULES and 'state_rules' not in old
    assert '最终视频已交付' in new['summaries']['compact'] and '最终视频已交付' not in old['summaries']['compact']
    # Each stored form revalidates under its own rules.
    validate_session_draft(source, new, model='t')
    validate_session_draft(source, old, model='t')
    with pytest.raises(ValueError):
        validate_session_draft(source, {**old, 'summaries': new['summaries']}, model='t')
    with pytest.raises(ValueError):
        validate_state_draft(source, state, model='t', state_rules='scenario-state-rules.unknown')


# P2 -----------------------------------------------------------------------------------

TURNS = [('user', '帮我把 todo 服务接进 Desktop'), ('assistant', '可以，需要你的配置'),
         ('user', '地址是 127.0.0.1:43822/mcp。环境变量是 TODO_TOKEN！！'), ('user', '好的'),
         ('assistant', '已注册，测试调用返回 3 条待办')]


def gap_bundle(tmp_path):
    source = make_source(tmp_path, TURNS)
    ids = [m['evidence_id'] for m in source['messages']]
    state = {'subject': {'text': 'todo 服务接入', 'message_ids': [ids[0]]},
             'goal': {'text': '把 todo 服务接进 Desktop', 'message_ids': [ids[0]]},
             'phase': 'unknown', 'constraints': [], 'corrections': [],
             'assistant_reports': [{'text': '助手请用户提供配置', 'message_ids': [ids[1]]}], 'unresolved': []}
    return source, ids, one_episode_bundle(source, state)


def test_the_ledger_finds_unsourced_user_messages_and_the_unrecorded_last_answer(tmp_path):
    source, ids, bundle = gap_bundle(tmp_path)
    part = partition_source(source, [])[0]
    sub = state_partition_source(source, part['_messages'], part['source_revision'])
    gaps = [(m['evidence_id'], kind) for m, kind in episode_gaps(sub, bundle['episodes'][0]['draft'])]
    assert gaps == [(ids[2], 'user'), (ids[4], 'assistant')]  # ids[3] "好的" is a bare acknowledgement


def test_gaps_are_filled_from_one_message_each_with_verbatim_clauses(tmp_path):
    source, ids, bundle = gap_bundle(tmp_path)
    clauses = next(r['clauses'] for r in user_clause_catalog(source) if r['message_id'] == ids[2])
    pick = [c['clause_index'] for c in clauses if c['text'] in ('地址是 127.0.0.1:43822/mcp。', '环境变量是 TODO_TOKEN！！')]
    assert len(pick) == 2
    seen = []
    opener = fake_model([{'constraints': pick, 'corrections': [], 'goal_related': False, 'unresolved': None},
                         {'report': '助手自述已注册 todo 服务，测试调用返回 3 条待办'}], seen)
    filled, receipt = fill_coverage_gaps(source, bundle, **CONFIG, opener=opener)
    state = filled['episodes'][0]['draft']['state']
    assert [c['text'] for c in state['constraints']] == ['地址是 127.0.0.1:43822/mcp。', '环境变量是 TODO_TOKEN！！']
    assert all(c['message_ids'] == [ids[2]] for c in state['constraints'])
    assert state['assistant_reports'][-1]['message_ids'] == [ids[4]]
    assert [g['result'] for g in receipt['gaps']] == ['filled', 'filled'] and receipt['model_calls'] == 2
    assert filled['coverage_fill']['schema'] == 'evolving-profile.coverage-fill.v1'
    assert filled['episodes'][0]['draft']['state_rules'] == CURRENT_STATE_RULES
    validate_episode_bundle(source, filled)
    # Each call saw only its own message and the one before it.
    assert '帮我把 todo 服务接进 Desktop' not in seen[0] and '可以，需要你的配置' in seen[0]
    assert '已注册，测试调用返回 3 条待办' in seen[1]


def test_invented_indexes_and_empty_answers_change_nothing(tmp_path):
    source, ids, bundle = gap_bundle(tmp_path)
    opener = fake_model([{'constraints': [999, 'x'], 'corrections': [], 'goal_related': False, 'unresolved': None},
                         {'report': ''}])
    result, receipt = fill_coverage_gaps(source, bundle, **CONFIG, opener=opener)
    assert result is bundle
    assert [g['result'] for g in receipt['gaps']] == ['model_found_nothing', 'model_response_invalid']


def test_messages_already_asked_are_not_asked_again(tmp_path):
    source, ids, bundle = gap_bundle(tmp_path)
    result, receipt = fill_coverage_gaps(source, bundle, **CONFIG, opener=fake_model([]),
                                         skip_message_ids={ids[2], ids[4]})
    assert result is bundle and receipt['gaps'] == [] and receipt['model_calls'] == 0


def test_a_network_failure_keeps_the_original_draft(tmp_path):
    source, ids, bundle = gap_bundle(tmp_path)

    def broken(request, **_):
        raise OSError('down')
    result, receipt = fill_coverage_gaps(source, bundle, **CONFIG, opener=broken)
    assert result is bundle and {g['result'] for g in receipt['gaps']} == {'model_call_failed'}


def test_an_invalid_bundle_is_left_to_the_later_stages(tmp_path):
    source, ids, bundle = gap_bundle(tmp_path)
    broken = {**copy.deepcopy(bundle), 'status': 'something_else'}
    result, receipt = fill_coverage_gaps(source, broken, **CONFIG, opener=fake_model([]))
    assert result is broken and receipt['skipped'] == 'bundle_not_valid'


# 2026-12-08b fixes -----------------------------------------------------------------------

@pytest.mark.parametrize('text', [
    "You've hit your 5-hour limit · resets 12:30pm (America/Los_Angeles)",
    'API Error: 524 {"type":"https://developers.cloudflare.com/support/troubleshooting/http-status-codes/cloudflare-5xx-errors/error-524/",'
    + '"title":"Error 524: A timeout occurred","detail":"' + 'x' * 900 + '"}'])
def test_usage_limits_and_long_provider_errors_are_not_turns(text):
    assert is_host_non_turn({'role': 'assistant', 'text': text})


def test_a_report_never_cites_a_host_error(tmp_path):
    source = make_source(tmp_path, [('user', '跑一下迁移'), ('assistant', '迁移完成，3 张表已建好'),
                                    ('user', '再跑校验'), ('assistant', "You've hit your 5-hour limit · resets 12:30pm")])
    ids = [m['evidence_id'] for m in source['messages']]
    state = {'subject': {'text': '迁移', 'message_ids': [ids[0]]}, 'goal': {'text': '再跑校验', 'message_ids': [ids[2]]},
             'phase': 'requested', 'constraints': [], 'corrections': [],
             'assistant_reports': [{'text': '迁移完成，3 张表已建好', 'message_ids': [ids[1]]},
                                   {'text': '额度用完', 'message_ids': [ids[3]]}],
             'unresolved': [{'text': '再跑校验', 'message_ids': [ids[2]]}]}
    draft = validate_state_draft(source, state, model='t')
    assert [r['message_ids'] for r in draft['state']['assistant_reports']] == [[ids[1]]]
    assert '额度用完' not in draft['summaries']['full']


def test_reports_from_one_answer_are_all_latest_and_all_reach_compact(tmp_path):
    source = make_source(tmp_path, [('user', '修 NUL 问题'), ('assistant', '已完成 NUL 清洗；INDEX 改为待评审；统计属性待评审')])
    ids = [m['evidence_id'] for m in source['messages']]
    state = {'subject': {'text': 'NUL 问题', 'message_ids': [ids[0]]}, 'goal': {'text': '修 NUL 问题', 'message_ids': [ids[0]]},
             'phase': 'assistant_reported', 'constraints': [], 'corrections': [],
             'assistant_reports': [{'text': '已完成 NUL 清洗', 'message_ids': [ids[1]]},
                                   {'text': 'INDEX 改为待评审', 'message_ids': [ids[1]]},
                                   {'text': '统计属性待评审', 'message_ids': [ids[1]]}], 'unresolved': []}
    draft = validate_state_draft(source, state, model='t')
    assert '此前助手报告' not in draft['summaries']['standard']
    assert all(t in draft['summaries']['compact'] for t in ('已完成 NUL 清洗', 'INDEX 改为待评审', '统计属性待评审'))


def test_the_filler_never_files_an_open_question(tmp_path):
    source, ids, bundle = gap_bundle(tmp_path)
    opener = fake_model([{'constraints': [], 'corrections': [], 'goal_related': True, 'unresolved': '是否还要 Web 端'},
                         {'report': '助手自述已注册'}])
    filled, receipt = fill_coverage_gaps(source, bundle, **CONFIG, opener=opener)
    state = filled['episodes'][0]['draft']['state']
    assert state['unresolved'] == [] and ids[2] in state['goal']['message_ids']


def test_drafts_tagged_with_the_first_pilot_rules_are_not_reused(tmp_path):
    source, ids, bundle = gap_bundle(tmp_path)
    draft = {**bundle['episodes'][0]['draft'], 'state_rules': 'scenario-state-rules.2026-12-08'}
    with pytest.raises(ValueError):
        validate_session_draft(source, draft, model='t')
