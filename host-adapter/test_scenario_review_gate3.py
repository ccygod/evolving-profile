"""Third review gate (intent-to-field mapping): impossible mappings, specific corrections,
repeated answers, and fallback-model rejections. Cases from the 2026-12-08 re-run."""
import copy
import io
import json
import uuid

import pytest

from lib.context_summary import read_context_index

from lib.memory_recovery_scenario import (CoverageError, draft_missing_primary_field,
                                          request_source_coverage_review)
from test_memory_recovery_scenario import fixture, response_with_intents


def encoded(result):
    return json.dumps({'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(result)}}]}).encode()


def review(source, bundle, answers, *, reselections=3):
    calls = []

    def opener(request, **_):
        calls.append(json.loads(request.data))
        return io.BytesIO(encoded(answers[min(len(calls), len(answers)) - 1]))
    try:
        return request_source_coverage_review(source, bundle, base_url='https://fixture.invalid', api_key='test',
                                              model='fixture', opener=opener,
                                              max_validation_reselections=reselections), calls
    except CoverageError as error:
        error.calls = calls
        raise


def test_host_check_finds_which_intents_the_draft_can_never_cover(tmp_path):
    _, _, source, bundle, _ = fixture(tmp_path)
    assert draft_missing_primary_field(source, bundle, 'm1', 'request', 'covered') is None
    assert draft_missing_primary_field(source, bundle, 'm1', 'request', 'answered') is None
    assert draft_missing_primary_field(source, bundle, 'm1', 'constraint', 'covered') == ['constraints']
    assert draft_missing_primary_field(source, bundle, 'm1', 'correction', 'covered') == ['corrections']
    no_reply = copy.deepcopy(bundle)
    no_reply['episodes'][1]['draft']['state']['assistant_reports'] = []
    assert draft_missing_primary_field(source, no_reply, 'm3', 'request', 'answered') == ['assistant_reports']
    # Unknown kinds are left to the normal validators.
    assert draft_missing_primary_field(source, bundle, 'm1', 'wish', 'covered') is None


def test_an_intent_the_draft_never_sourced_goes_to_redraft_at_once_with_a_host_note(tmp_path):
    _, _, source, bundle, _ = fixture(tmp_path)
    answer = response_with_intents(source, bundle)
    answer['user_intent_coverage'][0]['intents'][0]['kind'] = 'constraint'
    with pytest.raises(CoverageError) as caught:
        review(source, bundle, [answer])
    error = caught.value
    assert error.reason == 'user_intent_omitted'
    assert error.safe_detail()['location'] == {'message_ref': 'm1', 'intent_index': 0}
    assert len(error.calls) == 1  # no reselection spent on an impossible mapping
    assert error.review_issues[0]['message_ref'] == 'm1'
    assert 'constraints' in error.review_issues[0]['problem'] and '宿主检查' in error.review_issues[0]['problem']
    # The note reaches the redraft as a finding bound to m1.
    from lib.scenario_draft_repair import reviewer_findings_for
    assert reviewer_findings_for(source, error.review_issues)[0]['message_id'] == source['messages'][0]['evidence_id']


def test_a_wrong_catalog_choice_is_named_and_only_legal_choices_are_offered(tmp_path):
    _, _, source, bundle, _ = fixture(tmp_path)
    valid = response_with_intents(source, bundle)
    from lib.scenario_review_catalog import catalog_sha, review_catalog
    bad = copy.deepcopy(valid)
    bad['selection_catalog_sha256'] = catalog_sha(review_catalog(source, bundle))
    bad['user_intent_coverage'][0]['intents'][0].update(
        disposition='superseded', field_links=[], superseding_quote_ref='m2q1')
    result, calls = review(source, bundle, [bad, valid])
    assert len(calls) == 2
    feedback = calls[1]['messages'][-1]['content']
    assert 'm2q1' in feedback and '助手回复' in feedback
    assert '["m3"]' in feedback  # the only later user message
    assert '不要原样重复' in feedback
    assert result['model_review_receipt']['validation_feedback_history'][0]['validation_error']['reason'] == \
        'review_catalog_choice_invalid'


def test_a_field_attribution_hint_lists_only_fields_sourced_from_the_message(tmp_path):
    from lib.memory_recovery_scenario import reselection_hint
    from lib.scenario_review_catalog import review_catalog
    _, _, source, bundle, _ = fixture(tmp_path)
    catalog = review_catalog(source, bundle)
    detail = {'reason': 'user_intent_field_attribution_invalid', 'location': {'message_ref': 'm1', 'intent_index': 0}}
    hint, quotes, fields = reselection_hint(source, bundle, catalog, detail, None, 'm1', {})
    by_ref = {f['ref']: f for f in catalog['state_fields']}
    assert fields and all(by_ref[r]['episode_ref'] == 'e1' for r in fields)
    assert all('m1' in by_ref[r]['supported_message_refs'] or by_ref[r]['role'] == 'assistant' for r in fields)
    assert quotes == [q['ref'] for q in catalog['source_quotes'] if q['message_ref'] == 'm1']
    assert 'm1' in hint


def test_a_byte_identical_answer_stops_the_reselection_loop(tmp_path):
    _, _, source, bundle, _ = fixture(tmp_path)
    bad = response_with_intents(source, bundle)
    bad['user_intent_coverage'][0]['intents'][0]['field_links'][0]['episode_ref'] = 'e2'
    with pytest.raises(CoverageError) as caught:
        review(source, bundle, [bad], reselections=3)
    assert caught.value.reason == 'user_intent_field_attribution_invalid'
    assert getattr(caught.value, 'repeated_answer', False) is True
    assert len(caught.value.calls) == 2  # not 4


def _job(tmp_path):
    from lib.context_incremental import ContextIncremental
    from test_context_incremental import rollout
    sid = str(uuid.uuid4()); rollout(tmp_path / 'sessions', sid)
    p = ContextIncremental(tmp_path / 'state', tmp_path / 'sessions')
    p.discover(now=100)
    return p


def test_a_fallback_rejection_returns_the_attempt_once_and_waits_for_the_primary(tmp_path):
    from lib.provider_breaker import PROBE_INTERVAL_SECONDS
    p = _job(tmp_path)
    job = p.claim(now=200)
    assert job['attempts'] == 1
    assert p.fail(job, 'automated_source_coverage_incomplete', now=201, fallback_refund=True) == 'retrying'
    with p.db() as db:
        row = db.execute('SELECT attempts,due FROM jobs').fetchone()
    assert row['attempts'] == 0 and row['due'] == 201 + PROBE_INTERVAL_SECONDS
    assert p.claim(now=500) is None  # waits for the primary's next probe
    again = p.claim(now=201 + PROBE_INTERVAL_SECONDS)
    assert again['attempts'] == 1
    # Only once per source revision: the second fallback rejection counts normally.
    p.fail(again, 'automated_source_coverage_incomplete', now=1000, fallback_refund=True)
    with p.db() as db:
        assert db.execute('SELECT attempts FROM jobs').fetchone()['attempts'] == 1
        kinds = [json.loads(r[0])['kind'] for r in db.execute('SELECT evidence FROM job_evidence')]
    assert kinds.count('summary_job_fallback_deferred') == 1


def test_validation_errors_record_which_model_answered(tmp_path):
    p = _job(tmp_path)
    config = {'EVOLVING_PROFILE_API_LLM_MODEL': 'primary-model', 'EVOLVING_PROFILE_API_LLM_BASE_URL': 'https://p.invalid',
              'EVOLVING_PROFILE_API_LLM_API_KEY': 'k',
              '_coverage_fallbacks': [{'model': 'fallback-model', 'base_url': 'https://f.invalid', 'api_key': 'k'}]}

    def processor(source, row, root, candidate):
        if candidate['EVOLVING_PROFILE_API_LLM_MODEL'] == 'primary-model':
            raise TimeoutError()
        raise CoverageError('user_intent_field_attribution_invalid')
    with pytest.raises(CoverageError) as caught:
        p._process_with_fallbacks(processor, {}, {}, config)
    assert caught.value.served_model == 'fallback-model' and caught.value.served_by_fallback is True

    def primary_rejects(source, row, root, candidate):
        raise CoverageError('semantic_coverage_rejected')
    with pytest.raises(CoverageError) as caught:
        p._process_with_fallbacks(primary_rejects, {}, {}, config)
    assert caught.value.served_model == 'primary-model' and caught.value.served_by_fallback is False


def test_episode_review_words_and_repair_decisions_go_to_the_local_file_by_stage(tmp_path):
    p = _job(tmp_path)
    job = p.claim(now=200)
    detail = {'reason': 'publish_bundle_review_not_passed', 'fields': ['issues']}
    p._keep_review_issues(job, detail, [{'code': 'x', 'detail': '片段原话'}], 201, stage='episode_review',
                          extra={'repair_skipped': 'episode_review_rejected_elsewhere', 'other': 'dropped'})
    path = next((p.root / 'review-diagnostics').glob('*.jsonl'))
    row = json.loads(path.read_text().splitlines()[-1])
    assert row['stage'] == 'episode_review' and row['repair_skipped'] == 'episode_review_rejected_elsewhere'
    assert '片段原话' in row['issues'][0] and 'other' not in row
    assert oct(path.stat().st_mode & 0o777) == '0o600'
    index = json.dumps(read_context_index(p.root / 'context-index.json'), ensure_ascii=False)
    assert '片段原话' not in index
