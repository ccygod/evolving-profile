import re
from pathlib import Path

from lib.session_paths import root_for_session, scenario_source_roots

DAEMON = Path(__file__).resolve().parents[1] / 'v6' / 'daemon.py'


def test_scenario_source_roots_match_daemon():
    # The MCP reads a summary's source from these roots; the daemon writes summaries from its
    # --session-root list. A root missing here made every episode of that host unreadable.
    if not DAEMON.is_file():
        import pytest
        pytest.skip('daemon.py is not beside this host-adapter copy')
    text = DAEMON.read_text(encoding='utf-8')
    found = re.findall(r'"--session-root", str\((.+?)\)\s*,', text)
    names = {'/'.join(re.findall(r'"([^"]+)"', expr)) for expr in found}
    expected = {'/'.join(p.parts[-2:]) for p in scenario_source_roots()}
    assert names == expected, (names, expected)


def test_a_non_codex_session_is_found_in_its_own_root(tmp_path):
    codex = tmp_path / 'codex' / 'sessions'
    claude = tmp_path / 'claude-code' / 'rollouts'
    sid = '6f8e79fe-f805-42c4-b3f6-82a43ef88556'
    (claude / '2026' / '11' / '11').mkdir(parents=True)
    codex.mkdir(parents=True)
    (claude / '2026' / '11' / '11' / f'rollout-2026-11-11T02-04-13-{sid}.jsonl').write_text('{}\n')
    assert root_for_session([codex, claude], sid) == claude
    assert root_for_session([codex, claude], '00000000-0000-0000-0000-000000000000') is None
