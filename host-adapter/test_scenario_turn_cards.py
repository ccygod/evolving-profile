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

    def __init__(self, reject_cards=0, bad_clause=False, too_long=0, two_reports=False, long_report=0, three_reports=0,
                 missing_units=0):
        self.calls, self.reject_cards, self.bad_clause, self.too_long = [], reject_cards, bad_clause, too_long
        self.two_reports, self.long_report, self.three_reports = two_reports, long_report, three_reports
        self.missing_units = missing_units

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
            units = payload.get('answer_units') or []
            value = {'ask': '用户要求：' + first['text'][:40], 'clauses': clauses,
                     'report_units': ([0] + ([len(units) - 1] if self.two_reports and len(units) > 1 else []))
                                     if answer else []}
            if self.too_long:
                self.too_long -= 1
                value['ask'] = '很长' * 200
            if self.three_reports and answer:
                self.three_reports -= 1
                value['report_units'] = [0, 1, 2]
            if self.long_report and answer:
                self.long_report -= 1
                value['report_units'] = [999]
        elif system.startswith('你是审核员'):
            if self.reject_cards:
                self.reject_cards -= 1
                value = {'accept': False, 'issues': [{'code': 'wrong_subject', 'detail': 'ask 与请求不符'}]}
            elif self.missing_units and payload['card']['report_units']:
                self.missing_units -= 1
                value = {'accept': False, 'issues': [{'code': 'report_missing', 'detail': '漏了遗留问题'}],
                         'add_report_units': [len(payload['answer_units']) - 1]}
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
    assert redo and redo[0]['review_feedback_on_previous_attempt'][0]['code'] == 'wrong_subject'


def test_a_card_rejected_twice_stops_with_the_issues_kept(tmp_path):
    with pytest.raises(tc.TurnCardError) as caught:
        build(tmp_path, TURNS[:2], model=Model(reject_cards=2))
    assert str(caught.value) == 'turn_card_review_rejected'
    assert caught.value.review_issues[0]['detail'] == 'ask 与请求不符'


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


RICH = [('user', '把实验台服务改到端口 8443'),
        ('assistant', '已改成 8443。测试 12 项通过。日志目录未改动。遗留问题：数据库还没迁移，需要你确认。')]


def test_reports_are_the_assistants_own_sentences_restored_by_the_host(tmp_path):
    source, bundle, receipt, model, _ = build(tmp_path, RICH, model=Model(two_reports=True))
    draft = [p for kind, p in model.calls if kind.startswith('你是会话')][0]
    assert [u['text'] for u in draft['answer_units']] == ['已改成 8443。', '测试 12 项通过。', '日志目录未改动。',
                                                         '遗留问题：数据库还没迁移，需要你确认。']
    reports = bundle['episodes'][0]['draft']['state']['assistant_reports']
    assert [r['text'] for r in reports] == ['助手称：已改成 8443。', '助手称：遗留问题：数据库还没迁移，需要你确认。']
    assert validate_episode_bundle(source, bundle)


def test_bad_unit_numbers_are_sent_back_with_the_valid_range(tmp_path):
    source, bundle, receipt, model, _ = build(tmp_path, RICH, model=Model(long_report=1))
    feedback = [p['format_feedback'] for kind, p in model.calls if kind.startswith('你是会话') and 'format_feedback' in p]
    assert feedback and '0到3' in feedback[0] and '[999]' in feedback[0]


def test_an_omission_is_repaired_by_adding_sentences_not_by_redrafting(tmp_path):
    source, bundle, receipt, model, sid = build(tmp_path, RICH, model=Model(missing_units=1))
    drafts = [p for kind, p in model.calls if kind.startswith('你是会话')]
    assert len(drafts) == 1  # converged in the review itself
    reports = bundle['episodes'][0]['draft']['state']['assistant_reports']
    assert reports[-1]['text'] == '助手称：遗留问题：数据库还没迁移，需要你确认。'
    receipt_cards = bundle['turn_card_reviews'][bundle['episodes'][0]['episode_id']]['cards']
    assert receipt_cards[0]['method'] == 'model_turn_review_edit'
    store = tc.CardStore(tmp_path / 'cards', sid)
    assert store.card(tc.split_turns(source)[0]['turn_sha256']) is not None  # the repaired card is what was reviewed
    assert validate_episode_bundle(source, bundle)


