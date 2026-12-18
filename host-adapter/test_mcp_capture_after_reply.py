"""过程记忆轨迹捕获挪到回复之后（H 报告第 8 节 B、C）：回复先写出并 flush，捕获失败不影响回复，
async 模式下回复不等捕获；auto_promote 走限频入口；活动日志带 model_family。"""
import contextlib
import importlib
import io
import json
import time

import pytest


@pytest.fixture
def mcp(tmp_path, monkeypatch):
    module = importlib.import_module('evolving_profile_controller_mcp')
    monkeypatch.setattr(module.Path, 'home', lambda: tmp_path)
    monkeypatch.delenv('EVOLVING_PROFILE_STATE_ROOT', raising=False)
    monkeypatch.setattr(module, 'PROCESS_MEMORY_PATH', tmp_path / 'process.json')
    monkeypatch.setattr(module, 'runtime_disabled', lambda *_: None)
    monkeypatch.setattr(module, 'project_tool_review', lambda *_: {'status': 'disabled'})
    monkeypatch.delenv(module.CAPTURE_MODE_ENV, raising=False)
    (tmp_path / '.evolving-profile/audit').mkdir(parents=True)
    yield module
    module.drain_trajectory_captures(5)
    module.CURRENT_TOOL_CALL = None


class _Stdout(io.StringIO):
    flushed_text = None

    def flush(self):
        self.flushed_text = self.getvalue()
        super().flush()


def _reply(mcp, body, tool='read_source', args=None, error=None):
    mcp.CURRENT_TOOL_CALL = {'name': tool, 'arguments': args if args is not None else {'check_id': 'c1'}, 'tool_call_id': 'call-1'}
    out = _Stdout()
    with contextlib.redirect_stdout(out):
        if error is not None:
            mcp.reply(3, error=error)
        else:
            mcp.reply(3, {'content': [{'type': 'text', 'text': json.dumps(body)}], 'isError': False})
    return out


@pytest.mark.parametrize('mode', ['after_reply', 'async'])
def test_capture_runs_after_reply_is_flushed(mcp, monkeypatch, mode):
    monkeypatch.setenv(mcp.CAPTURE_MODE_ENV, mode)
    seen = {}
    holder = {}

    def fake_capture(tool, args, **kwargs):
        seen['stdout_when_captured'] = holder['out'].flushed_text
        seen['tool'] = tool

    monkeypatch.setattr(mcp, 'capture_tool_trajectory', fake_capture)
    holder['out'] = out = _Stdout()
    mcp.CURRENT_TOOL_CALL = {'name': 'read_source', 'arguments': {'check_id': 'c1'}, 'tool_call_id': 'call-1'}
    with contextlib.redirect_stdout(out):
        mcp.reply(3, {'content': [{'type': 'text', 'text': json.dumps({'status': 'observed'})}], 'isError': False})
    assert mcp.drain_trajectory_captures(5)
    assert seen['tool'] == 'read_source'
    assert '"id": 3' in (seen['stdout_when_captured'] or '')  # 捕获时回复已经写出并 flush


def test_legacy_before_reply_mode_keeps_old_order(mcp, monkeypatch):
    monkeypatch.setenv(mcp.CAPTURE_MODE_ENV, 'before_reply')
    seen = {}
    holder = {}
    monkeypatch.setattr(mcp, 'capture_tool_trajectory', lambda *a, **k: seen.setdefault('at', holder['out'].getvalue()))
    holder['out'] = out = _Stdout()
    mcp.CURRENT_TOOL_CALL = {'name': 'read_source', 'arguments': {'check_id': 'c1'}, 'tool_call_id': 'call-1'}
    with contextlib.redirect_stdout(out):
        mcp.reply(3, {'content': [{'type': 'text', 'text': json.dumps({'status': 'observed'})}], 'isError': False})
    assert seen['at'] == ''


def test_capture_failure_does_not_affect_reply(mcp, monkeypatch):
    monkeypatch.setenv(mcp.CAPTURE_MODE_ENV, 'after_reply')

    def boom(*_a, **_k):
        raise RuntimeError('disk full')

    monkeypatch.setattr(mcp, 'capture_tool_trajectory', boom)
    out = _reply(mcp, {'status': 'observed'})
    payload = json.loads(out.getvalue().splitlines()[0])
    assert payload['id'] == 3 and 'result' in payload


