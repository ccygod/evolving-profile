"""分叉会话带过来的历史不再重复入库；分叉之后的新消息一条都不能少（样例全为虚构）。

走真实链路：Claude 转录 -> hook_bridge_desktop.normalize_transcript -> retain.py（子进程）-> 本地队列。
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "claude-code"))
import hook_bridge_desktop as bridge  # noqa: E402

PARENT, FORK, FORK2 = ("%s0000000-0000-4000-8000-00000000000%s" % (c, c) for c in "123")


class Chat:
    """One user's Claude home: transcripts on disk, one retain queue."""

    def __init__(self, root, monkeypatch):
        self.root, self.home, self.n = root, root / "home", 0
        state = self.home / ".evolving-profile"
        state.mkdir(parents=True)
        self.queue = root / "queue.json"
        (state / "codex.json").write_text(json.dumps({
            "autoRetain": True, "backgroundRetainWorkerEnabled": True, "bankId": "bank-x", "dynamicBankId": False,
            "retainQueuePath": str(self.queue), "retainTokenThreshold": 12000, "memoryEffectivenessEnabled": False,
            "taskHandoffEnabled": False, "scenarioCompletionGateEnabled": False}), encoding="utf-8")
        monkeypatch.setattr(bridge, "TRANSCRIPTS", root / "transcripts")
        monkeypatch.setattr(bridge, "LOG", root / "log")
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith(("EP_", "EVOLVING_PROFILE", "HINDSIGHT"))},
                    "HOME": str(self.home), "EVOLVING_PROFILE_STATE_ROOT": str(state)}

    def path(self, sid):
        return self.root / ("%s.jsonl" % sid)

    def entry(self, sid, role, text, **more):
        self.n += 1
        return {"type": role, "uuid": "e%04d" % self.n, "sessionId": sid, "timestamp": "2026-12-20T10:%02d:%02d.000Z" % divmod(self.n, 60),
                "message": {"role": role, "content": text}, **more}

    def say(self, sid, *pairs):
        with self.path(sid).open("a", encoding="utf-8") as fh:
            for ask, answer in pairs:
                fh.write(json.dumps(self.entry(sid, "user", ask), ensure_ascii=False) + "\n")
                fh.write(json.dumps(self.entry(sid, "assistant", answer), ensure_ascii=False) + "\n")

    def fork(self, source, target, lines=None):
        rows = self.path(source).read_text(encoding="utf-8").splitlines()[:lines]
        self.path(target).write_text("\n".join(rows) + "\n", encoding="utf-8")

    def stop(self, sid, **env):
        """The Stop hook; returns the message texts it queued."""
        before = {i["id"] for i in self.items()}
        stored, _n, _state = bridge.normalize_transcript(str(self.path(sid)), sid)
        done = subprocess.run([sys.executable, str(HERE / "retain.py")], text=True, capture_output=True, env={**self.env, **env}, timeout=60,
                              input=json.dumps({"session_id": sid, "transcript_path": stored, "cwd": "/work", "hook_event_name": "Stop"}))
        assert done.returncode == 0 and "Unexpected error" not in done.stderr, done.stderr
        return ["".join(b.get("text", "") if isinstance(b, dict) else b for b in m["content"])
                for i in self.items() if i["id"] not in before for m in i["source_messages"]]

    def state(self):
        return json.loads(self.queue.read_text(encoding="utf-8")) if self.queue.exists() else {}

    def items(self):
        return self.state().get("items", [])


@pytest.fixture
def chat(tmp_path, monkeypatch):
    return Chat(tmp_path, monkeypatch)


OLD = [("先把周报模板定下来", "模板已定，共三节。"), ("第二节改成表格", "第二节已改成表格。"), ("继续", "第三节也写好了。")]
OLD_TEXTS = [t for pair in OLD for t in pair]
NEW = [("换个思路，改做海报", "海报草稿已出。")]


def test_a_first_capture_sends_everything(chat):
    chat.say(PARENT, *OLD)
    assert chat.stop(PARENT) == OLD_TEXTS


def test_a_fork_sends_only_what_was_said_after_it(chat):
    chat.say(PARENT, *OLD)
    chat.stop(PARENT)
    chat.fork(PARENT, FORK)
    chat.say(FORK, *NEW)
    assert chat.stop(FORK) == list(NEW[0])
    assert chat.state()["inherited_skipped"][FORK]["messages"] == 6
    chat.say(FORK, ("海报再亮一点", "已调亮。"))
    assert chat.stop(FORK) == ["海报再亮一点", "已调亮。"]
    assert chat.stop(FORK) == []


def test_continue_said_again_after_the_fork_is_a_new_message(chat):
    chat.say(PARENT, *OLD)
    chat.stop(PARENT)
    chat.fork(PARENT, FORK)
    chat.say(FORK, ("继续", "接着做了第四节。"))
    assert chat.stop(FORK) == ["继续", "接着做了第四节。"]


