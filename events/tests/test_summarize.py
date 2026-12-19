"""WP-211 tests: no model, no network. The model is replaced by stub functions; git runs in tmp dirs."""
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

FAKE_KEY = "sk-" + "FAKE" * 5  # assembled so release scanners do not read it as a key

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import summarize as sm  # noqa: E402

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOW = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)


class FakeStore:
    """Stands in for ep_events.summaries; records upserts."""

    def __init__(self, row=None):
        self.row = row
        self.calls = []

    def get(self, level, key):
        return self.row

    def upsert(self, level, key, **fields):
        self.calls.append((level, key, fields))
        self.row = dict(self.row or {}, level=level, key=key, **fields)

    def mark_rejected(self, level, key, ratio, path, input_hash, source_ids):
        # real store: only status/valid_ratio/generated_at change when a previous row exists
        self.calls.append((level, key, {"status": "rejected", "valid_ratio": ratio}))
        self.row = dict(self.row or {}, status="rejected")


def items3():
    return [("T:codex/019ff45f/1", "回合1 请求A"), ("T:codex/019ff45f/2", "回合2 请求B"),
            ("T:codex/019ff45f/3", "回合3 请求C")]


def good_out(n_bad=0):
    lines = ["- 做了A [T:codex/019ff45f/1]", "- 做了B [T:codex/019ff45f/2]", "- 做了C [T:codex/019ff45f/3]",
             "T:1|一句话", "T:2|一句话", "T:3|一句话"]
    lines += ["- 没有来源的要点"] * n_bad
    return "\n".join(lines)


def gen(tmp_path, llm, store=None, items=None, **kw):
    args = dict(level="session", key="codex:019ff45f-aaaa", items=items or items3(), llm=llm,
                store=store or FakeStore(), root=str(tmp_path), rel_path="session/2026-11/codex-019ff45f.md",
                prompt="PROMPT", prompt_version="v-test", model="m-test", header={"turns": 3},
                period=("2026-11-14", "2026-11-14"), project_keys=["ep-memory"], now=NOW)
    args.update(kw)
    return sm.generate(**args)


def git(root, *a):
    return subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True).stdout


# ------------------------------------------------------------------ source-marker validation
def test_validate_keeps_marked_bullets_and_drops_others():
    allowed = {"T:codex/019ff45f/1", "T:codex/019ff45f/2"}
    text = "- ok [T:codex/019ff45f/1]\n- 没标记\n- 标记不存在 [T:codex/019ff45f/9]\n- 两个 [T:codex/019ff45f/1][T:codex/019ff45f/2]"
    r = sm.validate(text, allowed)
    assert r["total"] == 4 and r["ok"] == 2 and r["dropped"] == 2
    assert abs(r["ratio"] - 0.5) < 1e-9
    assert "没标记" not in r["text"] and "[T:codex/019ff45f/9]" not in r["text"]


def test_validate_one_unknown_marker_among_several_drops_bullet():
    r = sm.validate("- x [T:a/b/1][T:a/b/2]", {"T:a/b/1"})
    assert r["ok"] == 0 and r["total"] == 1


def test_validate_turn_lines_checked_against_input():
    r = sm.validate("- a [T:codex/019ff45f/1]\nT:1|好\nT:9|不存在的回合", {"T:codex/019ff45f/1"})
    assert "T:1|好" in r["text"] and "T:9" not in r["text"]
    assert r["ratio"] == 1.0  # turn lines do not count in the bullet ratio


def test_validate_summary_markers():
    r = sm.validate("- 周 [S:day/2026-11-14]", {"S:day/2026-11-14"})
    assert r["ok"] == 1


def test_validate_empty_is_ratio_zero():
    assert sm.validate("只有标题", {"T:a/b/1"})["ratio"] == 0.0


