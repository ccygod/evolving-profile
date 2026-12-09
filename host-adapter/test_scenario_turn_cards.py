"""2026-12-08 direction A: a Session is recorded one turn at a time (turn cards)."""
import io
import json
import uuid

import pytest

from lib import scenario_turn_cards as tc
from lib.context_incremental import read_session_source, process_summary
from lib.memory_recovery_scenario import CoverageError, accepted_session_source
from lib.scenario_episodes import validate_episode_bundle

PARAMS = {'base_url': 'https://fixture.invalid', 'api_key': 'test', 'model': 'fixture'}


def write_session(root, sid, turns):
    rows = [{'type': 'session_meta', 'payload': {'id': sid, 'cwd': '/project'}}]
    for i, (role, text) in enumerate(turns):
        rows.append({'type': 'response_item', 'timestamp': f'2026-10-01T00:{i:02d}:00Z',
                     'payload': {'type': 'message', 'role': role, 'phase': 'final_answer',
                                 'content': [{'type': 'input_text' if role == 'user' else 'output_text', 'text': text}]}})
    root.mkdir(exist_ok=True)
    (root / f'rollout-test-{sid}.jsonl').write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n')
    return read_session_source(sid, root, max_chars=60000)


class Model:
    """Answers by request type, from the request itself; records every request."""

    def __init__(self, reject_cards=0, bad_clause=False, too_long=0, two_reports=False, long_report=0, three_reports=0):
        self.calls, self.reject_cards, self.bad_clause, self.too_long = [], reject_cards, bad_clause, too_long
        self.two_reports, self.long_report, self.three_reports = two_reports, long_report, three_reports

    def __call__(self, request, **_):
        body = json.loads(request.data)
        system = body['messages'][0]['content']
        payload = json.loads(body['messages'][1]['content'].split('输入：', 1)[1])
        if len(body['messages']) > 2:
            payload['format_feedback'] = body['messages'][-1]['content']
        self.calls.append((system[:6], payload))
        if system.startswith('你是会话记录员'):
            first = payload['user_messages'][0]
            clauses = []
            for row in payload['user_clauses']:
                hits = sorted((c for c in row['clauses'] if '端口' in c['text']), key=lambda c: len(c['text']))
                if hits:
                    clauses.append({'message_id': row['message_id'], 'clause_index': hits[0]['clause_index'], 'kind': 'constraint'})
            if self.bad_clause:
                clauses.append({'message_id': first['message_id'], 'clause_index': 99, 'kind': 'constraint'})
            answer = payload['final_answer']
            value = {'ask': '用户要求：' + first['text'][:40], 'clauses': clauses,
                     'reports': (['助手称' + answer['text'][:40]] + (['助手称还说' + answer['text'][-20:]] if self.two_reports else []))
                                if answer else []}
            if self.too_long:
                self.too_long -= 1
                value['ask'] = '很长' * 200
            if self.three_reports and answer:
                self.three_reports -= 1
                value['reports'] = ['助手称交付了A', '助手称验证了B', '助手称遗留问题C']
            if self.long_report and answer:
                self.long_report -= 1
                value['reports'] = ['助手称' + '结果' * 120]
        elif system.startswith('你是审核员'):
            if self.reject_cards:
                self.reject_cards -= 1
                value = {'accept': False, 'issues': [{'code': 'report_missing_result', 'detail': '漏了测试结果'}]}
            else:
                value = {'accept': True, 'issues': []}
        elif system.startswith('根据这一段'):
            mid = payload['user_messages'][0]['message_id']
            value = {'subject': {'text': '实验台改造', 'message_ids': [mid]},
                     'goal': {'text': '把实验台按要求改好', 'message_ids': [mid]}}
        else:
            value = {'accept': True, 'issues': []}
        content = json.dumps(value, ensure_ascii=False)
        return io.BytesIO(json.dumps({'choices': [{'finish_reason': 'stop', 'message': {'content': content}}]}).encode())


