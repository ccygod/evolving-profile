"""API 召回回包的 signals（sufficiency / cross_layer）透传到 user_recall / user_research 的工具返回与 ep_find 的 coverage；
上游不给（两个 API 开关默认关）时结果里没有 signals 键，其余逐字段不变。"""
import uuid

import pytest

import evidence_workspace as ew

MID = str(uuid.UUID(int=7))


def _api(signals):
    def api(path, body=None, timeout=15):
        if path.endswith('/memories/recall'):
            response = {'results': [{'id': MID, 'text': '虚构：周报每周五发', 'type': 'world', 'metadata': {}}]}
            if signals is not None:
                response['signals'] = signals
            return response
        return {'id': path.rsplit('/', 1)[-1], 'state': 'valid', 'text': '虚构：周报每周五发', 'metadata': {}}
    return api


def _search(tmp_path, signals, facets=None):
    return ew.search('bank', '周报几号发', _api(signals), tmp_path, facets=facets)


def test_no_signals_from_upstream_means_no_key(tmp_path):
    out = _search(tmp_path, None)
    assert 'signals' not in out
    assert all('signals' not in r for r in out.get('facet_receipts') or [])


def test_single_query_signals_are_passed_through(tmp_path):
    sig = {'sufficiency': {'status': 'insufficient', 'missing': ['date']}, 'cross_layer': {MID: {'label': 'consistent'}}}
    out = _search(tmp_path, sig)
    assert out['signals']['sufficiency'] == sig['sufficiency']
    assert out['signals']['cross_layer'] == {'checked': 1, 'conflicts': {}}
    assert 'note' in out['signals']
    assert all('signals' not in r for r in out['facet_receipts'])  # 不在审计字段里重复一份
    page = ew.read_page('bank', out['research_id'], 0, _api(sig), tmp_path)  # 翻页同样带出
    assert page['signals']['sufficiency'] == sig['sufficiency']


def test_facet_signals_are_listed_by_facet(tmp_path):
    out = _search(tmp_path, {'sufficiency': {'status': 'sufficient'}}, facets=['周报', '发送时间'])
    assert [row['query'] for row in out['signals']['by_facet']] == ['周报', '发送时间']


def test_facade_by_source_carries_signals():
    from lib import tool_facade
    runs = [{'tool': 'user_recall', 'kind': 'fact', 'args': {}, 'value': {'memories': [{'id': MID, 'text': 't'}],
                                                                        'signals': {'sufficiency': {'status': 'sufficient'}}}, 'error': None}]
    value = tool_facade._assemble('ep_find', runs, preview_chars=200, check_id=None)
    assert value['coverage']['by_source'][0]['signals'] == {'sufficiency': {'status': 'sufficient'}}
    runs[0]['value'].pop('signals')
    value = tool_facade._assemble('ep_find', runs, preview_chars=200, check_id=None)
    assert 'signals' not in value['coverage']['by_source'][0]


def test_only_decision_relevant_signals_reach_the_agent():
    ok = {'embedding_model': {'status': 'match', 'current': 'm'}, 'query_rewrite': {'status': 'ok', 'variants': ['a', 'b']},
          'cross_layer': {'x': {'label': 'conflict', 'detail': 'date@fact', 'layers': ['fact']}, 'y': {'label': 'consistent'}}}
    out = ew.recall_signals([{'query': 'q', 'signals': ok}])
    assert set(out) == {'cross_layer', 'note'}
    assert out['cross_layer'] == {'checked': 2, 'conflicts': {'x': {'label': 'conflict', 'detail': 'date@fact'}}}
    bad = {'embedding_model': {'status': 'mismatch', 'skipped_arms': ['semantic']}, 'query_rewrite': {'status': 'timeout', 'seconds': 9}}
    out = ew.recall_signals([{'query': 'q', 'signals': bad}])
    assert out['embedding_model'] == bad['embedding_model'] and out['query_rewrite'] == {'status': 'timeout'}