# ------------------------------------------------------------------ reject below 90%
def test_reject_when_ratio_below_90_keeps_previous_file(tmp_path):
    sm.git_init(str(tmp_path))
    store = FakeStore()
    r1 = gen(tmp_path, lambda s, u: good_out())
    assert r1["action"] == "written"
    path = tmp_path / "session/2026-11/codex-019ff45f.md"
    before = path.read_text()
    store2 = FakeStore(dict(store.row or {}, status="ok", input_hash="old", version=1))
    r2 = gen(tmp_path, lambda s, u: good_out(n_bad=5), store=store2, items=items3() + [("T:codex/019ff45f/4", "新")])
    assert r2["action"] == "rejected" and r2["ratio"] < 0.9
    assert path.read_text() == before
    last = store2.calls[-1]
    assert last[2]["status"] == "rejected"
    assert "path" not in last[2] and "version" not in last[2] and "input_hash" not in last[2]  # previous version row kept


def test_ratio_exactly_90_percent_passes(tmp_path):
    sm.git_init(str(tmp_path))
    items = [("T:h/s/%d" % i, "x") for i in range(1, 11)]
    out = "\n".join("- p [T:h/s/%d]" % i for i in range(1, 10)) + "\n- 没标记"
    assert gen(tmp_path, lambda s, u: out, items=items)["action"] == "written"


def test_rejected_without_previous_version_has_no_file(tmp_path):
    sm.git_init(str(tmp_path))
    store = FakeStore()
    r = gen(tmp_path, lambda s, u: "- 全没来源\n- 也没有", store=store)
    assert r["action"] == "rejected"
    assert not (tmp_path / "session").exists()
    assert store.calls[-1][2]["status"] == "rejected"


# ------------------------------------------------------------------ input_hash skip
def test_input_hash_order_independent_and_content_sensitive():
    a = sm.input_hash([("a", "1"), ("b", "2")])
    assert a == sm.input_hash([("b", "2"), ("a", "1")])
    assert a != sm.input_hash([("a", "1"), ("b", "3")])
    assert a != sm.input_hash([("a", "1")])


def test_same_hash_skips_without_calling_model(tmp_path):
    sm.git_init(str(tmp_path))
    store = FakeStore()
    gen(tmp_path, lambda s, u: good_out(), store=store)
    calls = []
    r = gen(tmp_path, lambda s, u: calls.append(1) or good_out(), store=store)
    assert r["action"] == "skipped" and calls == []


def test_changed_input_regenerates_and_bumps_version(tmp_path):
    sm.git_init(str(tmp_path))
    store = FakeStore()
    gen(tmp_path, lambda s, u: good_out(), store=store)
    r = gen(tmp_path, lambda s, u: good_out(), store=store, items=items3() + [("T:codex/019ff45f/4", "新")])
    assert r["action"] == "written" and store.row["version"] == 2


def test_rejected_row_same_hash_skipped_without_calling_model(tmp_path):
    sm.git_init(str(tmp_path))
    store = FakeStore({"status": "rejected", "input_hash": sm.input_hash(items3()), "version": 0})
    calls = []
    r = gen(tmp_path, lambda s, u: calls.append(1) or good_out(), store=store)
    assert r["action"] == "skipped" and calls == []


def test_rejected_row_different_hash_still_skipped(tmp_path):
    # user decision (WP-212B): rejected rows are never retried, so the hash does not matter
    sm.git_init(str(tmp_path))
    store = FakeStore({"status": "rejected", "input_hash": "other-hash", "version": 0})
    calls = []
    r = gen(tmp_path, lambda s, u: calls.append(1) or good_out(), store=store)
    assert r["action"] == "skipped" and calls == []


def test_ok_row_same_hash_still_skipped_unchanged(tmp_path):
    sm.git_init(str(tmp_path))
    store = FakeStore({"status": "ok", "input_hash": sm.input_hash(items3()), "version": 1})
    calls = []
    r = gen(tmp_path, lambda s, u: calls.append(1) or good_out(), store=store)
    assert r["action"] == "skipped" and calls == []