TURNS = [('user', '把实验台服务改到端口 8443。不要动数据库。'), ('assistant', '已改成 8443，测试 12 项通过。'),
         ('user', '再把日志目录换成 /var/log/lab'), ('assistant', 'Request timed out'),
         ('user', '好的'), ('assistant', '日志目录已换成 /var/log/lab，重启后正常。')]


def build(tmp_path, turns=TURNS, model=None, sid=None):
    sid = sid or str(uuid.uuid4())
    source = write_session(tmp_path / 'sessions', sid, turns)
    model = model or Model()
    store = tc.CardStore(tmp_path / 'cards', sid)
    bundle, receipt = tc.build_card_bundle(source, store, {**PARAMS, 'opener': model})
    return source, bundle, receipt, model, sid


def test_turns_cover_every_row_and_outcomes_come_from_code(tmp_path):
    source = write_session(tmp_path / 's', str(uuid.uuid4()), TURNS)
    turns = tc.split_turns(source)
    assert [len(t['rows']) for t in turns] == [2, 2, 2]
    assert [tc.turn_outcome(t) for t in turns] == ['answered', 'host_error_only', 'answered']
    assert [tc.substantive_turn(t) for t in turns] == [True, True, False]
    assert sum(len(t['rows']) for t in turns) == len(source['messages'])


def test_cards_assemble_into_a_valid_published_session(tmp_path):
    source, bundle, receipt, model, sid = build(tmp_path)
    assert validate_episode_bundle(source, bundle)
    state = bundle['episodes'][0]['draft']['state']
    assert state['phase'] == 'assistant_reported'
    assert [c['text'] for c in state['constraints']] == ['把实验台服务改到端口 8443。']  # verbatim, host-restored
    assert any(u['text'].startswith('仅收到宿主报错') for u in state['unresolved'])
    assert all(r['message_ids'][0] != source['messages'][3]['evidence_id'] for r in state['assistant_reports'])
    published = tc.publish_turn_card_session({'session_id': sid}, source, bundle, tmp_path / 'sessions')
    assert published['reviewer_kind'] == 'turn_card_review' and published['status'] == 'model_reviewed'
    assert published['automated_source_coverage']['reviewed_message_ids'] == [m['evidence_id'] for m in source['messages']]
    assert accepted_session_source(published, source)
    # the acknowledgement turn still gets its answer recorded; 3 cards + 3 reviews + header + header review
    assert receipt['model_calls'] == 8 and receipt['cards_made'] == 3


def test_an_unchanged_turn_is_never_redone(tmp_path):
    sid = str(uuid.uuid4())
    build(tmp_path, TURNS[:4], sid=sid)
    more = TURNS[:4] + [('user', '再检查端口 8443 能否访问'), ('assistant', '可以访问，返回 200。')]
    source, bundle, receipt, model, _ = build(tmp_path, more, sid=sid)
    assert receipt['cards_reused'] == 2 and receipt['cards_made'] == 1
    assert receipt['model_calls'] == 4  # one card, its review, the header and its review
    assert all(p.get('user_messages', [{}])[0].get('message_id') != source['messages'][0]['evidence_id']
               for kind, p in model.calls if kind.startswith('你是会话'))


def test_a_rejected_card_is_redone_once_with_the_reviewers_words(tmp_path):
    source, bundle, receipt, model, _ = build(tmp_path, TURNS[:2], model=Model(reject_cards=1))
    redo = [p for kind, p in model.calls if kind.startswith('你是会话') and 'review_feedback_on_previous_attempt' in p]
    assert redo and redo[0]['review_feedback_on_previous_attempt'][0]['code'] == 'report_missing_result'


def test_a_card_rejected_twice_stops_with_the_issues_kept(tmp_path):
    with pytest.raises(tc.TurnCardError) as caught:
        build(tmp_path, TURNS[:2], model=Model(reject_cards=2))
    assert str(caught.value) == 'turn_card_review_rejected'
    assert caught.value.review_issues[0]['detail'] == '漏了测试结果'


