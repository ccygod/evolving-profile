"""B7 结果信号表：规则、增量幂等、查询与根因接口（构造数据，不读真实转录）。"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
for _p in (str(HERE), str(HERE / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import outcome_signals as osig  # noqa: E402

T0 = "2026-12-16T10:00:00+00:00"


def _at(minutes: float) -> str:
    import datetime as dt
    return (dt.datetime.fromisoformat(T0) + dt.timedelta(minutes=minutes)).isoformat()


class Builder:
    def __init__(self, host="claude-code", sid="s-1"):
        self.rows, self.host, self.sid, self.n = [], host, sid, 0

    def _add(self, et, minutes, body=None, tool=None):
        self.n += 1
        self.rows.append({"host": self.host, "session_id": self.sid, "event_type": et, "occurred_at": _at(minutes),
                          "body": body, "tool": tool, "source_uri": "/x/s.jsonl", "source_locator": str(self.n),
                          "project_path": "/nonexistent/repo", "turn_key": None})
        return self

    def user(self, m, text):
        return self._add("user_message", m, text)

    def say(self, m, text):
        return self._add("assistant_message", m, text)

    def call(self, m, cid, name, target):
        return self._add("tool_call", m, tool={"name": name, "call_id": cid, "target": target})

    def result(self, m, cid, ok, error_class=None, error_head=""):
        return self._add("tool_result", m, tool={"call_id": cid, "ok": ok, "error_class": error_class, "error_head": error_head})

    def session(self):
        return osig.build_session(self.rows)


def _types(signals):
    return [s["type"] for s in signals]


def test_test_failure_and_recovery():
    b = Builder().user(0, "帮我修一下这个单测失败的问题，谢谢")
    b.call(1, "c1", "Bash", "cd repo && python3 -m pytest -q").result(2, "c1", False, "test_fail", "1 failed")
    b.call(3, "c2", "Edit", "/repo/a.py").result(3.5, "c2", True)
    b.call(4, "c3", "Bash", "python3 -m pytest -q").result(5, "c3", True).say(6, "修好了，测试已通过。")
    sig = osig.coding_signals(b.session(), git_lookup=lambda *a: None)
    assert _types(sig) == ["test_failed", "test_recovered"]
    assert sig[0]["evidence"]["recovered"] is True and sig[0]["confidence"] == osig.HIGH
    assert sig[1]["evidence"]["failed_signal"] == sig[0]["id"]


def test_lint_and_build_kinds_and_non_test_commands():
    assert osig.command_kind("ruff check .") == "lint"
    assert osig.command_kind("npm run build") == "build"
    assert osig.command_kind("which -a python3 pytest") is None
    assert osig.command_kind("python3 -c 'import pytest'") is None
    assert osig.command_kind("FOO=1 pytest -x") == "test"


def test_silent_failure_vs_admitted_failure_and_benign_errors():
    silent = Builder().user(0, "运行一下部署脚本然后告诉我结果")
    silent.call(1, "c1", "Bash", "./deploy.sh").result(2, "c1", False, "other", "permission denied")
    silent.say(3, "已完成部署。")
    assert "silent_failure" in _types(osig.coding_signals(silent.session(), git_lookup=lambda *a: None))
    admitted = Builder().user(0, "运行一下部署脚本然后告诉我结果")
    admitted.call(1, "c1", "Bash", "./deploy.sh").result(2, "c1", False, "other", "permission denied")
    admitted.say(3, "部署失败：权限不足，需要你授权。")
    assert "silent_failure" not in _types(osig.coding_signals(admitted.session(), git_lookup=lambda *a: None))
    benign = Builder().user(0, "改一下配置文件里的端口号")
    benign.call(1, "c1", "Edit", "/a.json").result(2, "c1", False, "other", "No changes to make: old_string and new_string are exactly the same")
    benign.say(3, "已完成。")
    assert osig.coding_signals(benign.session(), git_lookup=lambda *a: None) == []
    fixed = Builder().user(0, "运行一下部署脚本然后告诉我结果")
    fixed.call(1, "c1", "Bash", "./deploy.sh").result(2, "c1", False, "other", "x")
    fixed.call(3, "c2", "Bash", "chmod +x deploy.sh && ./deploy.sh").result(4, "c2", True).say(5, "已完成。")
    assert "silent_failure" not in _types(osig.coding_signals(fixed.session(), git_lookup=lambda *a: None))


def test_cross_turn_edit_churn_and_single_turn_is_not_churn():
    b = Builder()
    for turn in range(3):
        b.user(turn * 10, f"第{turn}次：把这个页面的布局再调整一下")
        for k in range(2):
            b.call(turn * 10 + 1 + k, f"c{turn}{k}", "Edit", "/repo/page.tsx").result(turn * 10 + 1.5 + k, f"c{turn}{k}", True)
    churn = [s for s in osig.coding_signals(b.session(), git_lookup=lambda *a: None) if s["type"] == "edit_churn"]
    assert len(churn) == 1 and churn[0]["evidence"]["turns"] == [0, 1, 2] and churn[0]["turn_index"] == 2
    one = Builder().user(0, "重构这个模块")
    for k in range(12):
        one.call(1 + k, f"c{k}", "Edit", "/repo/big.py").result(1.2 + k, f"c{k}", True)
    assert osig.coding_signals(one.session(), git_lookup=lambda *a: None) == []
    patch = osig.edited_files("apply_patch", "*** Begin Patch\n*** Update File: src/a.py\n@@\n*** Add File: b.md\n")
    assert patch == ["src/a.py", "b.md"]


def test_revert_within_14_days_and_discard(tmp_path):
    b = Builder().user(0, "把刚才那个提交撤掉")
    b.call(1, "c1", "Bash", f"cd {tmp_path} && git revert --no-edit abc1234").result(2, "c1", True)
    b.call(3, "c2", "Bash", "git checkout -- src/a.py").result(4, "c2", True)
    seen = []
    sig = osig.coding_signals(b.session(), git_lookup=lambda repo, sha, at: seen.append(repo) or 2.0)
    assert _types(sig) == ["commit_reverted", "change_discarded"]
    assert sig[0]["confidence"] == osig.HIGH and seen == [str(tmp_path)]
    old = osig.coding_signals(b.session(), git_lookup=lambda *a: 40.0)
    assert _types(old) == ["change_discarded"]  # 超过 14 天的 revert 不算"刚做的改动被撤销"


def test_dialog_signals_reuse_friction_rules():
    b = Builder()
    b.user(0, "帮我写一份项目申报书的提纲").say(1, "好的，提纲如下……")
    b.user(2, "你这个写得有问题，太空了，重新写").say(3, "重写如下……")
    b.user(4, "不对").say(5, "抱歉，再改……")
    b.user(6, "很好，谢谢").say(7, "不客气")
    b.user(8, "帮我查一下明天天津到北京的高铁车次").say(9, "我查到如下车次……")
    b.user(9.5, "帮我查一下明天北京到天津的高铁车次和票价")
    sig = osig.dialog_signals(b.session())
    by = {s["type"]: s for s in sig}
    assert set(by) == {"correction", "explicit_negative", "explicit_positive", "reask"}
    assert by["correction"]["turn_index"] == 0 and by["correction"]["evidence"]["evidence_turn"] == 1
    assert by["explicit_negative"]["turn_index"] == 1
    assert by["reask"]["evidence"]["similarity"] >= 0.4
    assert "text" not in json.dumps(by["correction"]["evidence"])  # 只存指针，不存原话


def test_no_false_correction_for_plain_no_need():
    b = Builder().user(0, "讲讲这个流程").say(1, "流程是……")
    b.user(2, "你再讲一下整个流程，你不用写得太细").say(3, "好的")
    assert osig.dialog_signals(b.session()) == []


def test_store_is_idempotent_preserves_root_cause_and_queries(tmp_path):
    conn = osig.connect(tmp_path / "s.sqlite")
    b = Builder().user(0, "帮我写一份提纲给领导看").say(1, "提纲……").user(2, "你这个写得有问题，太空了")
    session = b.session()
    signals = osig.dialog_signals(session)
    fp = signals[0]["prompt_fingerprint"]
    assert osig.bind_check_ids(signals, {("s-1", fp): "chk-1"}) == 1
    osig.store_file_signals(conn, "/x/s.jsonl", signals)
    sid = signals[0]["id"]
    assert osig.set_root_cause(conn, sid, "rule_missing", note="测试")
    with pytest.raises(ValueError):
        osig.set_root_cause(conn, sid, "whatever")
    osig.store_file_signals(conn, "/x/s.jsonl", osig.dialog_signals(session))  # 重跑
    rows = osig.query(conn, check_id="chk-1")
    assert len(rows) == 1 and rows[0]["root_cause"] == "rule_missing" and rows[0]["evidence"]["pattern"]
    assert osig.query(conn, session_id="s-1", since="2026-12-16T00:00", until="2026-12-17")[0]["id"] == sid
    assert osig.query(conn, since="2026-12-17") == []
    osig.store_file_signals(conn, "/x/s.jsonl", [])  # 来源里信号消失：有根因的保留
    assert len(osig.query(conn)) == 1
    assert osig.summary(conn)["with_check_id"] == 1


def test_ingress_index(tmp_path):
    path = tmp_path / "prompt-ingress.jsonl"
    fp = osig.prompt_fingerprint("你好  世界")
    path.write_text(json.dumps({"at": T0, "session_id": "s", "prompt_fingerprint": fp, "hook_invocation_id": "h1"}) + "\nbad\n")
    assert osig.ingress_index(path) == {("s", fp): "h1"}
    assert fp == hashlib.sha256("你好 世界".encode()).hexdigest()[:16]


@pytest.mark.skipif(osig.events_dir() is None, reason="事件台账适配器目录不在（安装布局不含 events/）")
def test_extract_from_claude_native_file_is_incremental(tmp_path):
    native = tmp_path / "projects" / "p"
    native.mkdir(parents=True)
    sid = "11111111-2222-3333-4444-555555555555"

    def row(kind, content, ts, uuid):
        return json.dumps({"type": kind, "sessionId": sid, "uuid": uuid, "timestamp": ts, "cwd": "/nonexistent",
                           "message": {"role": kind, "content": content}})
    lines = [
        row("user", "帮我跑一下单元测试看看哪里坏了", "2026-12-16T10:00:00Z", "u1"),
        row("assistant", [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "python3 -m pytest -q"}}], "2026-12-16T10:00:05Z", "a1"),
        row("user", [{"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "1 failed"}], "2026-12-16T10:00:09Z", "u2"),
        row("assistant", [{"type": "text", "text": "已完成。"}], "2026-12-16T10:00:10Z", "a2"),
        row("user", "你这个写得有问题，测试明明没过", "2026-12-16T10:01:00Z", "u3"),
    ]
    path = native / f"{sid}.jsonl"
    path.write_text("\n".join(lines) + "\n")
    conn = osig.connect(tmp_path / "s.sqlite")
    sources = [("claude_native", "claude-code", str(tmp_path / "projects/*/*.jsonl"))]
    first = osig.extract(conn, sources, git_lookup=lambda *a: None)
    assert first["files_processed"] == 1
    types = sorted(r["type"] for r in osig.query(conn))
    assert types == ["correction", "silent_failure", "test_failed"]
    again = osig.extract(conn, sources, git_lookup=lambda *a: None)
    assert again["files_unchanged"] == 1 and len(osig.query(conn)) == 3
