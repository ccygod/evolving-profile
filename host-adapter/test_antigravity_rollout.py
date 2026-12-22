import json
import os
import time
import uuid

from lib import antigravity_rollout as agy
from lib.scenario_source import read_session_source


def transcript(brain, entries, sid=None, age=3600):
    sid = sid or str(uuid.uuid4())
    path = brain / sid / '.system_generated' / 'logs' / 'transcript.jsonl'
    path.parent.mkdir(parents=True)
    path.write_text(''.join(json.dumps(e, ensure_ascii=False) + '\n' for e in entries), encoding='utf-8')
    old = time.time() - age
    os.utime(path, (old, old))
    return sid, path


def step(i, kind, source, content=None, **extra):
    row = {'step_index': i, 'type': kind, 'source': source, 'status': 'DONE',
           'created_at': f'2026-12-09T08:{i:02d}:00Z', **extra}
    if content is not None:
        row['content'] = content
    return row


CONVERSATION = [
    step(0, 'USER_INPUT', 'USER_EXPLICIT', '<USER_REQUEST>\n把宣传册的 logo 换成华科远建\n</USER_REQUEST>\n<ADDITIONAL_METADATA>cwd</ADDITIONAL_METADATA>'),
    step(1, 'SYSTEM_MESSAGE', 'SYSTEM_SDK', '<evolving_profile_memory_use_instruction/> injected by a hook'),
    step(2, 'PLANNER_RESPONSE', 'MODEL', '我先看一下现有文件。', thinking='private reasoning',
         tool_calls=[{'name': 'view_file', 'args': {'Path': '"/Users/x/Documents/Codex/2026-12-09/brochure/a.pdf"'}}]),
    step(3, 'GENERIC', 'MODEL', 'tool output that must not become a message'),
    step(4, 'PLANNER_RESPONSE', 'MODEL', 'logo 已替换，封面改为公司介绍。'),
    step(5, 'CHECKPOINT', 'SYSTEM', '# Resuming from a compaction\nsummary text'),
    step(6, 'ERROR_MESSAGE', 'SYSTEM', error='stream idle timeout'),
    step(7, 'USER_INPUT', 'USER_EXPLICIT', '<USER_REQUEST>再导出一版 PDF</USER_REQUEST>'),
    step(8, 'PLANNER_RESPONSE', 'MODEL', '已导出 brochure-v2.pdf。'),
]


def test_a_settled_transcript_becomes_a_rollout_the_summary_reader_accepts(tmp_path):
    sid, _ = transcript(tmp_path / 'brain', CONVERSATION)
    root = tmp_path / 'rollouts'
    assert agy.sync(tmp_path / 'brain', root) == {'written': 1}
    source = read_session_source(sid, root, max_chars=100000)
    assert source['status'] == 'complete'
    assert [(m['role'], m['text']) for m in source['messages']] == [
        # interim progress lines are 'commentary' and, as for Codex, not part of the summary source
        ('user', '把宣传册的 logo 换成华科远建'),
        ('assistant', 'logo 已替换，封面改为公司介绍。'),
        ('user', '再导出一版 PDF'),
        ('assistant', '已导出 brochure-v2.pdf。')]
    text = ''.join(p.read_text(encoding='utf-8') for p in root.rglob('rollout-*.jsonl'))
    for dropped in ('private reasoning', 'tool output', 'Resuming from a compaction', 'injected by a hook', 'ADDITIONAL_METADATA'):
        assert dropped not in text


def test_the_answer_of_a_turn_is_its_last_visible_reply_and_the_project_comes_from_tool_paths(tmp_path):
    sid, _ = transcript(tmp_path / 'brain', CONVERSATION)
    root = tmp_path / 'rollouts'
    agy.sync(tmp_path / 'brain', root)
    rows = [json.loads(line) for line in next(root.rglob('rollout-*.jsonl')).read_text(encoding='utf-8').splitlines()]
    assert rows[0]['type'] == 'session_meta' and rows[0]['payload']['id'] == sid
    phases = [r['payload'].get('phase') for r in rows if r['payload'].get('role') == 'assistant']
    assert phases == ['commentary', 'final_answer', 'final_answer']
    assert rows[0]['payload']['cwd'].endswith('/Documents/Codex/2026-12-09/brochure') or rows[0]['payload']['cwd'] == ''


def test_unchanged_transcripts_yield_identical_bytes(tmp_path):
    transcript(tmp_path / 'brain', CONVERSATION)
    root = tmp_path / 'rollouts'
    agy.sync(tmp_path / 'brain', root)
    first = next(root.rglob('rollout-*.jsonl')).read_bytes()
    assert agy.sync(tmp_path / 'brain', root) == {'unchanged': 1}
    assert next(root.rglob('rollout-*.jsonl')).read_bytes() == first