CARD = {'ask': {'text': '用户要求改端口', 'message_ids': ['u']},
        'clauses': [{'message_id': 'u', 'clause_index': 1, 'kind': 'correction'}],
        'reports': [{'text': '助手称：a', 'message_ids': ['x'], 'unit_index': 0}], 'final_answer_id': 'x'}
ELIGIBLE = {('u', 1), ('u', 2)}


def edit(issues, **value):
    return tc._review_edits(CARD, ['a', 'b'], 'ab', ELIGIBLE, [{'code': c, 'detail': ''} for c in issues], value)


def test_each_kind_of_problem_is_fixed_by_the_reviewers_own_edit():
    assert edit(['ask_mismatch'], fixed_ask='用户要求把端口改到 8443')['ask']['text'] == '用户要求把端口改到 8443'
    added = edit(['key_value_missing'], add_clauses=[{'message_id': 'u', 'clause_index': 2, 'kind': 'constraint'}])
    assert added['clauses'][-1] == {'message_id': 'u', 'clause_index': 2, 'kind': 'constraint'}
    assert edit(['false_correction'], relabel_clauses=[{'message_id': 'u', 'clause_index': 1}])['clauses'][0]['kind'] == 'constraint'
    assert edit(['report_missing'], add_report_units=[1])['reports'][1]['text'] == '助手称：b'
    both = edit(['ask_mismatch', 'report_missing'], fixed_ask='用户要求把端口改到 8443', add_report_units=[1])
    assert both['ask']['text'].endswith('8443') and len(both['reports']) == 2
    assert CARD['clauses'][0]['kind'] == 'correction'  # the reviewed original is never mutated


def test_a_problem_without_a_valid_fix_still_goes_back_to_the_drafter():
    assert edit(['ask_mismatch']) is None                                   # no replacement given
    assert edit(['ask_mismatch'], fixed_ask='很长' * 100) is None           # fails the same length check
    assert edit(['key_value_missing'], add_clauses=[{'message_id': 'u', 'clause_index': 9, 'kind': 'constraint'}]) is None
    assert edit(['report_missing'], add_report_units=[7]) is None          # not a real sentence
    assert edit(['ask_mismatch', 'something_else'], fixed_ask='用户要求把端口改到 8443') is None
    assert edit(['false_correction'], relabel_clauses=[{'message_id': 'u', 'clause_index': 2}]) is None


def test_a_disputed_ask_is_fixed_in_review_without_a_redraft(tmp_path):
    class AskFix(Model):
        def __call__(self, request, **kw):
            body = json.loads(request.data)
            if body['messages'][0]['content'].startswith('你是审核员') and not getattr(self, 'done', False):
                self.done = True
                self.calls.append(('你是审核员', {}))
                value = {'accept': False, 'issues': [{'code': 'ask_mismatch', 'detail': 'ask 不符'}],
                         'fixed_ask': '用户要求把实验台服务改到端口 8443'}
                return io.BytesIO(json.dumps({'choices': [{'finish_reason': 'stop', 'message': {
                    'content': json.dumps(value, ensure_ascii=False)}}]}).encode())
            return super().__call__(request, **kw)
    source, bundle, receipt, model, _ = build(tmp_path, TURNS[:2], model=AskFix())
    assert len([1 for kind, _ in model.calls if kind.startswith('你是会话')]) == 1
    assert validate_episode_bundle(source, bundle)


LONG_ANSWER = '排查结论：' + ''.join(f'发现{i}，Prompt 数据陈旧。' for i in range(200))  # well over LONG_ANSWER_CHARS


def test_a_long_answer_may_take_more_sentences(tmp_path):
    turns = [('user', '查一下记忆为什么没命中'), ('assistant', LONG_ANSWER)]
    source, bundle, receipt, model, _ = build(tmp_path, turns, model=Model(three_reports=1))
    drafts = [p for kind, p in model.calls if kind.startswith('你是会话')]
    assert drafts[0]['max_report_units'] == 6 and 'format_feedback' not in drafts[0]
    assert len(bundle['episodes'][0]['draft']['state']['assistant_reports']) == 3
    assert validate_episode_bundle(source, bundle)