def test_invented_clause_numbers_are_dropped_not_trusted(tmp_path):
    source, bundle, *_ = build(tmp_path, TURNS[:2], model=Model(bad_clause=True))
    assert [c['text'] for c in bundle['episodes'][0]['draft']['state']['constraints']] == ['把实验台服务改到端口 8443。']


def test_last_request_without_answer_is_open_and_phase_requested(tmp_path):
    source, bundle, *_ = build(tmp_path, TURNS[:3])
    state = bundle['episodes'][0]['draft']['state']
    assert state['phase'] == 'requested'
    assert state['unresolved'][-1]['message_ids'] == [source['messages'][2]['evidence_id']]


def test_long_sessions_split_into_size_groups(tmp_path):
    turns = []
    for i in range(6):
        turns += [('user', f'第{i}步：处理文件 f{i}.txt'), ('assistant', f'已处理 f{i}.txt')]
    source, bundle, receipt, *_ = build(tmp_path, turns)
    assert len(bundle['episodes']) == 2 and receipt['episode_user_limit'] == 4
    assert [d['method'] for d in bundle['boundary_decisions']].count('deterministic_size_boundary') == 1


def test_publication_rereads_the_source(tmp_path):
    source, bundle, receipt, model, sid = build(tmp_path, TURNS[:2])
    write_session(tmp_path / 'sessions', sid, TURNS[:4])
    with pytest.raises(ValueError, match='automated_source_revision_changed'):
        tc.publish_turn_card_session({'session_id': sid}, source, bundle, tmp_path / 'sessions')


def test_structural_coverage_requires_a_reviewed_card_for_every_turn(tmp_path):
    source, bundle, *_ = build(tmp_path)
    receipts = bundle['turn_card_reviews']
    episode = next(iter(receipts))
    receipts[episode]['cards'] = receipts[episode]['cards'][:-1]
    with pytest.raises(tc.TurnCardError, match='turn_card_missing'):
        tc.structural_coverage(source, bundle)


def test_switch_is_off_unless_turned_on(tmp_path):
    root = tmp_path / 'cards'
    assert not tc.turn_cards_enabled(root, 'x')
    root.mkdir()
    (root / 'settings.json').write_text(json.dumps({'session_ids': ['x']}))
    assert tc.turn_cards_enabled(root, 'x') and not tc.turn_cards_enabled(root, 'y')
    (root / 'settings.json').write_text(json.dumps({'all': True}))
    assert tc.turn_cards_enabled(root, 'y')


def test_worker_routes_enabled_sessions_to_turn_cards(tmp_path, monkeypatch):
    sid = str(uuid.uuid4())
    source = write_session(tmp_path / 'sessions', sid, TURNS)
    (tmp_path / 'cards').mkdir()
    (tmp_path / 'cards' / 'settings.json').write_text(json.dumps({'session_ids': [sid]}))
    model = Model()
    monkeypatch.setattr('urllib.request.urlopen', model)
    config = {'EVOLVING_PROFILE_API_LLM_BASE_URL': 'https://fixture.invalid', 'EVOLVING_PROFILE_API_LLM_API_KEY': 'k',
              'EVOLVING_PROFILE_API_LLM_MODEL': 'fixture', '_turn_card_root': tmp_path / 'cards'}
    published = process_summary(source, {'session_id': sid}, tmp_path / 'sessions', config)
    assert published['reviewer_kind'] == 'turn_card_review'
    assert published['turn_card_receipt']['cards_made'] == 3
    assert (tmp_path / 'cards' / (sid + '.json')).stat().st_mode & 0o777 == 0o600


