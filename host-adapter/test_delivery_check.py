"""送达校验：四种结论各有依据；三种宿主的落盘格式；引用在正文里的编号不算送达。"""
import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from lib import delivery_check as dc
from lib.injection_layout import end_marker

NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
SID = '01a2889d-b5ae-77e2-a858-e6a451039596'
IDS = {name: name[0] * 32 for name in ('alpha', 'bravo', 'charlie', 'delta')}


def injection(check_id, *, end=True, close=True, short=True):
    binding = dc.SHORT_BINDING if short else 'Use this check_id'
    text = (f'<ep_prompt_binding check_id="{check_id}">{binding}</ep_prompt_binding>\n'
            f'<evolving_profile_memory_route check_id="{check_id}">\n虚构路由' + ('\n</evolving_profile_memory_route>' if close else ''))
    return text + ('\n' + end_marker(check_id) if end else '')


def codex_row(text, role='developer'):
    return {'type': 'response_item', 'payload': {'type': 'message', 'role': role, 'content': [{'type': 'input_text', 'text': text}]}}


def claude_row(text):
    return {'type': 'attachment', 'attachment': {'type': 'hook_additional_context', 'content': [text]}}


def write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows), encoding='utf-8')


def receipt(root, check_id, host, session_id=SID, at=NOW - timedelta(hours=1), **extra):
    root.mkdir(parents=True, exist_ok=True)
    (root / f'{check_id}.json').write_text(json.dumps({
        'hook_invocation_id': check_id, 'session_id': session_id, 'at': at.isoformat(), 'retrieval_state': {'host_id': host}, **extra}))


def run(tmp_path, **kwargs):
    return dc.report(24, receipt_root=tmp_path / 'receipts', home=tmp_path, now=NOW, **kwargs)


def test_judge_uses_the_end_marker_then_the_old_tag_rule():
    check_id = IDS['alpha']
    assert dc.judge(injection(check_id), check_id) == (dc.COMPLETE, 'end_marker')
    assert dc.judge(injection(check_id, end=False), check_id) == (dc.CUT, 'end_marker_missing')
    assert dc.judge(injection(check_id, end=False, short=False), check_id) == (dc.COMPLETE, 'tags_closed')
    assert dc.judge(injection(check_id, end=False, short=False, close=False), check_id) == (dc.CUT, 'tag_left_open')
    assert dc.judge('Warning: truncated output (original token count: 5)\n' + injection(check_id), check_id)[0] == dc.CUT
    assert dc.judge('<persisted-output>\nPreview:\n' + injection(check_id), check_id)[0] == dc.CUT


def test_codex_states_and_quoted_ids_do_not_count(tmp_path):
    write(tmp_path / f'.codex/sessions/2026/12/20/rollout-2026-12-20T10-00-00-{SID}.jsonl', [
        codex_row(injection(IDS['alpha'])),
        codex_row('Warning: truncated output (original token count: 5)\n' + injection(IDS['bravo'])),
        codex_row(injection(IDS['charlie']), role='user')])
    for name in ('alpha', 'bravo', 'charlie'):
        receipt(tmp_path / 'receipts', IDS[name], 'codex')
    receipt(tmp_path / 'receipts', IDS['delta'], 'codex', at=NOW - timedelta(seconds=5))
    value = run(tmp_path)
    assert value['states'] == {dc.COMPLETE: 1, dc.CUT: 1, dc.MISSING: 1, dc.UNPROVABLE: 1}
    assert value['by_host']['codex'] == value['states'] and value['complete_rate'] == 0.3333
    assert {row['check_id'] for row in value['problems']} == {IDS['bravo'], IDS['charlie']}
    assert '虚构路由' not in json.dumps(value, ensure_ascii=False)  # 结果里没有正文


@pytest.mark.skipif(not shutil.which('zstd'), reason='zstd not installed')
def test_archived_compressed_codex_rollout_is_read_without_a_cache(tmp_path, monkeypatch):
    monkeypatch.setenv('EVOLVING_PROFILE_SOURCE_CACHE', str(tmp_path / 'cache'))
    path = tmp_path / f'.codex/archived_sessions/rollout-x-{SID}.jsonl'
    write(path, [codex_row(injection(IDS['alpha']))])
    subprocess.run(['zstd', '-q', '--rm', str(path)], check=True)
    receipt(tmp_path / 'receipts', IDS['alpha'], 'unidentified:recall')
    assert run(tmp_path)['states'][dc.COMPLETE] == 1
    assert not (tmp_path / 'cache').exists()


def test_claude_antigravity_and_hosts_without_transcripts(tmp_path):
    write(tmp_path / f'.claude/projects/-fixture/{SID}.jsonl', [claude_row(injection(IDS['alpha']))])
    write(tmp_path / '.gemini/antigravity/brain/conv-1/.system_generated/logs/transcript_full.jsonl', [
        {'type': 'SYSTEM_MESSAGE', 'content': 'The following is a <SYSTEM_MESSAGE>\n' + injection(IDS['bravo']) + '\n</SYSTEM_MESSAGE>'}])
    receipt(tmp_path / 'receipts', IDS['alpha'], 'claude-desktop')
    receipt(tmp_path / 'receipts', IDS['bravo'], 'antigravity', session_id='conv-1')
    receipt(tmp_path / 'receipts', IDS['charlie'], 'trae')
    receipt(tmp_path / 'receipts', IDS['delta'], 'claude-desktop', session_id='../../etc')
    value = run(tmp_path)
    assert value['states'] == {dc.COMPLETE: 2, dc.CUT: 0, dc.MISSING: 0, dc.UNPROVABLE: 2}


def test_old_bounded_injection_without_a_binding_line_is_found_by_its_route(tmp_path):
    check_id = 'ab' * 16
    write(tmp_path / f'.claude/projects/-fixture/{SID}.jsonl', [claude_row(
        '<evolving_profile_memory_route>\n{"check_id": "' + check_id + '"}\n</evolving_profile_memory_route>')])
    receipt(tmp_path / 'receipts', check_id, 'claude-desktop')
    assert run(tmp_path)['states'][dc.COMPLETE] == 1


def test_window_and_superseded_receipts_are_left_out(tmp_path):
    receipt(tmp_path / 'receipts', IDS['alpha'], 'trae', at=NOW - timedelta(hours=30))
    receipt(tmp_path / 'receipts', IDS['bravo'], 'trae', packet_delivery={'state': 'superseded_by_deadline_fallback'})
    (tmp_path / 'receipts/broken.json').write_text('{')
    value = run(tmp_path)
    assert value['expected'] == 0 and value['complete_rate'] is None


def test_command_line_prints_json(tmp_path, capsys):
    (tmp_path / 'receipts').mkdir()
    assert dc.main(['--hours', '1', '--receipts', str(tmp_path / 'receipts'), '--home', str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)['schema'] == dc.SCHEMA