def test_a_short_answer_offers_fewer_sentences(tmp_path):
    source, bundle, receipt, model, _ = build(tmp_path, RICH, model=Model(three_reports=1))
    assert [p for kind, p in model.calls if kind.startswith('你是会话')][0]['max_report_units'] == 3


def test_cards_made_under_the_previous_rules_are_reused(tmp_path):
    sid = str(uuid.uuid4())
    build(tmp_path, TURNS[:2], sid=sid)
    path = tmp_path / 'cards' / (sid + '.json')
    data = json.loads(path.read_text())
    data['rules'] = 'turn-cards.2026-12-08c'
    path.write_text(json.dumps(data))
    *_, receipt, model, _ = build(tmp_path, TURNS[:2], sid=sid)
    assert receipt['cards_made'] == 0 and receipt['cards_reused'] == 1


def test_a_later_episode_sees_the_episode_it_continues(tmp_path):
    turns = []
    for i in range(4):
        turns += [('user', f'第{i}步：处理文件 f{i}.txt'), ('assistant', f'已处理 f{i}.txt')]
    turns += [('user', 'Try again'), ('assistant', 'Request timed out'), ('user', 'Try again'), ('assistant', '已重试完成。')]
    source, bundle, receipt, model, _ = build(tmp_path, turns)
    assert len(bundle['episodes']) == 2
    drafts = [p for kind, p in model.calls if kind.startswith('根据这一')]
    reviews = [p for kind, p in model.calls if kind.startswith('审核这段')]
    assert 'previous_episode' not in drafts[0] and 'previous_episode' not in reviews[0]
    assert drafts[1]['previous_episode'] == {'subject': '实验台改造', 'goal': '把实验台按要求改好'}
    assert reviews[1]['previous_episode'] == drafts[1]['previous_episode']


def test_episode_groups_grow_so_a_very_long_session_still_fits():
    def src(users):
        return {'messages': [{'role': 'user'}] * users}
    assert tc.episode_user_limits(src(10)) == (4, 2, 1)
    assert tc.episode_user_limits(src(487)) == (8,)
    assert tc.episode_user_limits(src(300)) == (5,)


def test_many_turns_publish_within_the_episode_cap(tmp_path):
    turns = []
    for i in range(300):
        turns += [('user', f'第{i}步：处理文件 f{i}.txt'), ('assistant', f'已处理 f{i}.txt。')]
    source, bundle, receipt, *_ = build(tmp_path, turns)
    from lib.scenario_episodes import MAX_EPISODES
    assert len(bundle['episodes']) < MAX_EPISODES and receipt['episode_user_limit'] == 5
    assert validate_episode_bundle(source, bundle)


def test_the_read_ceiling_follows_the_flow_not_the_old_model_budget(tmp_path):
    from lib.memory_recovery_scenario import MAX_SOURCE_CHARS, TURN_CARD_SOURCE_READ_CHARS
    root = tmp_path / 'cards'
    assert tc.source_read_limit(root, 'x') == MAX_SOURCE_CHARS
    root.mkdir()
    (root / 'settings.json').write_text(json.dumps({'all': True}))
    assert tc.source_read_limit(root, 'x') == TURN_CARD_SOURCE_READ_CHARS > 10 * MAX_SOURCE_CHARS