def test_async_reply_does_not_wait_for_slow_capture(mcp, monkeypatch):
    monkeypatch.setenv(mcp.CAPTURE_MODE_ENV, 'async')
    done = []
    monkeypatch.setattr(mcp, 'capture_tool_trajectory', lambda *a, **k: (time.sleep(0.6), done.append(1)))
    started = time.perf_counter()
    _reply(mcp, {'status': 'observed'})
    assert time.perf_counter() - started < 0.5
    assert mcp.drain_trajectory_captures(5) and done == [1]


def test_real_capture_after_reply_writes_trace_and_uses_rate_limited_promotion(mcp, tmp_path, monkeypatch):
    monkeypatch.setenv(mcp.CAPTURE_MODE_ENV, 'async')
    calls = []
    original = mcp.ProcessMemoryStore.auto_promote_if_due

    def spy(self, **kwargs):
        calls.append(kwargs)
        return original(self, **kwargs)

    monkeypatch.setattr(mcp.ProcessMemoryStore, 'auto_promote_if_due', spy)
    monkeypatch.setattr(mcp.ProcessMemoryStore, 'auto_promote_verified_process',
                        lambda self, **k: (_ for _ in ()).throw(AssertionError('unthrottled pass on the reply path')))
    monkeypatch.setenv('EVOLVING_PROFILE_PROCESS_AUTO_PROMOTE_MIN_INTERVAL', '3600')
    import lib.process_memory as pm
    pm._AUTO_PROMOTE_LAST_RUN[str(tmp_path / 'process.json')] = time.monotonic()  # 刚跑过：这次应被限频跳过
    _reply(mcp, {'status': 'observed', 'memory': {'id': 'm1'}})
    assert mcp.drain_trajectory_captures(5)
    trace = json.loads((tmp_path / 'process.json').read_text())['records'][0]
    assert trace['toolchain'] == ['read_source']
    assert calls and calls[0].get('limit') == 100


def test_activity_rows_carry_model_family(mcp, tmp_path, monkeypatch):
    monkeypatch.setattr(mcp, 'capture_tool_trajectory', lambda *a, **k: None)
    monkeypatch.setenv('EVOLVING_PROFILE_MODEL_ID', 'model-x')
    _reply(mcp, {'status': 'observed'})
    _reply(mcp, None, error={'code': -32000, 'message': 'boom'})
    rows = [json.loads(line) for line in (tmp_path / '.evolving-profile/audit/mcp-tool-activity.jsonl').read_text().splitlines()]
    assert [r.get('model_family') for r in rows] == ['model-x', 'model-x']
    monkeypatch.delenv('EVOLVING_PROFILE_MODEL_ID')
    assert mcp._model_family({'model': 'bound-model'}, {}) == 'bound-model'
    assert mcp._model_family({}, {'model_family': 'arg-model'}) == 'arg-model'
    assert mcp._model_family(None, None) == 'unknown'


def _capture_audit_rows(tmp_path):
    path = tmp_path / '.evolving-profile/audit/mcp-trajectory-capture.jsonl'
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()] if path.exists() else []


def test_failed_background_capture_leaves_an_audit_line_without_content(mcp, tmp_path, monkeypatch):
    """复审三级 8：后台捕获吞掉的异常记一行（数量与原因类别），不含轨迹正文。"""
    def boom(*args, **kwargs):
        raise ValueError('虚构的轨迹正文不应出现在审计里')
    monkeypatch.setattr(mcp, 'capture_tool_trajectory', boom)
    mcp._enqueue_capture('read_source', {'query': '虚构参数'})
    assert mcp.drain_trajectory_captures(5)
    rows = [r for r in _capture_audit_rows(tmp_path) if r['event'] == 'capture_failed']
    assert len(rows) == 1 and rows[0]['count'] == 1 and rows[0]['error_type'] == 'ValueError' and rows[0]['tool'] == 'read_source'
    assert '虚构' not in json.dumps(rows, ensure_ascii=False)


def test_drain_timeout_records_how_many_captures_were_left(mcp, tmp_path, monkeypatch):
    import threading
    gate = threading.Event()
    monkeypatch.setattr(mcp, 'capture_tool_trajectory', lambda *a, **k: gate.wait(5))
    mcp._enqueue_capture('read_source', {})
    mcp._enqueue_capture('read_source', {})
    assert mcp.drain_trajectory_captures(0.05) is False
    gate.set()
    rows = [r for r in _capture_audit_rows(tmp_path) if r['event'] == 'drain_timeout']
    assert len(rows) == 1 and rows[0]['pending'] == 2 and rows[0]['reason'] == 'process_exit_before_capture_finished'
    assert mcp.drain_trajectory_captures(5)