def test_history_its_own_session_never_sent_is_sent_by_the_fork(chat):
    chat.say(PARENT, *OLD)                          # no Stop ran there (hooks were off)
    chat.fork(PARENT, FORK)
    chat.say(FORK, *NEW)
    assert chat.stop(FORK) == OLD_TEXTS + list(NEW[0])


def test_the_part_the_parent_had_not_sent_yet_goes_with_the_fork(chat):
    chat.say(PARENT, *OLD[:2])
    chat.stop(PARENT)
    chat.say(PARENT, OLD[2])                        # said, not captured when the fork stops
    chat.fork(PARENT, FORK)
    chat.say(FORK, *NEW)
    assert chat.stop(FORK) == list(OLD[2]) + list(NEW[0])


def test_a_new_answer_to_a_copied_question_goes_with_its_question(chat):
    chat.say(PARENT, *OLD)
    chat.stop(PARENT)
    chat.fork(PARENT, FORK, lines=5)                # forked before the answer to the third request
    with chat.path(FORK).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(chat.entry(FORK, "assistant", "换一种写法的第三节。"), ensure_ascii=False) + "\n")
    assert chat.stop(FORK) == ["继续", "换一种写法的第三节。"]


def test_a_fork_of_a_fork(chat):
    chat.say(PARENT, *OLD)
    chat.stop(PARENT)
    chat.fork(PARENT, FORK)
    chat.say(FORK, *NEW)
    chat.stop(FORK)
    chat.fork(FORK, FORK2)
    chat.say(FORK2, ("再来一版竖的", "竖版已出。"))
    assert chat.stop(FORK2) == ["再来一版竖的", "竖版已出。"]
    assert chat.state()["inherited_skipped"][FORK2]["from"] == [PARENT, FORK]


def test_compaction_does_not_hide_or_repeat_anything(chat):
    chat.say(PARENT, *OLD)
    chat.stop(PARENT)
    chat.fork(PARENT, FORK)
    with chat.path(FORK).open("a", encoding="utf-8") as fh:
        for row in ({"type": "system", "subtype": "compact_boundary", "sessionId": FORK, "uuid": "b1"},
                    chat.entry(FORK, "user", "This session is being continued from a previous conversation that ran out.", isCompactSummary=True)):
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    chat.say(FORK, *NEW)
    assert chat.stop(FORK) == list(NEW[0])
    chat.say(PARENT, ("父会话接着聊", "好的，接着。"))
    assert chat.stop(PARENT) == ["父会话接着聊", "好的，接着。"]


def test_the_switch_sends_copies_again(chat):
    chat.say(PARENT, *OLD)
    chat.stop(PARENT)
    chat.fork(PARENT, FORK)
    chat.say(FORK, *NEW)
    for path in chat.root.glob("queue.json*"):      # the 24-hour content check would hide the repeat
        state = json.loads(path.read_text(encoding="utf-8")) if path.name == "queue.json" else None
        if state:
            path.write_text(json.dumps({**state, "recent_content_hashes": {}, "items": []}), encoding="utf-8")
    assert chat.stop(FORK, EP_RETAIN_SKIP_INHERITED="0") == OLD_TEXTS + list(NEW[0])


def test_an_assignment_from_another_session_is_not_the_persons_testimony(chat):
    chat.say(FORK, ("Background (from the session that started this one):\n背景说明\n\n把脚本跑一遍", "跑完了。"))
    chat.stop(FORK)
    first = chat.items()[0]["source_messages"][0]["source_record"]
    assert first["entered_by"] == "agent"
    assert first["original_message_quoted_ranges"] == [[0, first["original_message_length"]]]


def test_sentences_the_app_sends_keep_their_place_but_are_not_the_persons(chat):
    """The cursor is a position: dropping a row would push an older session's cursor past a message not sent yet."""
    chat.say(PARENT, ("先写第一节", "第一节好了。"), ("[Request interrupted by user]", "已停下。"), ("改写第二节", "第二节好了。"))
    records = bridge_records(chat.path(PARENT))
    assert [r["content"] for r in records if r["role"] == "user"] == ["先写第一节", "[Request interrupted by user]", "改写第二节"]
    assert [r.get("origin") for r in records if r["role"] == "user"] == [None, "host", None]
    import desktop_rollout
    assert [t for role, t, _ts in desktop_rollout.read_messages(chat.path(PARENT)) if role == "user"] == ["先写第一节", "改写第二节"]
    chat.stop(PARENT)
    marked = [m["source_record"].get("entered_by") for i in chat.items() for m in i["source_messages"] if m["role"] == "user"]
    assert marked == [None, "host", None]


def bridge_records(path):
    import desktop_rollout
    return desktop_rollout.read_records(path)