def test_a_session_over_the_old_budget_is_read_reviewed_and_published(tmp_path):
    from lib.memory_recovery_scenario import MAX_SOURCE_CHARS, TURN_CARD_SOURCE_READ_CHARS
    sid = str(uuid.uuid4())
    body = '这是一段很长的背景材料。' * 700  # ~8k chars per message
    turns = []
    for i in range(9):
        turns += [('user', f'第{i}部分：{body}'), ('assistant', f'第{i}部分已整理完。')]
    write_session(tmp_path / 'sessions', sid, turns)
    old = read_session_source(sid, tmp_path / 'sessions', max_chars=MAX_SOURCE_CHARS)
    assert old['status'] == 'over_budget'
    source = read_session_source(sid, tmp_path / 'sessions', max_chars=TURN_CARD_SOURCE_READ_CHARS)
    assert source['status'] == 'complete' and source['total_chars'] > MAX_SOURCE_CHARS
    bundle, _ = tc.build_card_bundle(source, tc.CardStore(tmp_path / 'cards', sid), {**PARAMS, 'opener': Model()})
    published = tc.publish_turn_card_session({'session_id': sid}, source, bundle, tmp_path / 'sessions')
    assert published['reviewer_kind'] == 'turn_card_review' and len(published['episodes']) == 3
    assert accepted_session_source(published, source)


def test_every_turn_after_the_last_answer_stays_open_even_behind_a_host_marker(tmp_path):
    turns = [('user', '把实验台服务改到端口 8443'), ('assistant', '已改成 8443。'),
             ('user', '继续'), ('user', '[Request interrupted by user]')]
    source, bundle, *_ = build(tmp_path, turns)
    state = bundle['episodes'][0]['draft']['state']
    assert state['phase'] == 'requested'
    cited = {mid for u in state['unresolved'] for mid in u['message_ids']}
    assert source['messages'][2]['evidence_id'] in cited
    assert validate_episode_bundle(source, bundle)


def test_a_compressed_codex_rollout_is_summarized_published_and_accepted(tmp_path):
    import shutil, subprocess
    if not shutil.which('zstd'):
        pytest.skip('zstd not installed')
    sid = str(uuid.uuid4())
    write_session(tmp_path / 'sessions', sid, TURNS)
    plain = next((tmp_path / 'sessions').glob(f'rollout-*-{sid}.jsonl'))
    subprocess.run(['zstd', '-q', '--rm', str(plain)], check=True)
    source = read_session_source(sid, tmp_path / 'sessions', max_chars=60000)
    assert source['status'] == 'complete' and source['source_files'][0].endswith('.jsonl.zst')
    bundle, _ = tc.build_card_bundle(source, tc.CardStore(tmp_path / 'cards', sid), {**PARAMS, 'opener': Model()})
    published = tc.publish_turn_card_session({'session_id': sid}, source, bundle, tmp_path / 'sessions')
    assert accepted_session_source(published, source)


def test_a_leading_assistant_message_is_preamble_not_the_answer(tmp_path):
    turns = [('assistant', '当前：已完成历史归档的去重统计。'), ('user', '把实验台服务改到端口 8443'),
             ('assistant', '已改成 8443。')]
    source, bundle, receipt, model, sid = build(tmp_path, turns)
    first = tc.split_turns(source)[0]
    assert first['preamble'] == 1 and tc.final_answer(first)['evidence_id'] == source['messages'][2]['evidence_id']
    assert validate_episode_bundle(source, bundle)
    published = tc.publish_turn_card_session({'session_id': sid}, source, bundle, tmp_path / 'sessions')
    assert published['automated_source_coverage']['reviewed_message_ids'] == [m['evidence_id'] for m in source['messages']]


def test_an_unanswered_request_after_a_preamble_is_open_not_answered_by_it(tmp_path):
    turns = [('assistant', '收到，老板。我先待命。'), ('user', '把实验台服务改到端口 8443')]
    source, bundle, *_ = build(tmp_path, turns)
    state = bundle['episodes'][0]['draft']['state']
    assert state['phase'] == 'requested' and state['assistant_reports'] == []
    assert tc.turn_outcome(tc.split_turns(source)[0]) == 'no_answer'
    assert validate_episode_bundle(source, bundle)


def test_a_disputed_header_is_fixed_in_review_without_a_redraft():
    header = {'subject': {'text': '一期建设方案', 'message_ids': ['u']},
              'goal': {'text': '重新生成并合成 PPT', 'message_ids': ['u']}, 'cards_sha256': 'c'}
    issues = [{'code': 'subject_too_broad', 'detail': ''}]
    fixed = tc._header_edits(header, issues, {'fixed_subject': '实验台桌面样式', 'fixed_goal': None})
    assert fixed['subject'] == {'text': '实验台桌面样式', 'message_ids': ['u']} and fixed['goal'] == header['goal']
    assert tc._header_edits(header, issues, {'fixed_subject': '长' * 90}) is None
    assert tc._header_edits(header, issues, {}) is None


