import json

from lib import synthetic_traffic as st
from lib.retention_policy import retention_exclusion


def test_declared_type_normalises_and_ignores_falsy():
    assert st.declared_type({}) == ''
    assert st.declared_type({'EP_SYNTHETIC_TYPE': ' Eval '}) == 'eval'
    assert st.declared_type({'EP_SYNTHETIC_TYPE': 'hook_probe'}) == 'hook_probe'
    assert st.declared_type({'EP_SYNTHETIC_TYPE': 'whatever'}) == 'other'
    for falsy in ('0', 'false', 'none', 'real', ''):
        assert st.declared_type({'EP_SYNTHETIC_TYPE': falsy}) == ''


def test_register_is_idempotent_and_stores_no_prompt(tmp_path):
    path = tmp_path / 'audit' / 'synthetic-sessions.jsonl'
    assert st.register('s-1', 'eval', cwd='/tmp/x', host='claude', path=str(path))
    assert not st.register('s-1', 'eval', path=str(path))
    assert not st.register('unknown', 'eval', path=str(path))
    assert not st.register('s-2', '', path=str(path))
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [r['session_id'] for r in rows] == ['s-1']
    assert set(rows[0]) == {'session_id', 'synthetic_type', 'cwd', 'host', 'at'}
    assert st.session_ids(str(path)) == {'s-1'}


def test_retention_skips_registered_synthetic_session(tmp_path, monkeypatch):
    monkeypatch.setenv('EVOLVING_PROFILE_STATE_ROOT', str(tmp_path))
    assert retention_exclusion('/work/real', ['s-9'], {}) == ''
    st.register('s-9', 'hook_probe')
    assert retention_exclusion('/work/real', ['s-9'], {}) == 'synthetic_session_exclusion'
    assert retention_exclusion('/work/real', 's-8,s-9', {}) == 'synthetic_session_exclusion'
    assert retention_exclusion('/work/real', ['s-7'], {}) == ''
