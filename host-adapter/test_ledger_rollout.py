import json
import time
import uuid
from datetime import datetime, timedelta, timezone

from lib import ledger_rollout as lr
from lib.scenario_source import read_session_source

OLD = datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc)


def event(role, body, minutes, project=None):
    at = OLD + timedelta(minutes=minutes)
    return {'role': role, 'body': body, 'occurred_at': at, 'ingested_at': at, 'project_path': project}


DIALOGUE = [
    event('assistant', '上一会话遗留的答复', 0),
    event('user', '把实验台服务改到端口 8443', 1, '/Users/x/Projects/lab'),
    event('assistant', '我先看配置。', 2),
    event('assistant', '已改成 8443，测试通过。', 3),
    event('user', '日志目录换成 /var/log/lab', 4, '/Users/x/Projects/lab'),
    event('assistant', '日志目录已更换。', 5),
]


def test_ledger_sessions_become_rollouts_the_summary_reader_accepts(tmp_path):
    root = tmp_path / 'trae'
    assert lr.write_session('trae', '6af9a3db4b820b16adebfd06', DIALOGUE, root=root)['rollout'] == 'written'
    rid = lr.rollout_id('trae', '6af9a3db4b820b16adebfd06')
    source = read_session_source(rid, root, max_chars=100000)
    assert source['status'] == 'complete'
    assert [(m['role'], m['text']) for m in source['messages']] == [
        ('user', '把实验台服务改到端口 8443'), ('assistant', '已改成 8443，测试通过。'),
        ('user', '日志目录换成 /var/log/lab'), ('assistant', '日志目录已更换。')]
    meta = json.loads(next(root.rglob('rollout-*.jsonl')).read_text(encoding='utf-8').splitlines()[0])['payload']
    assert meta['original_session_id'] == '6af9a3db4b820b16adebfd06' and meta['cwd'] == '/Users/x/Projects/lab'
    assert meta['originator'] == 'trae'


def test_uuid_session_ids_are_kept_and_others_map_stably():
    sid = str(uuid.uuid4())
    assert lr.rollout_id('workbuddy', sid) == sid
    assert lr.rollout_id('doubao', '38459535957201410') == lr.rollout_id('doubao', '38459535957201410')
    assert lr.rollout_id('doubao', '38459535957201410') != lr.rollout_id('trae', '38459535957201410')


def test_an_unchanged_ledger_rewrites_nothing(tmp_path):
    root = tmp_path / 'workbuddy'
    lr.write_session('workbuddy', str(uuid.uuid4()), DIALOGUE, root=root)
    first = next(root.rglob('rollout-*.jsonl')).read_bytes()
    sid = json.loads(first.decode().splitlines()[0])['payload']['id']
    assert lr.write_session('workbuddy', sid, DIALOGUE, root=root)['rollout'] == 'unchanged'
    assert next(root.rglob('rollout-*.jsonl')).read_bytes() == first


def test_a_session_still_receiving_events_waits(tmp_path):
    fresh = DIALOGUE + [{**event('user', '再导出一版', 6), 'ingested_at': datetime.now(timezone.utc)}]
    assert lr.write_session('doubao', '1', fresh, root=tmp_path / 'd')['rollout'] == 'settling'
    assert not (tmp_path / 'd').exists()


def test_requests_without_any_answer_are_not_summarised(tmp_path):
    only_asks = [event('user', '你好', 1), event('user', '在吗', 2)]
    assert lr.write_session('trae', 'x', only_asks, root=tmp_path / 't')['rollout'] == 'skipped_no_answer'


def test_the_kill_switch_stops_every_write(tmp_path, monkeypatch):
    off = tmp_path / 'rollout.off'
    off.write_text('')
    monkeypatch.setattr(lr, 'OFF', off)
    assert lr.sync(object(), base=tmp_path) == {'disabled_by_switch': 1}


def test_workbuddy_teammate_runs_are_skipped_and_reports_are_not_requests(tmp_path):
    run = [event('user', '<teammate-message teammate_id="team-lead">写一篇文案</teammate-message>', 1),
           event('assistant', '已完成。', 2)]
    assert lr.write_session('workbuddy', str(uuid.uuid4()), run, root=tmp_path / 'w')['rollout'] == 'skipped_subagent'
    sid = str(uuid.uuid4())
    lead = DIALOGUE[1:4] + [event('user', '<teammate-message teammate_id="writer">文案已写好</teammate-message>', 4),
                            event('assistant', '收到，汇总如下。', 5)]
    assert lr.write_session('workbuddy', sid, lead, root=tmp_path / 'w')['rollout'] == 'written'
    source = read_session_source(sid, tmp_path / 'w', max_chars=100000)
    assert [m['role'] for m in source['messages']] == ['user', 'assistant']
    assert source['messages'][-1]['text'] == '收到，汇总如下。'


def test_leading_ep_blocks_left_in_old_events_do_not_reach_the_summary_source(tmp_path):
    block = '<evolving_profile_memories check_id="chk-9">\n偏好：表格\n</evolving_profile_memories>'
    dialogue = [event('user', block + '\n把端口改成 9000', 1), event('assistant', '已改。', 2),
                event('user', block, 3), event('assistant', '好的。', 4)]
    root = tmp_path / 'trae'
    assert lr.write_session('trae', 'abc', dialogue, root=root)['rollout'] == 'written'
    text = next(root.rglob('rollout-*.jsonl')).read_text(encoding='utf-8')
    assert '把端口改成 9000' in text and 'evolving_profile_memories' not in text


def test_a_request_another_agent_typed_is_labelled_for_the_summary(tmp_path):
    typed = [{**event('user', '把讲义做成演示文稿', 1), 'tool': {'entered_by': 'another_agent'}}, event('assistant', '已做好。', 2),
             event('user', '第三页换张图', 3), event('assistant', '已更换。', 4)]
    assert lr.write_session('doubao', '7', typed, root=tmp_path)['rollout'] == 'written'
    source = read_session_source(lr.rollout_id('doubao', '7'), tmp_path, max_chars=100000)
    asked = [m['text'] for m in source['messages'] if m['role'] == 'user']
    assert asked == [lr.TYPED_BY_AGENT + '把讲义做成演示文稿', '第三页换张图']


def test_a_turn_that_only_handed_over_files_has_an_answer(tmp_path):
    def delivery(minutes, *files):
        return {**event('assistant', None, minutes), 'tool': {'name': 'present_files', 'files': list(files)}}
    events = [event('user', '做一份示例', 1), delivery(2, '/demo/a.docx'), delivery(3, '/demo/b.docx'),
              event('user', '再改一下', 4), event('assistant', '改好了。', 5), delivery(6, '/demo/c.docx')]
    assert lr.write_session('doubao', '9', events, root=tmp_path / 'd')['rollout'] == 'written'
    rows = [json.loads(line)['payload'] for line in next((tmp_path / 'd').rglob('rollout-*.jsonl')).read_text(encoding='utf-8').splitlines()]
    answers = [r['content'][0]['text'] for r in rows if r.get('role') == 'assistant']
    assert answers == ['[交付文件，未附文字]\n/demo/a.docx\n/demo/b.docx', '改好了。']
