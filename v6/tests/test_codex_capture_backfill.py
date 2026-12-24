"""Missed Codex sessions stay on record until their text is in the Bank, and are retained once from the ledger."""

import datetime as dt
import json
import os
import time

import pytest

from v6 import codex_capture_backfill as backfill
from v6 import host_capture_check as check
from v6 import ledger_bank_bridge as bridge
from v6.tests.test_host_capture_check import SID_DIAG, SID_MISSING, SID_OK, _setup

DAY = 86400
AT = dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc)
TALK = [(3, "user", AT, "请把导出脚本改成按月分表", "/work"), (4, "assistant", AT, "已改成按月分表。" + "细节" * 400, "/work")]


class World:
    """Ledger rows, Bank documents and the retain API in memory."""

    def __init__(self, rows):
        self.rows, self.docs, self.posts, self.reply, self.ingest = rows, [], [], 202, True
        self.spoken, self.stored = [], []

    def connect(self, _dsn):
        world = self

        class Cur:
            def execute(self, sql, params):
                if sql is backfill.LAST_WORDS_SQL:
                    self.out = world.spoken
                    return
                if sql is backfill.STORED_SQL:
                    self.out = world.stored
                    return
                self.out = (world.rows.get(params[0], []) if "ep_events.events" in sql else
                            [d[:3] for d in world.docs if params[1].strip("%") in d[3]])

            def fetchall(self):
                return self.out

        class Conn:
            def set_session(self, **kw):
                assert kw["readonly"] is True

            def cursor(self):
                return Cur()

            def close(self):
                pass

        return Conn()

    def post(self, _api, _bank, item, op, timeout=45):
        self.posts.append((op, item))
        if self.reply == 202 and self.ingest and item["document_id"] not in [d[0] for d in self.docs]:
            m = item["metadata"]
            self.docs.append((item["document_id"], m["source"], m["seq_range"], m["session_ids"]))
        return self.reply, {}


@pytest.fixture
def env(tmp_path, monkeypatch):
    codex, state = _setup(tmp_path, trusted=True, mcp=True)
    cfg = {"diagnosticCwds": ["/probe"], "retainExcludedCwds": ["/secret"], "retainMaxAssistantChars": 600, "retainStrategy": "conversations",
           "retainTags": ["codex", "project:{project_key}"]}
    (state / "codex.json").write_text(json.dumps(cfg))
    monkeypatch.setenv("EVOLVING_PROFILE_STATE_ROOT", str(state))
    monkeypatch.delenv("EP_CODEX_CAPTURE_BACKFILL", raising=False)
    world = World({SID_MISSING: TALK, SID_DIAG: TALK})
    monkeypatch.setattr(bridge, "_connect", world.connect)
    monkeypatch.setattr(bridge, "_post", world.post)
    monkeypatch.setattr(backfill, "MIN_IDLE_HOURS", 1.0)      # the fixture's rollouts are two hours old

    def run(*extra):
        check.main(["--state-root", str(state), "--codex-home", str(codex), "--bank", "b", *extra])
        path = state / "state" / "host-capture-check.json"
        return json.loads(path.read_text()) if path.exists() else None

    return codex, state, world, run


def _status(state):
    return {sid: rec["status"] for sid, rec in check.load_records(state).items()}


def test_a_missed_session_stays_attention_after_the_window(env):
    codex, state, world, run = env
    assert run()["status"] == "attention"
    assert _status(state) == {SID_MISSING: "missing"} and not world.posts          # reporting only, by default
    for f in (codex / "sessions").rglob("*.jsonl"):
        f.unlink()                                                                  # even with the file gone
    later = check.check_codex(codex, state, now=time.time() + 30 * DAY, records=check.load_records(state))
    assert later["status"] == "attention" and later["findings"]["uncaptured_sessions"]["count"] == 1


def test_backfill_retains_once_and_a_second_run_adds_nothing(env):
    _codex, state, world, run = env
    run("--backfill")
    assert _status(state) == {SID_MISSING: "submitted"}
    (_, item), = world.posts
    assert "按月分表" in item["content"] and "[role: user; seq: 3;" in item["content"] and "truncated" in item["content"]
    assert item["strategy"] == "conversations" and item["metadata"]["source_attribution_required"] == "role_quote_v1"
    assert item["tags"][0] == "codex" and "{" not in "".join(item["tags"])
    assert run("--backfill")["status"] == "ok" and _status(state) == {SID_MISSING: "backfilled"}
    run("--backfill")
    assert len(world.posts) == 1
    (state / "state" / "host-capture-missing.json").unlink()                        # the record is lost: the Bank still knows
    run("--backfill")
    assert len(world.posts) == 1 and _status(state) == {SID_MISSING: "backfilled"}


def test_accepted_but_not_stored_stays_attention_and_keeps_its_ids(env):
    _codex, state, world, run = env
    world.ingest = False
    assert run("--backfill")["status"] == "attention"
    assert run("--backfill")["status"] == "attention" and len(world.posts) == 1
    world.reply = 500
    (state / "state" / "host-capture-missing.json").unlink()
    run("--backfill")
    assert _status(state) == {SID_MISSING: "missing"}
    world.reply, world.ingest = 202, True
    run("--backfill")
    assert len({op for op, _ in world.posts}) == 1 and len({i["document_id"] for _, i in world.posts}) == 1
    assert run()["status"] == "ok"                                                  # verified without the switch as well


def test_dry_run_shows_the_plan_and_writes_nothing(env, capsys):
    _codex, state, world, run = env
    assert run("--backfill", "--dry-run") is None
    plan = json.loads(capsys.readouterr().out)["hosts"][0]["backfill"]["sessions"]
    assert plan[SID_MISSING]["outcome"] == "would_submit" and plan[SID_MISSING]["messages"] == 2
    assert not world.posts and not (state / "state").exists()


