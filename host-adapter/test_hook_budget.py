"""宿主总时限：预算扣减、看门狗、钩子在时限内必有输出，且没查成时明说。"""
import io
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import recall
from lib import hook_budget as hb

HERE = Path(__file__).resolve().parent


def test_budget_per_host_stays_under_the_hosts_own_kill_time():
    # 宿主（或桥接内层）杀进程的时间：Codex 30/15、Antigravity 25/12、Claude 60/8 秒
    for host, recall_kill, session_kill in (('codex', 30, 15), ('antigravity', 25, 12), ('claude-desktop', 60, 8)):
        assert hb.budget_seconds(host) < recall_kill - 2
        assert hb.budget_seconds(host, 'session') < session_kill - 1


def test_environment_overrides_and_zero_turns_it_off(monkeypatch):
    monkeypatch.setenv(hb.ENV_BUDGET, '7')
    assert hb.budget_seconds('codex') == 7
    monkeypatch.setenv(hb.ENV_BUDGET, '0')
    assert not hb.budget_seconds('codex')


def test_request_timeout_is_capped_by_what_is_left():
    now = [0.0]
    budget = hb.HookBudget(24, started=0.0, clock=lambda: now[0])
    assert budget.cap(12) == 12
    now[0] = 15.0
    assert 1 <= budget.cap(12) < 9
    now[0] = 23.5
    assert budget.cap(12) == 0
    assert hb.HookBudget(None).cap(12) == 12


@pytest.mark.parametrize('error,state', [
    (TimeoutError('x'), 'timeout'), (RuntimeError('HTTP 504: recall deadline: 0.4s left'), 'timeout'),
    (OSError('timed out'), 'timeout'), (ConnectionRefusedError('refused'), 'unavailable')])
def test_failure_is_named_for_the_model(error, state):
    assert recall.failure_state(error) == state
    notice = recall.recall_status_notice(state)
    assert '不代表没有记录' in notice and 'recall' in notice


def test_service_down_still_delivers_guidance_and_says_so(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(recall, 'load_config', lambda: {'autoRecall': True, 'agentOwnedGuidance': True,
                                                        'promptIngressAuditPath': str(tmp_path / 'ingress.jsonl')})
    monkeypatch.setattr(recall, 'ham_emit', lambda *a, **k: {'capture_durable': True})
    monkeypatch.setattr(recall, 'route_requires_ep_history', lambda *a, **k: True)
    monkeypatch.setattr(recall, 'record_memory_route_probe', lambda *a, **k: {}, raising=False)
    monkeypatch.setattr(recall, 'prepare_agent_owned_entry', lambda *a, **k: {
        'context': '<evolving_profile_guidance_entry version="v">\n- 硬约束 p1：虚构约束\n</evolving_profile_guidance_entry>', 'receipt': {}})

    def down(*a, **k):
        raise RuntimeError('api down')
    monkeypatch.setattr(recall, 'get_api_url', down)
    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps({'prompt': '以前关于备份的决定是什么？', 'session_id': 's', 'cwd': '/fixture'})))
    recall.main()
    context = json.loads(capsys.readouterr().out)['hookSpecificOutput']['additionalContext']
    assert '虚构约束' in context and '<ep_recall_status state="unavailable">' in context


WATCHDOG = '''
import sys, time
sys.path.insert(0, {here!r})
import recall
from lib.hook_budget import HookBudget
recall._RUN_AS_HOOK = True
recall.ENTRY_GUIDANCE_CONTEXT = '<evolving_profile_guidance_entry version="v">\\n- 硬约束 p1：虚构约束\\n</evolving_profile_guidance_entry>'
recall.HOOK_BUDGET = HookBudget(0.3)
recall.HOOK_BUDGET.watch(recall.emit_deadline_fallback)
{body}
'''


def run_hook(body, tmp_path):
    env = {**os.environ, 'EVOLVING_PROFILE_STATE_ROOT': str(tmp_path), 'HOME': str(tmp_path), 'EVOLVING_PROFILE_HOST_ID': 'codex'}
    started = time.monotonic()
    done = subprocess.run([sys.executable, '-c', textwrap.dedent(WATCHDOG).format(here=str(HERE), body=body)],
                          capture_output=True, text=True, timeout=30, env=env)
    return done, time.monotonic() - started


def test_watchdog_answers_for_a_stuck_hook_and_ends_the_process(tmp_path):
    done, elapsed = run_hook('time.sleep(25)', tmp_path)
    assert done.returncode == 0 and elapsed < 15
    context = json.loads(done.stdout)['hookSpecificOutput']['additionalContext']
    assert '虚构约束' in context and '本轮记忆召回超时，不代表没有记录' in context


def test_only_one_answer_is_ever_written(tmp_path):
    done, _ = run_hook("recall.emit_hook_output('正常结果'); time.sleep(1.2); recall.emit_hook_output('迟到')", tmp_path)
    assert done.returncode == 0
    context = json.loads(done.stdout)['hookSpecificOutput']['additionalContext']  # 两份 JSON 会解析失败
    assert '正常结果' in context and 'ep_recall_status' not in context