def test_a_false_correction_claim_against_a_card_without_corrections_is_void(tmp_path):
    class Void(Model):
        def __call__(self, request, **kw):
            body = json.loads(request.data)
            if body['messages'][0]['content'].startswith('你是审核员'):
                self.calls.append(('你是审核员', {}))
                value = {'accept': False, 'issues': [{'code': 'false_correction', 'detail': '不是纠正'}]}
                return io.BytesIO(json.dumps({'choices': [{'finish_reason': 'stop', 'message': {
                    'content': json.dumps(value, ensure_ascii=False)}}]}).encode())
            return super().__call__(request, **kw)
    source, bundle, receipt, model, _ = build(tmp_path, TURNS[:1], model=Void())
    assert len([1 for kind, _ in model.calls if kind.startswith('你是会话')]) == 1  # no redraft
    assert validate_episode_bundle(source, bundle)


def test_a_fix_the_card_already_satisfies_resolves_its_issue_but_an_empty_fix_does_not():
    kept = edit(['key_value_missing', 'report_missing'],
                add_clauses=[{'message_id': 'u', 'clause_index': 1, 'kind': 'constraint'}], add_report_units=[0])
    assert kept['clauses'] == CARD['clauses'] and kept['reports'] == CARD['reports']
    assert edit(['key_value_missing'], add_clauses=[]) is None
    assert edit(['report_missing'], add_report_units=[]) is None
    assert edit(['false_correction'], relabel_clauses=[]) is None


def test_a_long_session_yields_its_slice_after_progress_and_resumes_from_stored_reviews(tmp_path):
    sid = str(uuid.uuid4())
    source = write_session(tmp_path / 'sessions', sid, TURNS)
    model = Model()
    store = tc.CardStore(tmp_path / 'cards', sid)
    params = {**PARAMS, 'opener': model}
    slices = 0
    while True:
        try:
            bundle, receipt = tc.build_card_bundle(source, tc.CardStore(tmp_path / 'cards', sid), params, deadline=0)
            break
        except tc.TurnCardSlicePaused as paused:
            assert paused.made == 1      # exactly one new stored review per slice
            slices += 1
            assert slices < 10
    assert slices >= 2 and validate_episode_bundle(source, bundle)
    calls = len(model.calls)
    reference = Model()
    tc.build_card_bundle(source, tc.CardStore(tmp_path / 'fresh', sid), {**PARAMS, 'opener': reference})
    assert calls == len(reference.calls)   # slicing never repeats a model call
    assert not issubclass(tc.TurnCardSlicePaused, ValueError)


def test_a_paused_job_returns_to_the_queue_without_spending_an_attempt(tmp_path):
    from lib.context_incremental import ContextIncremental
    from test_context_incremental import rollout
    root = tmp_path / 'sessions'
    rollout(root, str(uuid.uuid4()))
    p = ContextIncremental(tmp_path / 'state', root, debounce=0)
    p.discover(now=100)
    def slow(*_):
        raise tc.TurnCardSlicePaused(2)
    for now in (200, 300, 400, 500):
        assert p.run_once({}, now=now, processor=slow)['status'] == 'paused'
    with p.db() as db:
        status, attempts = db.execute('SELECT status,attempts FROM jobs').fetchone()
    assert status == 'pending' and attempts == 0