def test_worker_failure_keeps_public_code(tmp_path, monkeypatch):
    sid = str(uuid.uuid4())
    source = write_session(tmp_path / 'sessions', sid, TURNS[:2])
    (tmp_path / 'cards').mkdir()
    (tmp_path / 'cards' / 'settings.json').write_text(json.dumps({'all': True}))
    monkeypatch.setattr('urllib.request.urlopen', Model(reject_cards=5))
    config = {'EVOLVING_PROFILE_API_LLM_BASE_URL': 'https://fixture.invalid', 'EVOLVING_PROFILE_API_LLM_API_KEY': 'k',
              'EVOLVING_PROFILE_API_LLM_MODEL': 'fixture', '_turn_card_root': tmp_path / 'cards'}
    with pytest.raises(CoverageError) as caught:
        process_summary(source, {'session_id': sid}, tmp_path / 'sessions', config)
    assert str(caught.value) == 'automated_source_coverage_incomplete'
    assert caught.value.safe_detail()['reason'] == 'turn_card_review_rejected' and caught.value.review_issues


def test_a_format_problem_is_sent_back_with_the_exact_count(tmp_path):
    source, bundle, receipt, model, _ = build(tmp_path, TURNS[:2], model=Model(too_long=1))
    retried = [p for kind, p in model.calls if kind.startswith('你是会话') and 'format_feedback' in p]
    assert retried and '共400字' in retried[0]['format_feedback']
    assert bundle['episodes'][0]['draft']['state']['assistant_reports']


def test_repeated_format_problems_stop_without_truncating(tmp_path):
    with pytest.raises(tc.TurnCardError, match='turn_card_format_invalid') as caught:
        build(tmp_path, TURNS[:2], model=Model(too_long=3))
    assert len(caught.value.review_issues) == 3


def test_a_rich_answer_may_take_two_reports(tmp_path):
    source, bundle, *_ = build(tmp_path, TURNS[:2], model=Model(two_reports=True))
    reports = bundle['episodes'][0]['draft']['state']['assistant_reports']
    assert len(reports) == 2 and reports[0]['message_ids'] == reports[1]['message_ids']
    assert '还说' in bundle['episodes'][0]['draft']['summaries']['compact']


def test_an_overlong_single_report_is_told_it_may_split(tmp_path):
    source, bundle, receipt, model, _ = build(tmp_path, TURNS[:2], model=Model(long_report=1))
    feedback = [p['format_feedback'] for kind, p in model.calls if kind.startswith('你是会话') and 'format_feedback' in p]
    assert feedback and '拆成最多2条' in feedback[0]


LONG_ANSWER = '排查结论：' + '发现一，Prompt 数据陈旧。' * 200  # well over LONG_ANSWER_CHARS


def test_a_long_answer_may_take_three_reports(tmp_path):
    turns = [('user', '查一下记忆为什么没命中'), ('assistant', LONG_ANSWER)]
    source, bundle, receipt, model, _ = build(tmp_path, turns, model=Model(three_reports=1))
    drafts = [p for kind, p in model.calls if kind.startswith('你是会话')]
    assert drafts[0]['max_reports'] == 3 and 'format_feedback' not in drafts[0]
    assert len(bundle['episodes'][0]['draft']['state']['assistant_reports']) == 3
    assert validate_episode_bundle(source, bundle)


def test_a_short_answer_still_allows_only_two_reports(tmp_path):
    source, bundle, receipt, model, _ = build(tmp_path, TURNS[:2], model=Model(three_reports=1))
    drafts = [p for kind, p in model.calls if kind.startswith('你是会话')]
    assert drafts[0]['max_reports'] == 2
    assert '1到2条' in drafts[1]['format_feedback'] and '现在是3条' in drafts[1]['format_feedback']
    assert len(bundle['episodes'][0]['draft']['state']['assistant_reports']) == 1


def test_cards_made_under_the_previous_rules_are_reused(tmp_path):
    sid = str(uuid.uuid4())
    build(tmp_path, TURNS[:2], sid=sid)
    path = tmp_path / 'cards' / (sid + '.json')
    data = json.loads(path.read_text())
    data['rules'] = 'turn-cards.2026-12-08c'
    path.write_text(json.dumps(data))
    *_, receipt, model, _ = build(tmp_path, TURNS[:2], sid=sid)
    assert receipt['cards_made'] == 0 and receipt['cards_reused'] == 1