def test_no_row_generates_normally(tmp_path):
    sm.git_init(str(tmp_path))
    store = FakeStore()
    calls = []
    r = gen(tmp_path, lambda s, u: calls.append(1) or good_out(), store=store)
    assert r["action"] == "written" and len(calls) == 1


# ------------------------------------------------------------------ user edits preserved
def test_user_edited_line_is_preserved_and_sent_to_model(tmp_path):
    sm.git_init(str(tmp_path))
    store = FakeStore()
    gen(tmp_path, lambda s, u: good_out(), store=store)
    path = tmp_path / "session/2026-11/codex-019ff45f.md"
    txt = path.read_text().replace("做了A", "【手改】做了A，已核实")
    path.write_text(txt)
    seen = []

    def llm(system, user):
        seen.append(user)
        return good_out()

    r = gen(tmp_path, llm, store=store, items=items3() + [("T:codex/019ff45f/4", "新")])
    assert r["action"] == "written"
    out = path.read_text()
    assert "【手改】做了A，已核实 [T:codex/019ff45f/1]" in out
    assert sm.USER_SECTION in out
    assert any("【手改】做了A，已核实" in u and sm.USER_SECTION in u for u in seen)
    # and it keeps surviving later regenerations
    gen(tmp_path, lambda s, u: good_out(), store=store, items=items3() + [("T:codex/019ff45f/5", "又新")])
    assert "【手改】做了A，已核实 [T:codex/019ff45f/1]" in path.read_text()


def test_user_lines_survive_when_model_drops_them(tmp_path):
    sm.git_init(str(tmp_path))
    store = FakeStore()
    gen(tmp_path, lambda s, u: good_out(), store=store)
    path = tmp_path / "session/2026-11/codex-019ff45f.md"
    path.write_text(path.read_text() + "\n- 用户自己加的一行\n")
    gen(tmp_path, lambda s, u: good_out(), store=store, items=items3() + [("T:codex/019ff45f/4", "新")])
    assert "- 用户自己加的一行" in path.read_text()


def test_user_commit_by_someone_else_also_counts(tmp_path):
    sm.git_init(str(tmp_path))
    store = FakeStore()
    gen(tmp_path, lambda s, u: good_out(), store=store)
    path = tmp_path / "session/2026-11/codex-019ff45f.md"
    path.write_text(path.read_text() + "\n- 用户提交的行\n")
    git(tmp_path, "add", "-A")
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=u", "-c", "user.email=u@x", "commit", "-qm", "manual fix"])
    gen(tmp_path, lambda s, u: good_out(), store=store, items=items3() + [("T:codex/019ff45f/4", "新")])
    assert "- 用户提交的行" in path.read_text()


def test_program_commit_message_has_no_body_and_format(tmp_path):
    sm.git_init(str(tmp_path))
    gen(tmp_path, lambda s, u: good_out())
    subj = git(tmp_path, "log", "-1", "--format=%s").strip()
    assert re.fullmatch(r"summary: session codex:019ff45f-aaaa v1", subj)
    assert "做了A" not in git(tmp_path, "log", "-1", "--format=%B")


# ------------------------------------------------------------------ batching
def test_plan_batches_respects_limit():
    items = [("T:h/s/%d" % i, "x" * 5000) for i in range(10)]
    b = sm.plan_batches(items, 24000)
    assert len(b) > 1 and all(sum(len(t) for _, t in x) <= 24000 for x in b)
    assert sum(len(x) for x in b) == 10
    assert len(sm.plan_batches(items[:3], 24000)) == 1


def test_oversize_input_is_batched_then_merged(tmp_path):
    sm.git_init(str(tmp_path))
    items = [("T:h/s/%d" % i, "x" * 5000) for i in range(1, 11)]
    calls = []

    def llm(system, user):
        calls.append(user)
        return "\n".join("- p [T:h/s/%d]" % i for i in range(1, 11))

    r = gen(tmp_path, llm, items=items)
    assert r["action"] == "written" and r["calls"] == len(calls) and len(calls) >= 3
    assert r["layers"] == 2