def test_a_conversation_still_being_written_is_left_alone(tmp_path):
    transcript(tmp_path / 'brain', CONVERSATION, age=10)
    root = tmp_path / 'rollouts'
    assert agy.sync(tmp_path / 'brain', root) == {'settling': 1}
    assert not list(root.rglob('rollout-*.jsonl'))


def test_a_subagent_run_without_user_input_is_skipped(tmp_path):
    transcript(tmp_path / 'brain', [step(0, 'PLANNER_RESPONSE', 'MODEL', '子任务完成')])
    root = tmp_path / 'rollouts'
    assert agy.sync(tmp_path / 'brain', root) == {'skipped_no_user_input': 1}


def test_a_grown_transcript_rewrites_its_own_rollout_in_place(tmp_path):
    sid, path = transcript(tmp_path / 'brain', CONVERSATION)
    root = tmp_path / 'rollouts'
    agy.sync(tmp_path / 'brain', root)
    with path.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(step(9, 'USER_INPUT', 'USER_EXPLICIT', '<USER_REQUEST>谢谢</USER_REQUEST>')) + '\n')
        stream.write(json.dumps(step(10, 'PLANNER_RESPONSE', 'MODEL', '不客气')) + '\n')
    old = time.time() - 3600
    os.utime(path, (old, old))
    assert agy.sync(tmp_path / 'brain', root) == {'written': 1}
    assert len(list(root.rglob('rollout-*.jsonl'))) == 1
    assert read_session_source(sid, root, max_chars=100000)['messages'][-1]['text'] == '不客气'


def test_the_kill_switch_stops_every_write(tmp_path, monkeypatch):
    transcript(tmp_path / 'brain', CONVERSATION)
    off = tmp_path / 'rollout.off'
    off.write_text('')
    monkeypatch.setattr(agy, 'OFF', off)
    assert agy.sync(tmp_path / 'brain', tmp_path / 'rollouts') == {'disabled_by_switch': 1}
    assert not (tmp_path / 'rollouts').exists()


def test_only_explicit_user_input_is_a_request_and_leading_ep_blocks_are_stripped(tmp_path):
    block = '<evolving_profile_memories check_id="chk-9">\n偏好：表格\n</evolving_profile_memories>'
    entries = [
        step(0, 'USER_INPUT', 'USER_EXPLICIT', f'<USER_REQUEST>\n{block}\n把封面换成蓝色\n</USER_REQUEST>'),
        step(1, 'PLANNER_RESPONSE', 'MODEL', '封面已换成蓝色。'),
        step(2, 'USER_INPUT', 'SYSTEM', '<USER_REQUEST>\n系统代发的假请求\n</USER_REQUEST>'),
        step(3, 'PLANNER_RESPONSE', 'MODEL', '收到。'),
        step(4, 'USER_INPUT', 'USER_EXPLICIT', f'<USER_REQUEST>\n{block}\n</USER_REQUEST>'),
    ]
    sid, _ = transcript(tmp_path / 'brain', entries)
    root = tmp_path / 'rollouts'
    assert agy.sync(tmp_path / 'brain', root) == {'written': 1}
    text = ''.join(p.read_text(encoding='utf-8') for p in root.rglob('rollout-*.jsonl'))
    assert '把封面换成蓝色' in text
    assert 'evolving_profile_memories' not in text and '系统代发的假请求' not in text


def test_the_uncut_transcript_is_read_when_present_and_the_ordinary_one_otherwise(tmp_path):
    brain, root = tmp_path / 'brain', tmp_path / 'rollouts'
    cut = [step(0, 'USER_INPUT', 'USER_EXPLICIT', '<USER_REQUEST>写方案</USER_REQUEST>'),
           step(1, 'PLANNER_RESPONSE', 'MODEL', '第一段\n<truncated 900 bytes>')]
    full = [cut[0], step(1, 'PLANNER_RESPONSE', 'MODEL', '第一段，第二段，第三段')]
    sid, path = transcript(brain, cut)
    assert agy.sync(brain, root) == {'written': 1}
    beside = path.with_name('transcript_full.jsonl')
    beside.write_text(''.join(json.dumps(e, ensure_ascii=False) + '\n' for e in full), encoding='utf-8')
    os.utime(beside, (time.time() - 3600,) * 2)
    assert agy.sync(brain, root) == {'written': 1}          # one rollout per conversation, now with the whole answer
    files = list(root.rglob('rollout-*.jsonl'))
    text = files[0].read_text(encoding='utf-8')
    assert len(files) == 1 and '第三段' in text and '<truncated' not in text
    beside.write_text('')
    assert agy.find_transcripts(brain) == [path]
