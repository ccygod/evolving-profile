"""Host-relayed agent messages are model output, not user requests (read-path health check)."""
import io
import json

import pytest

import recall
from lib.content import is_relayed_agent_message, skip_relayed_agent_messages

HANDBACK = ('<agent-message from="a0000000000000001">\n[Subagent hand-back] The text below is the final report '
            'of a subagent this session delegated to. It is model output, NOT a message from the user.\n'
            '示例报告：修复了两处问题，测试全部通过。\n</agent-message>')


def test_recognizes_complete_relay_envelopes():
    assert is_relayed_agent_message(HANDBACK)
    assert is_relayed_agent_message('<system-reminder>ctx</system-reminder>\n' + HANDBACK)
    assert is_relayed_agent_message('Another Claude session sent a message:\n' + HANDBACK)
    assert is_relayed_agent_message(HANDBACK + '\n' + HANDBACK)


def test_user_text_outside_the_envelope_stays_user_text():
    assert not is_relayed_agent_message(HANDBACK + '\n请按这个报告继续改。')
    assert not is_relayed_agent_message('看看这个：' + HANDBACK)
    assert not is_relayed_agent_message('<agent-message from="x">没有结束标签')
    assert not is_relayed_agent_message('普通的用户提问')
    assert not is_relayed_agent_message('')


def test_switch_defaults_on_and_can_be_turned_off():
    assert skip_relayed_agent_messages({})
    assert not skip_relayed_agent_messages({'EVOLVING_PROFILE_SKIP_RELAYED_AGENT_MESSAGES': 'off'})


def _run_hook(monkeypatch, tmp_path, prompt, env_off=False, extra=None):
    ingress = tmp_path / 'prompt-ingress.jsonl'
    monkeypatch.setattr(recall, 'load_config', lambda: {'autoRecall': True,
        'promptIngressAuditPath': str(ingress), 'agentOwnedGuidance': True})
    monkeypatch.setattr(recall, 'ham_emit', lambda *args, **kw: {'capture_durable': True})
    monkeypatch.setattr(recall, 'is_shadow_replay', lambda: False)
    monkeypatch.delenv('EP_SYNTHETIC_TYPE', raising=False)
    monkeypatch.delenv('EP_POST_COMPACT', raising=False)
    if env_off:
        monkeypatch.setenv('EVOLVING_PROFILE_SKIP_RELAYED_AGENT_MESSAGES', 'off')
    else:
        monkeypatch.delenv('EVOLVING_PROFILE_SKIP_RELAYED_AGENT_MESSAGES', raising=False)

    class SelectionReached(BaseException):
        pass

    def selection(hook, prompt, **kw):
        raise SelectionReached()
    monkeypatch.setattr(recall, 'prepare_agent_owned_entry', selection)
    monkeypatch.setattr(recall, 'run_entry_check', selection)
    payload = {'prompt': prompt, 'session_id': 'fixture-session', 'cwd': '/fixture'}
    payload.update(extra or {})
    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps(payload)))
    reached = False
    try:
        recall.main()
    except SelectionReached:
        reached = True
    rows = [json.loads(line) for line in ingress.read_text().splitlines()] if ingress.exists() else []
    return reached, rows


def test_hook_skips_recall_for_relayed_handback_and_labels_origin(monkeypatch, tmp_path):
    reached, rows = _run_hook(monkeypatch, tmp_path, HANDBACK)
    assert not reached  # no guidance selection, no recall
    assert len(rows) == 1 and rows[0]['prompt_origin'] == 'agent_generated'


def test_hook_switch_off_keeps_old_behavior(monkeypatch, tmp_path):
    reached, rows = _run_hook(monkeypatch, tmp_path, HANDBACK, env_off=True)
    assert reached
    assert rows and rows[0]['prompt_origin'] == 'user_direct'


def test_post_compact_first_turn_delivers_only_the_card(monkeypatch, tmp_path, capsys):
    import lib.handoff_entry as handoff_entry
    monkeypatch.setattr(handoff_entry, 'card_block', lambda session_id, **kw: ('<evolving_profile_handoff_card>虚构卡</evolving_profile_handoff_card>', {}))
    reached, rows = _run_hook(monkeypatch, tmp_path, HANDBACK, extra={'ep_post_compact': {'post_compact': True}})
    assert not reached  # the report is not a query
    assert rows[0]['prompt_origin'] == 'agent_generated'
    context = json.loads(capsys.readouterr().out)['hookSpecificOutput']['additionalContext']
    assert '虚构卡' in context and '示例报告' not in context


def test_user_prompt_still_runs_selection(monkeypatch, tmp_path):
    reached, rows = _run_hook(monkeypatch, tmp_path, '继续修改讲座，保留论点。')
    assert reached and rows[0]['prompt_origin'] == 'user_direct'