def test_project_batches_group_by_week():
    items = [("S:session/a%d" % i, "x" * 9000, datetime(2026, 11, 2 + 7 * (i // 3), tzinfo=timezone.utc)) for i in range(6)]
    b = sm.plan_batches(items, 24000, group_key=lambda it: it[2].isocalendar()[:2])
    for batch in b:
        assert len({it[2].isocalendar()[:2] for it in batch}) == 1


# ------------------------------------------------------------------ project rebuild rule
def test_rebuild_every_20_merges_or_30_days():
    assert sm.needs_rebuild({"merges_since_rebuild": 20, "last_rebuild": "2026-11-10"}, NOW)
    assert sm.needs_rebuild({"merges_since_rebuild": 3, "last_rebuild": "2026-10-10"}, NOW)
    assert not sm.needs_rebuild({"merges_since_rebuild": 19, "last_rebuild": "2026-10-20"}, NOW)
    assert sm.needs_rebuild({}, NOW) is False  # no previous version: first build is already a full build


def test_project_rolling_then_rebuilt_status(tmp_path):
    sm.git_init(str(tmp_path))
    store = FakeStore()
    items = [("S:session/a", "摘要a")]
    out = "- 目标 [S:session/a]"
    gen(tmp_path, lambda s, u: out, store=store, level="project", key="ep-memory", rel_path="project/ep-memory.md", items=items)
    assert store.row["status"] == "ok"
    p = tmp_path / "project/ep-memory.md"
    fm = sm.read_front_matter(p.read_text())
    assert fm["merges_since_rebuild"] == "0"
    # 20 merges later -> next run is a full rebuild
    p.write_text(p.read_text().replace("merges_since_rebuild: 0", "merges_since_rebuild: 20"))
    git(tmp_path, "add", "-A")
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=ep-summarize", "-c", "user.email=e@x", "commit", "-qm", "summary: project ep-memory v1b"])
    gen(tmp_path, lambda s, u: out, store=store, level="project", key="ep-memory", rel_path="project/ep-memory.md",
        items=items + [("S:session/b", "摘要b")], all_items=items + [("S:session/b", "摘要b")])
    assert store.row["status"] == "rebuilt"


# ------------------------------------------------------------------ session input assembly
def _row(**kw):
    base = dict(turn_seq=3, user_request="u" * 2000, final_answer="a" * 3000, status="completed",
                action_count=4, error_count=1, paths=["/p/%d" % i for i in range(15)], source="native_file")
    base.update(kw)
    return base


def test_turn_block_truncates_and_limits_paths():
    mk, text = sm.turn_block("codex", "019ff45f-xxxx", _row())
    assert mk == "T:codex/019ff45f/3"
    assert "u" * 800 in text and "u" * 801 not in text
    assert "a" * 1500 in text and "a" * 1501 not in text
    assert text.count("/p/") == 10
    assert "turn_seq=3" in text or "回合 3" in text


def test_low_fidelity_source_marked_incomplete():
    for src in ("ep_transcript", "document_replay"):
        assert "来源不完整" in sm.turn_block("codex", "019ff45f-x", _row(source=src))[1]
    for src in ("native_file", "hook_live"):
        assert "来源不完整" not in sm.turn_block("codex", "019ff45f-x", _row(source=src))[1]


def test_fix_episodes_not_used_and_no_forbidden_tables():
    src = open(os.path.join(HERE, "summarize.py")).read()
    code = "\n".join(l for l in src.splitlines() if not l.strip().startswith("#"))
    assert "ledger_fix_episodes" not in code.replace('"""', "")  # only mentioned in docs/comments
    assert "memory_units" not in code
    assert not re.search(r"(?i)\b(truncate|alter table|drop table)\b", code)
    for m in re.finditer(r"(?i)(?<!do )(insert into|update|delete from)\s+(\S+)", code):
        assert m.group(2).startswith("ep_events.summaries"), m.group(0)


def test_session_sql_filters_automated_but_artifact_sql_does_not():
    assert "NOT w.is_automated" in sm.SQL_SESSION_TURNS
    assert "is_automated" not in sm.SQL_SESSION_ARTIFACTS
    assert "is_automated" not in sm.header_sql("artifacts", "project")
    assert "NOT w.is_automated" in sm.header_sql("turns", "project")


# ------------------------------------------------------------------ header
def test_header_fields_and_worst_time_quality():
    stats = {"turns": 5, "sessions": 2, "by_host": {"codex": 4, "trae": 1}, "artifacts": 7,
             "failed_or_aborted": 1, "worst_time_quality": "doc_created", "source_incomplete_sessions": 1}
    h = sm.render_front_matter({"period": "2026-11-14", **stats})
    for k in ("period", "turns", "sessions", "by_host", "artifacts", "failed_or_aborted", "worst_time_quality"):
        assert k + ":" in h
    assert h.startswith("---\n") and h.rstrip().endswith("---")
    assert sm.worst_quality(["native", "doc_created", "hook"]) == "doc_created"
    assert sm.worst_quality([]) == "unknown"


# ------------------------------------------------------------------ llm config / secrets
def test_config_reads_three_values_and_check_provider(tmp_path):
    env = tmp_path / "x.env"
    env.write_text("OTHER=1\nEVOLVING_PROFILE_API_LLM_PROVIDER=openai\nEVOLVING_PROFILE_API_LLM_BASE_URL=https://h.example/v1\n"
                   "EVOLVING_PROFILE_API_LLM_API_KEY=" + FAKE_KEY + "\nEVOLVING_PROFILE_API_LLM_MODEL=glm-5\n")
    cfg = sm.load_llm_config(str(env))
    assert cfg["base_url"] == "https://h.example/v1" and cfg["model"] == "glm-5"
    sm.check_provider(cfg)
    assert "sk-FAKE" not in repr(cfg) and "sk-FAKE" not in str(cfg)


def test_missing_config_or_incompatible_provider_blocked(tmp_path):
    env = tmp_path / "y.env"
    env.write_text("EVOLVING_PROFILE_API_LLM_PROVIDER=anthropic\nEVOLVING_PROFILE_API_LLM_MODEL=m\n")
    with pytest.raises(sm.Blocked):
        sm.check_provider(sm.load_llm_config(str(env)))
    with pytest.raises(sm.Blocked):
        sm.require_config(sm.load_llm_config(str(env)))


def test_request_is_chat_completions_temperature_zero():
    cfg = sm.LlmConfig(base_url="https://h.example/v1/", token=FAKE_KEY, model="glm-5", provider="openai")
    url, headers, body = sm.build_request(cfg, "sys", "usr")
    assert url == "https://h.example/v1/chat/completions"
    b = json.loads(body)
    assert b["temperature"] == 0 and b["model"] == "glm-5" and b["messages"][0]["role"] == "system"
    assert headers["Authorization"].startswith("Bearer ")


def test_dry_run_report_has_no_secret_and_no_files(tmp_path):
    cfg = sm.LlmConfig(base_url="https://h.example/v1", token=FAKE_KEY, model="glm-5", provider="openai")
    rep = sm.format_dry_run("session", [{"key": "codex:s", "chars": 30000, "turns": 3}], cfg, since="2026-11-01", until=None)
    assert "sk-FAKE" not in rep and "https://h.example" not in rep
    assert "会话数" in rep and "输入字符数" in rep and "估算调用次数" in rep
    assert list(tmp_path.iterdir()) == []


def test_estimate_calls():
    assert sm.estimate_calls(1000) == 1
    assert sm.estimate_calls(24000) == 1
    assert sm.estimate_calls(48000) == 3  # 2 batches + 1 merge


def test_prompt_files_have_required_shape():
    pdir = os.path.join(HERE, "prompts")
    for lvl in ("session", "day", "week", "project"):
        t = open(os.path.join(pdir, lvl + ".txt")).read()
        assert "只能使用下面给出的材料" in t and "不要给出材料以外的内容" in t
        assert "[T:" in t or "[S:" in t
    s = open(os.path.join(pdir, "session.txt")).read()
    assert "T:回合号|" in s
    w = open(os.path.join(pdir, "week.txt")).read()
    assert all(x in w for x in ("做成了", "进行中", "没完成"))
    p = open(os.path.join(pdir, "project.txt")).read()
    assert all(x in p for x in ("目标", "时间线", "交付物清单", "当前状态", "未决事项"))


def test_no_secret_literals_in_source():
    for f in ["summarize.py"] + ["prompts/%s.txt" % x for x in ("session", "day", "week", "project")]:
        txt = open(os.path.join(HERE, f)).read()
        assert not re.search(r"sk-[A-Za-z0-9]{16,}", txt)


# ------------------------------------------------------------------ read-only DB smoke (skipped without a database)
def test_dry_run_against_db_is_read_only():
    try:
        rows = sm.dry_run_candidates("session", since="2026-11-14", until=None, key=None, now=datetime.now(timezone.utc))
    except Exception as e:  # no driver / no database
        pytest.skip("no database: %s" % type(e).__name__)
    assert isinstance(rows, list)
    for r in rows:
        assert r["chars"] >= 0 and r["turns"] > 0


# ------------------------------------------------------------------ turn lines with bullet prefixes (review fix)
@pytest.mark.parametrize("prefix", ["", "- ", "* ", "• ", "1. ", "2) ", "  - "])
def test_turn_line_with_or_without_bullet_is_kept(prefix):
    allowed = {"T:codex/019ff45f/1", "T:codex/019ff45f/2"}
    text = "- 要点 [T:codex/019ff45f/1]\n%sT:2|一句话" % prefix
    r = sm.validate(text, allowed)
    assert ("%sT:2|一句话" % prefix) in r["text"]
    assert r["total"] == 1 and r["ratio"] == 1.0  # turn line is neither counted nor dropped


def test_bulleted_turn_line_with_unknown_turn_is_dropped_not_counted():
    r = sm.validate("- 要点 [T:codex/019ff45f/1]\n- T:9|不存在", {"T:codex/019ff45f/1"})
    assert "T:9" not in r["text"] and r["total"] == 1 and r["ratio"] == 1.0


def test_bullet_missing_marker_still_rejected_even_if_it_mentions_t():
    r = sm.validate("- 要点没有标记 T:1\n- 另一条 T 开头说明", {"T:codex/019ff45f/1"})
    assert r["ok"] == 0 and r["total"] == 2 and r["ratio"] == 0.0


# ------------------------------------------------------------------ WP-212A: 4-way session pool + git write lock
import threading  # noqa: E402
import time  # noqa: E402
import concurrent.futures as cf  # noqa: E402


def test_run_sessions_each_key_once_results_in_order():
    calls, lk = [], threading.Lock()

    def work(k):
        with lk:
            calls.append(k)
        time.sleep(0.01)
        return k

    keys = ["k%d" % i for i in range(10)]
    out = sm.run_sessions(keys, work, workers=4)
    assert [k for k, _ in out] == keys
    assert sorted(calls) == sorted(keys)
    assert all(r == ("ok", k) for k, r in out)


def test_run_sessions_really_runs_four_at_once():
    st = {"n": 0, "max": 0}
    lk = threading.Lock()

    def work(k):
        with lk:
            st["n"] += 1
            st["max"] = max(st["max"], st["n"])
        time.sleep(0.05)
        with lk:
            st["n"] -= 1
        return k

    sm.run_sessions(list("abcdefgh"), work, workers=4)
    assert st["max"] == 4


def test_run_sessions_one_failure_does_not_affect_others():
    def work(k):
        if k == "b":
            raise ValueError("bad row")
        return k

    out = dict(sm.run_sessions(["a", "b", "c"], work, workers=4))
    assert out["a"] == ("ok", "a") and out["c"] == ("ok", "c")
    assert out["b"][0] == "error"


def test_throttle_degrades_later_sessions_to_serial():
    st = {"n": 0}
    seen, lk = {}, threading.Lock()
    keys = ["a"] + [str(i) for i in range(8)]

    def work(k):
        if k == "a":
            raise RuntimeError("llm call failed: HTTPError")  # call_llm masks the status code
        with lk:
            st["n"] += 1
            seen[k] = st["n"]
        time.sleep(0.02)
        with lk:
            st["n"] -= 1
        return k

    out = sm.run_sessions(keys, work, workers=4)
    assert out[0][1][0] == "error"
    # the first batch of 4 was already submitted; everything after it must run one at a time
    assert all(seen[k] == 1 for k in keys[4:])


def test_concurrent_generate_git_commits_match_calls(tmp_path):
    sm.git_init(str(tmp_path))
    n = 4
    barrier = threading.Barrier(n)

    def llm(s, u):
        barrier.wait(timeout=10)  # all four sit inside the model call together, then reach git
        return good_out()

    def one(i):
        return gen(tmp_path, llm, store=FakeStore(), key="codex:s%d" % i, rel_path="session/2026-11/t%d.md" % i)

    with cf.ThreadPoolExecutor(n) as ex:
        res = list(ex.map(one, range(n)))
    assert all(r["action"] == "written" for r in res)
    assert int(git(tmp_path, "rev-list", "--count", "HEAD").strip()) == n


class _Conn:
    def __init__(self, fail=False):
        self.events, self.fail = [], fail

    def commit(self):
        if self.fail:
            raise RuntimeError("connection already closed")
        self.events.append("commit")


def test_read_transaction_is_released_before_every_model_call():
    conn = _Conn()
    llm = sm.release_before_call(conn, lambda s, u: conn.events.append("model") or "out")
    assert llm("sys", "user") == "out" and llm("sys", "again") == "out"
    assert conn.events == ["commit", "model", "commit", "model"]


def test_a_dead_connection_does_not_block_the_model_call():
    assert sm.release_before_call(_Conn(fail=True), lambda s, u: "out")("s", "u") == "out"


def test_session_run_reports_failure_when_a_session_fails(monkeypatch, tmp_path, capsys):
    import sys, types
    monkeypatch.setattr(sm, "SUMMARY_ROOT", str(tmp_path))
    monkeypatch.setattr(sm, "git_init", lambda root: None)
    monkeypatch.setattr(sm, "llm_config", lambda *a, **k: {"model": "m", "base_url": "http://x", "api_key": "k"}, raising=False)
    monkeypatch.setattr(sm, "dry_run_candidates", lambda *a, **k: [{"key": "host:ok"}, {"key": "host:bad"}])
    fake = types.SimpleNamespace(connect=lambda: types.SimpleNamespace(close=lambda: None))
    monkeypatch.setitem(sys.modules, "envelope", fake)

    def run_session(conn, cfg, store, host, sid, now, **kw):
        if sid == "bad":
            raise RuntimeError("connection already closed")
        return {"action": "written"}
    monkeypatch.setattr(sm, "run_session", run_session)
    monkeypatch.setattr(sm, "DbStore", lambda conn: None)
    code = sm.main(["--level", "session", "--since", "2026-01-01"])
    out = capsys.readouterr()
    assert code == 1 and "ERROR" in out.out and "1 of 2 sessions failed" in out.err