def test_a_claim_without_its_evidence_is_asked_for_it_once_and_then_dropped(tmp_path):
    class NoRemedy(Model):
        def __call__(self, request, **kw):
            body = json.loads(request.data)
            if body['messages'][0]['content'].startswith('你是审核员'):
                self.calls.append(('你是审核员', {'turns': len(body['messages'])}))
                value = {'accept': False, 'issues': [{'code': 'key_value_missing', 'detail': '漏了助手说的路径'}],
                         'add_clauses': []}
                return io.BytesIO(json.dumps({'choices': [{'finish_reason': 'stop', 'message': {
                    'content': json.dumps(value, ensure_ascii=False)}}]}).encode())
            return super().__call__(request, **kw)
    model = NoRemedy()
    source, bundle, receipt, model, sid = build(tmp_path, TURNS[:1], model=model)
    reviews = [p for kind, p in model.calls if kind == '你是审核员']
    assert [r['turns'] for r in reviews] == [2, 4]     # one follow-up carrying the first answer
    assert len([1 for kind, _ in model.calls if kind.startswith('你是会话')]) == 1   # no redraft
    card_review = tc.CardStore(tmp_path / 'cards', sid).review_for(tc.split_turns(source)[0]['turn_sha256'])
    assert card_review['accept'] is True and card_review['void_issues'][0]['code'] == 'key_value_missing'


def _size_turn(i, report_chars, reports=1):
    turn = {"rows": [{"evidence_id": f"u{i}", "role": "user", "text": "请求", "turn_id": f"t{i}"},
                     {"evidence_id": f"a{i}", "role": "assistant", "turn_id": f"t{i}"}], "user_ids": [f"u{i}"]}
    card = {"clauses": [], "outcome": "answered", "ask": {"text": "请求", "message_ids": [f"u{i}"]},
            "reports": [{"text": "助手称：" + "结" * report_chars, "message_ids": [f"a{i}"]} for _ in range(reports)]}
    return turn, card


def test_content_size_boundaries_pack_whole_turns_under_the_full_tier():
    from lib.scenario_turn_cards import CONTENT_EPISODE_FULL_CHARS, _card_full_lines, card_size_boundaries
    pairs = [_size_turn(i, 3000) for i in range(10)]
    starts = card_size_boundaries(*map(list, zip(*pairs)))
    assert starts == ["u3", "u6", "u9"]
    size = lambda t, c: sum(sum(v) for v in _card_full_lines(t, c).values())
    groups, current = [], []
    for turn, card in pairs:
        if turn["user_ids"][0] in starts and current: groups.append(current); current = []
        current.append(size(turn, card))
    groups.append(current)
    assert all(sum(g) <= CONTENT_EPISODE_FULL_CHARS for g in groups)


def test_content_size_boundaries_respect_the_per_field_claim_cap():
    from lib.scenario_state_v3 import STATE_LIMITS
    from lib.scenario_turn_cards import card_size_boundaries
    cap = STATE_LIMITS["claims_max_per_array"]
    pairs = [_size_turn(i, 5) for i in range(cap + 6)]
    assert card_size_boundaries(*map(list, zip(*pairs))) == [f"u{cap}"]


def test_one_turn_beyond_the_full_tier_cannot_be_hidden_by_grouping():
    from lib.scenario_turn_cards import TurnCardError, card_size_boundaries
    with pytest.raises(TurnCardError, match="turn_card_episode_too_large"):
        card_size_boundaries(*map(list, zip(*[_size_turn(0, 20000)])))


def test_when_no_user_count_grouping_fits_the_bundle_is_grouped_by_content_size(tmp_path, monkeypatch):
    # 019f4eac / 01a04d38: the smallest admissible count still overflowed a dense stretch.
    monkeypatch.setattr(tc, 'episode_user_limits', lambda source: (1000,))
    turns = []
    for i in range(100):
        turns += [('user', f'第{i}步：处理文件 f{i}.txt'), ('assistant', f'已处理 f{i}.txt。')]
    source, bundle, receipt, *_ = build(tmp_path, turns)
    assert receipt['episode_user_limit'] == 'content_size' and len(bundle['episodes']) >= 2
    assert validate_episode_bundle(source, bundle)


def test_content_size_boundaries_never_cut_inside_one_host_turn():
    # 01a04d38: a follow-up typed mid-turn starts a card but may not start an episode.
    from lib.scenario_turn_cards import card_size_boundaries
    pairs = [_size_turn(i, 3000) for i in range(10)]
    pairs[3][0]["rows"][0]["turn_id"] = "t2"
    starts = card_size_boundaries(*map(list, zip(*pairs)))
    assert "u3" not in starts and starts == ["u2", "u5", "u8"]