def test_excluded_directories_are_neither_recorded_nor_retained(env):
    codex, state, world, run = env
    cfg = json.loads((state / "codex.json").read_text())
    run()                                                                           # recorded first, excluded afterwards
    (state / "codex.json").write_text(json.dumps({**cfg, "retainExcludedCwds": ["/work"]}))
    assert run("--backfill")["status"] == "ok"
    assert _status(state) == {SID_MISSING: "excluded"} and SID_DIAG not in _status(state) and not world.posts
    # the ledger knows a project directory the rollout header did not carry
    (state / "codex.json").write_text(json.dumps(cfg))
    (state / "state" / "host-capture-missing.json").unlink()
    world.rows[SID_MISSING] = [(s, r, t, b, "/secret") for s, r, t, b, _p in TALK]
    run("--backfill")
    assert _status(state) == {SID_MISSING: "excluded"} and not world.posts


@pytest.mark.parametrize("rows, status", [
    ([(1, "user", AT, "你好", "/work"), (2, "assistant", AT, "你好！有什么可以帮你？", "/work")], "no_content"),
    ([(1, "user", AT, "请把导出脚本改成按月分表", "/work")], "no_content"),
    ([(1, "user", AT, "本会话不要写入记忆，帮我看看这个脚本", "/work"), (2, "assistant", AT, "好的，已看完脚本。", "/work")], "prohibited"),
])
def test_sessions_the_hook_would_not_have_kept_are_closed_without_retaining(env, rows, status):
    _codex, state, world, run = env
    world.rows[SID_MISSING] = rows
    assert run("--backfill")["status"] == "ok"
    assert _status(state) == {SID_MISSING: status} and not world.posts


def test_a_session_not_yet_in_the_ledger_stays_open(env):
    _codex, state, world, run = env
    world.rows.clear()
    assert run("--backfill")["status"] == "attention" and _status(state) == {SID_MISSING: "missing"}


def test_hook_capture_closes_the_record(env):
    _codex, state, world, run = env
    run()
    world.docs.append(("codex-batch-1", "codex-hook-token-batch", None, f"{SID_OK},{SID_MISSING}"))
    assert run("--backfill")["status"] == "ok" and _status(state) == {SID_MISSING: "captured"} and not world.posts


def test_a_continued_session_retains_only_the_new_part(env):
    codex, state, world, run = env
    run("--backfill")
    run("--backfill")
    world.rows[SID_MISSING] = TALK + [(9, "user", AT, "再加一列合计金额", "/work"), (10, "assistant", AT, "已加合计列。", "/work")]
    rollout = next((codex / "sessions").rglob(f"*{SID_MISSING}.jsonl"))
    os.utime(rollout, (time.time() - 5400,) * 2)
    run("--backfill")
    assert len(world.posts) == 2 and "合计金额" in world.posts[1][1]["content"] and "按月分表" not in world.posts[1][1]["content"]


def test_unreadable_queue_or_record_never_triggers_a_backfill(env):
    _codex, state, world, run = env
    queue = state / "codex/state/retention-queue.json"
    good = queue.read_text()
    queue.write_text("{broken")
    out = run("--backfill")
    assert out["status"] == "attention" and "queue_unreadable" in out["hosts"][0]["findings"]
    assert not world.posts and _status(state) == {}
    queue.write_text(good)
    record = state / "state" / "host-capture-missing.json"
    record.write_text("{broken")
    out = run("--backfill")
    assert out["status"] == "attention" and "record_unreadable" in out["hosts"][0]["findings"]
    assert not world.posts and record.read_text() == "{broken"


def test_a_session_the_hook_stopped_storing_midway_gets_only_its_later_part(env):
    codex, state, world, run = env
    run("--backfill")
    run("--backfill")
    world.posts.clear()
    now = dt.datetime.now(dt.timezone.utc)
    noon, later = now - dt.timedelta(hours=12), now - dt.timedelta(hours=8)
    world.rows[SID_OK] = [(seq, role, noon - dt.timedelta(hours=1), body, cwd) for seq, role, _at, body, cwd in TALK] + [(9, "user", later, "再加一列合计金额", "/work"), (10, "assistant", later, "已加合计列。", "/work")]
    world.docs.append(("codex-batch-1", "codex-hook-token-batch", None, SID_OK))
    world.spoken, world.stored = [(SID_OK, later, "/work")], [(f"{SID_OK},other", noon)]
    run("--backfill")
    assert len(world.posts) == 1
    text = world.posts[0][1]["content"]
    assert "合计金额" in text and "按月分表" not in text
    run("--backfill")
    assert _status(state)[SID_OK] == "backfilled" and len(world.posts) == 1


def test_words_still_in_the_queue_or_before_the_last_document_are_not_a_cut_off_session():
    early, late = AT, AT + dt.timedelta(hours=1)

    class Cur:
        def __init__(self, stored):
            self.stored = stored

        def execute(self, sql, _params):
            self.out = [("s1", late, "/work")] if sql is backfill.LAST_WORDS_SQL else self.stored

        def fetchall(self):
            return self.out

    def tails(stored, waiting=frozenset(), ignored=lambda cwd: False):
        return backfill.find_tails({}, Cur(stored), "b", now=time.time(), waiting=waiting, ignored=ignored)

    assert tails([("s1", early)]) == ["s1"]
    assert tails([("s1", late)]) == [] and tails([]) == []
    assert tails([("s1", early)], waiting={"s1"}) == [] and tails([("s1", early)], ignored=lambda cwd: cwd == "/work") == []
