"""人工体检待测队列：分诊、入队、流量控制、过期、盲测不泄露、提交校验、撤销建议、结项与记录。全部虚构数据。"""
import datetime as dt
import json
import random
import sqlite3

import pytest

from lib import human_checkup as hc

NOW = dt.datetime(2026, 3, 10, 12, 0, tzinfo=dt.timezone.utc)
ON = {"EP_HUMAN_CHECKUP": "on"}


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_STATE_ROOT", str(tmp_path))
    monkeypatch.delenv("EP_HUMAN_CHECKUP", raising=False)


def cfg(**queue):
    c = hc.load_config()
    c["queue"].update(queue)
    return c


def q(qid="q1", ref=None):
    return hc.make_question(qid, "judge", "虚构题面：这样改对吗？", [("A", "改得对"), ("B", "改错了或改坏了"), ("C", "说不清")],
                            ref or {"kind": "kb_revision", "commit": "abc1234", "rule_ids": ["g-1"], "doc_title": "虚构文档"})


def enq(root, key, rule_id="weak_evidence_high_impact", now=NOW, c=None, **kw):
    return hc.enqueue_human_check(rule_id=rule_id, object_key=key, questions=kw.pop("questions", [q()]), source={"module": "test"},
                                  root=root, config=c or cfg(), now=now, environ=ON, **kw)


class FakeSinks(hc.Sinks):
    def __init__(self, root):
        super().__init__(root)
        self.signals, self.undone = [], []

    def kb_signal(self, **kw):
        self.signals.append(kw)
        return {"ok": True, "id": "n-fake"}

    def kb_undo(self, commit):
        self.undone.append(commit)
        return {"ok": True}


# ----------------------------------------------------------------- 开关、配置

def test_switch_defaults_on_and_off_disables(tmp_path):
    assert hc.enabled({}) is True
    assert hc.enabled({"EP_HUMAN_CHECKUP": "off"}) is False
    res = hc.enqueue_human_check(rule_id="weak_evidence_high_impact", object_key="k", questions=[q()], source={}, root=tmp_path,
                                 environ={"EP_HUMAN_CHECKUP": "0"})
    assert res == {"status": "disabled"}
    assert hc.scan(tmp_path, now=NOW, environ={"EP_HUMAN_CHECKUP": "off"}) == {"enabled": False}
    assert not (tmp_path / "state" / "human-checkup").exists()


def test_rule_table_every_rule_has_exit_condition_and_switch():
    c = hc.load_config()
    ids = {r["id"] for r in c["rules"]}
    assert {"incident_rollback", "flip_flop_rule", "weak_evidence_high_impact", "high_impact_revision", "taste_rule",
            "preference_long_term", "judge_disagreement", "calibration_sample", "idle_calibration"} <= ids
    for r in c["rules"]:
        assert r["exit"] and "enabled" in r and r["category"] in hc.CATEGORIES and r["reason"]
    text = json.dumps(c, ensure_ascii=False)
    assert "审核" not in text and "批准" not in text


def test_rule_off_is_not_queued(tmp_path):
    c = cfg()
    for r in c["rules"]:
        if r["id"] == "taste_rule":
            r["enabled"] = False
    assert enq(tmp_path, "k", rule_id="taste_rule", c=c)["status"] == "rule_off"


# ----------------------------------------------------------------- 入队、合并、名额、过期、颜色

def test_enqueue_merge_same_object_keeps_one_item_with_higher_priority(tmp_path):
    first = enq(tmp_path, "obj-1")
    second = enq(tmp_path, "obj-1", rule_id="incident_rollback")
    assert first["status"] == "queued" and second == {"status": "merged", "item_id": first["item_id"]}
    view = hc.overview(tmp_path, NOW)
    assert view["count"] == 1 and view["items"][0]["priority"] == 3


def test_weekly_cap_replaces_lower_priority_and_drops_lower_newcomer(tmp_path):
    c = cfg(weekly_cap=2)
    a = enq(tmp_path, "a", rule_id="calibration_sample", c=c)
    enq(tmp_path, "b", c=c)
    hi = enq(tmp_path, "c", rule_id="incident_rollback", c=c)  # 高于本周最低（校准抽样）→ 替换掉它
    assert hi["status"] == "queued"
    low = enq(tmp_path, "d", rule_id="calibration_sample", c=c)  # 不高于任何人 → 不入队
    assert low == {"status": "dropped", "reason": "weekly_cap"}
    view = hc.overview(tmp_path, NOW, c)
    assert view["count"] == 2 and a["item_id"] not in [i["id"] for i in view["items"]]
    dropped = [r for r in view["history"] if r["status"] == "dropped"]
    assert dropped and "系统自行处理" in dropped[0]["system_note"]
    events = [json.loads(line) for line in (tmp_path / "state/human-checkup/events.jsonl").read_text().splitlines()]
    assert any(e["kind"] == "dropped_over_cap" for e in events)
    # 一周后名额恢复
    assert enq(tmp_path, "e", rule_id="calibration_sample", c=c, now=NOW + dt.timedelta(days=8))["status"] == "queued"


def test_expired_items_are_handled_by_system_and_leave_queue(tmp_path):
    enq(tmp_path, "old")
    assert hc.expire_due(tmp_path, NOW + dt.timedelta(days=29)) == []
    gone = hc.expire_due(tmp_path, NOW + dt.timedelta(days=31))
    assert len(gone) == 1
    view = hc.overview(tmp_path, NOW + dt.timedelta(days=31))
    assert view["count"] == 0 and view["color"] == "green"
    assert view["history"][0]["status"] == "expired" and "保留自动结果" in view["history"][0]["system_note"]


def test_color_rule_green_orange_red(tmp_path):
    c = cfg()
    assert hc.overview(tmp_path, NOW, c)["color"] == "green"
    enq(tmp_path, "x", c=c)  # 优先级 2
    assert hc.overview(tmp_path, NOW + dt.timedelta(days=13), c)["color"] == "orange"
    assert hc.overview(tmp_path, NOW + dt.timedelta(days=14), c)["color"] == "red"
    enq(tmp_path, "y", rule_id="incident_rollback", c=c)  # 优先级 3，等 3 天变红
    view = hc.overview(tmp_path, NOW + dt.timedelta(days=3), c)
    assert view["color"] == "red" and view["max_priority"] == 3


# ----------------------------------------------------------------- 领取、提交、撤销、结项

def test_full_cycle_kb_revision_judged_wrong_suggests_and_runs_undo(tmp_path):
    item_id = enq(tmp_path, "kb:abc1234:0")["item_id"]
    sinks = FakeSinks(tmp_path)
    started = hc.start([item_id], host="claude", root=tmp_path, now=NOW)
    assert started["items"][0]["status"] == "in_progress" and "第一部分" in started["prompt"]
    assert hc.overview(tmp_path, NOW)["count"] == 1  # 进行中仍计入
    with pytest.raises(hc.CheckupError, match="must be one of"):
        hc.submit(item_id, {"q1": "Z"}, root=tmp_path, sinks=sinks)
    with pytest.raises(hc.CheckupError, match="submit the user"):
        hc.complete(item_id, "还没交就想结项", root=tmp_path)
    res = hc.submit(item_id, {"q1": {"choice": "b", "note": "这条把范围改窄了"}}, comment="虚构评语", host="claude", root=tmp_path, now=NOW, sinks=sinks)
    assert res["followups"] == [{"qid": "q1", "type": "undo", "commit": "abc1234", "status": "suggested",
                                 "why": "用户判定这次自动修订改错了，建议撤销（自动执行，不等待）"}]
    assert sinks.signals and sinks.signals[0]["rules"] == ["g-1"] and "这条把范围改窄了" in sinks.signals[0]["text"]
    with pytest.raises(hc.CheckupError, match="already submitted"):
        hc.submit(item_id, {"q1": "A"}, root=tmp_path, sinks=sinks)
    assert hc.undo(item_id, "q1", root=tmp_path, sinks=sinks)["ok"] is True and sinks.undone == ["abc1234"]
    assert hc.undo(item_id, "q1", root=tmp_path, sinks=sinks)["already"] is True and sinks.undone == ["abc1234"]
    with pytest.raises(hc.CheckupError):
        hc.complete(item_id, "", root=tmp_path)
    done = hc.complete(item_id, "已撤销这次修订，并记了一条纠正信号。", host="claude", root=tmp_path, now=NOW)
    assert done["remaining"] == 0
    view = hc.overview(tmp_path, NOW)
    assert view["count"] == 0 and view["color"] == "green"
    record = hc.history_record(item_id, tmp_path)
    assert record["status"] == "done" and record["answers"]["q1"]["choice"] == "B" and record["comment"] == "虚构评语"
    assert record["summary"].startswith("已撤销") and record["submitted_by"] == "claude" and record["followups"][0]["status"] == "done"


def test_missing_answer_rejected(tmp_path):
    item_id = enq(tmp_path, "two", questions=[q("q1"), q("q2")])["item_id"]
    with pytest.raises(hc.CheckupError, match="missing answers"):
        hc.submit(item_id, {"q1": "A"}, root=tmp_path, sinks=FakeSinks(tmp_path))
    with pytest.raises(hc.CheckupError, match="non-empty"):
        hc.submit(item_id, {}, root=tmp_path, sinks=FakeSinks(tmp_path))


def test_unknown_question_id_rejected(tmp_path):
    item_id = enq(tmp_path, "k")["item_id"]
    with pytest.raises(hc.CheckupError, match="unknown question"):
        hc.submit(item_id, {"q1": "A", "q7": "B"}, root=tmp_path, sinks=FakeSinks(tmp_path))
    with pytest.raises(hc.CheckupError, match="unknown item_id"):
        hc.submit("hc-nope", {"q1": "A"}, root=tmp_path, sinks=FakeSinks(tmp_path))


def test_start_all_and_judged_right_writes_no_signal(tmp_path):
    a = enq(tmp_path, "a")["item_id"]
    b = enq(tmp_path, "b")["item_id"]
    assert {i["id"] for i in hc.start("all", root=tmp_path)["items"]} == {a, b}
    sinks = FakeSinks(tmp_path)
    assert hc.submit(a, {"q1": "A"}, root=tmp_path, sinks=sinks)["followups"] == [] and sinks.signals == []


# ----------------------------------------------------------------- 事件源与分诊（虚构数据）

def kb_run(root, at, batches, run_id="ar-1"):
    path = root / "knowledge-plane" / "auto-reflect-runs.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(json.dumps({"id": run_id, "at": at.isoformat(), "dry_run": False, "status": "applied", "batches": batches}, ensure_ascii=False) + "\n")


def batch(commit, sources=1, diff=None, status="applied", target="notes/虚构.md", title="虚构文档"):
    return {"status": status, "commit": commit, "target": target, "title": title, "sources": [f"note:n-{i}" for i in range(sources)],
            "diff": diff if diff is not None else [{"id": "g-1", "change": "改写", "before": "旧说法", "after": "新说法"},
                                                   {"id": "g-2", "change": "新增", "before": None, "after": "补一条"}]}


def no_sampling(c):
    for r in c["rules"]:
        if r["id"] in ("calibration_sample", "idle_calibration"):
            r["enabled"] = False
    return c


def test_scan_kb_triage_rules(tmp_path):
    c = no_sampling(cfg())
    t = NOW - dt.timedelta(days=1)
    kb_run(tmp_path, t, [
        batch("aaa1111", sources=1),                                        # 证据弱、改两处 → 拿不准
        batch("bbb2222", sources=4, diff=[{"id": "第 1 处", "change": "改写", "before": "甲", "after": "乙"}]),  # 证据足、单处 → 不入队
        batch("ccc3333", sources=4, status="golden_reverted", diff=[{"id": "第 1 处", "change": "改写", "before": "丙", "after": "丁"}]),
        batch("ddd4444", sources=5, diff=[{"id": "第 1 处", "change": "改写", "before": "x", "after": "我更喜欢简短回答"}]),  # 口味
    ])
    report = hc.scan(tmp_path, now=NOW, config=c, environ=ON)
    assert report["considered"]["kb"] == 4 and len(report["queued"]) == 3
    items = {i["rule"]: i for i in hc.overview(tmp_path, NOW, c)["items"]}
    assert set(items) == {"weak_evidence_high_impact", "incident_rollback", "taste_rule"}
    assert items["incident_rollback"]["category"] == "incident" and "退回" in items["incident_rollback"]["questions"][0]["text"]
    text = items["weak_evidence_high_impact"]["questions"][0]["text"]
    assert "旧说法" in text and "新说法" in text and "g-1" not in text  # 题面不出现内部编号
    # 游标：再跑一次不重复入队
    assert hc.scan(tmp_path, now=NOW + dt.timedelta(hours=1), config=c, environ=ON)["queued"] == []


def test_scan_flip_flop_rule(tmp_path):
    c = no_sampling(cfg())
    one = [{"id": "g-7", "change": "改写", "before": "甲", "after": "乙"}]
    kb_run(tmp_path, NOW - dt.timedelta(days=5), [batch("e1", sources=3, diff=one)], "ar-1")
    kb_run(tmp_path, NOW - dt.timedelta(days=1), [batch("e2", sources=3, diff=[{"id": "g-7", "change": "改写", "before": "乙", "after": "甲"}])], "ar-2")
    hc.scan(tmp_path, now=NOW, config=c, environ=ON)
    assert "flip_flop_rule" in [i["rule"] for i in hc.overview(tmp_path, NOW, c)["items"]]


def test_scan_empty_sources_queue_nothing(tmp_path):
    report = hc.scan(tmp_path, now=NOW, config=no_sampling(cfg()), environ=ON)
    assert report["queued"] == [] and report["considered"] == {"kb": 0, "preference": 0, "pair": 0}


def test_calibration_sampling_marks_category(tmp_path):
    c = cfg()
    for r in c["rules"]:
        if r["id"] == "calibration_sample":
            r["params"]["rate"] = 1.0
    kb_run(tmp_path, NOW - dt.timedelta(days=1), [batch("fff", sources=4, diff=[{"id": "第 1 处", "change": "改写", "before": "a", "after": "b"}])])
    report = hc.scan(tmp_path, now=NOW, config=c, environ=ON)
    assert len(report["calibration"]) == 1
    item = hc.overview(tmp_path, NOW, c)["items"][0]
    assert item["category"] == "calibration" and item["calibration"] is True and "抽查" in item["reason"]


def make_guidance(root, rows):
    gdir = root / "guidance-v1"
    gdir.mkdir(parents=True)
    db = gdir / "guidance.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE unit_revisions (unit_id TEXT, revision INTEGER, publication_id TEXT, payload_json TEXT, active INTEGER, created_at REAL)")
    for unit, rev, payload, at in rows:
        conn.execute("INSERT INTO unit_revisions VALUES (?,?,?,?,1,?)", (unit, rev, "p", json.dumps(payload, ensure_ascii=False), at.timestamp()))
    conn.commit()
    conn.close()
    (gdir / "guidance-v1.json").write_text(json.dumps({"registry": str(db)}))


def test_scan_preference_promoted_to_long_term_only(tmp_path):
    t = NOW - dt.timedelta(days=2)
    make_guidance(tmp_path, [
        ("guidance:u1", 2, {"text": "回答先给结论再给细节", "governance": {"tier": "stable"}, "derived_reason": "f9_promote_second_signal"}, t),
        ("guidance:u2", 1, {"text": "这次报告用表格", "governance": {"tier": "situational"}}, t),
    ])
    c = no_sampling(cfg())
    hc.scan(tmp_path, now=NOW, config=c, environ=ON)
    items = hc.overview(tmp_path, NOW, c)["items"]
    assert len(items) == 1 and items[0]["category"] == "user_only"
    question = items[0]["questions"][0]
    assert "先给结论" in question["text"] and "guidance:" not in question["text"] and question["type"] == "pick3"
    sinks = FakeSinks(tmp_path)
    res = hc.submit(items[0]["id"], {"q1": "B"}, root=tmp_path, sinks=sinks)
    assert res["followups"][0]["type"] == "advice"
    row = json.loads((tmp_path / "eval/human-checkup/preference-labels.jsonl").read_text().splitlines()[0])
    assert row["unit_id"] == "guidance:u1" and row["answer"] == "one_off" and row["verdict"] == "irrelevant"


def make_pairs(root, pairs):
    udir = root / "eval" / "utility"
    udir.mkdir(parents=True)
    conn = sqlite3.connect(udir / "credits.sqlite")
    conn.execute("CREATE TABLE pair_results (task_id TEXT PRIMARY KEY, check_id TEXT, host TEXT, family TEXT, model TEXT, kind TEXT, stratum TEXT,"
                 " outcome TEXT, stable INTEGER, basis TEXT, root_cause TEXT, n_memories INTEGER, batch_id TEXT, at TEXT, revoked_at TEXT)")
    conn.execute("CREATE TABLE pair_meta (task_id TEXT PRIMARY KEY, check_id TEXT, family TEXT, queue TEXT, outcome TEXT, delta REAL, scale TEXT,"
                 " sampling_json TEXT, judge_json TEXT, batch_id TEXT, at TEXT, revoked_at TEXT)")
    for tid, outcome, stable, delta, consistent in pairs:
        conn.execute("INSERT INTO pair_results VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                     (tid, f"chk-{tid}", "codex", "codex", "m", "dialog", "s", outcome, stable, "b", None, 2, "nightly-1", (NOW - dt.timedelta(hours=5)).isoformat()))
        if delta is not None:
            conn.execute("INSERT INTO pair_meta VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL)",
                         (tid, f"chk-{tid}", "codex", "q", outcome, delta, "v2", "{}", json.dumps({"runs": [{"consistent": consistent}]}), "nightly-1", NOW.isoformat()))
        pack = udir / "replay" / "nightly-1"
        (pack / "tasks").mkdir(parents=True, exist_ok=True)
        (pack / "results").mkdir(parents=True, exist_ok=True)
        (pack / "tasks" / f"{tid}.json").write_text(json.dumps({"task_id": tid, "prompt": f"虚构问题 {tid}"}, ensure_ascii=False))
        (pack / "results" / f"{tid}.json").write_text(json.dumps({"runs": [
            {"arm": "with_memory", "answer": f"带记忆的虚构回答 {tid}"}, {"arm": "without_memory", "answer": f"不带记忆的虚构回答 {tid}"}]}, ensure_ascii=False))
    conn.commit()
    conn.close()


def test_scan_pairs_blind_question_never_leaks_arm(tmp_path):
    make_pairs(tmp_path, [("t-close", "mem_helps", 1, 0.1, True), ("t-flip", "mem_helps", 1, 1.5, False), ("t-clear", "mem_helps", 1, 1.6, True)])
    c = no_sampling(cfg())
    hc.scan(tmp_path, now=NOW, config=c, environ=ON, rng=random.Random(3))
    view = hc.overview(tmp_path, NOW, c)
    assert {i["questions"][0]["ref"]["task_id"] for i in view["items"]} == {"t-close", "t-flip"}
    blob = json.dumps(view, ensure_ascii=False) + hc.start("all", root=tmp_path)["prompt"]
    assert "blind" not in blob and "with_memory" not in blob and '"private"' not in blob
    assert "回答甲" in blob and "回答乙" in blob
    item = view["items"][0]
    stored = hc._load_queue(tmp_path)["items"]
    mapping = next(i for i in stored if i["id"] == item["id"])["private"]["blind"]["q1"]
    sinks = FakeSinks(tmp_path)
    hc.submit(item["id"], {"q1": "A"}, root=tmp_path, sinks=sinks)
    label = json.loads((tmp_path / "eval/utility/human-labels.jsonl").read_text().splitlines()[0])
    assert label["human_pick"] == mapping["A"] and label["tie"] is False and label["batch_id"] == "nightly-1"
    assert label["task_id"] == item["questions"][0]["ref"]["task_id"] and "judge_delta" in label


def test_blind_order_is_randomized(tmp_path):
    make_pairs(tmp_path, [(f"t{i}", "tie", 0, None, None) for i in range(12)])
    c = no_sampling(cfg(weekly_cap=50))
    hc.scan(tmp_path, now=NOW, config=c, environ=ON, rng=random.Random(7))
    firsts = {i["private"]["blind"]["q1"]["A"] for i in hc._load_queue(tmp_path)["items"]}
    assert firsts == {"with", "without"}


def test_idle_calibration_fallback_after_quiet_period(tmp_path):
    c = cfg()
    for r in c["rules"]:
        if r["id"] == "calibration_sample":
            r["enabled"] = False
    hc.scan(tmp_path, now=NOW - dt.timedelta(days=40), config=c, environ=ON)  # 第一次扫描记下起点
    kb_run(tmp_path, NOW - dt.timedelta(days=3), [batch("g1", sources=4, diff=[{"id": "第 1 处", "change": "改写", "before": "a", "after": "b"}])])
    report = hc.scan(tmp_path, now=NOW, config=c, environ=ON)
    assert len(report["calibration"]) == 1
    assert hc.overview(tmp_path, NOW, c)["items"][0]["rule"] == "idle_calibration"
    # 兜底之后 idle_days 内不再重复抽
    kb_run(tmp_path, NOW + dt.timedelta(days=1), [batch("g2", sources=4, diff=[{"id": "第 1 处", "change": "改写", "before": "c", "after": "d"}])], "ar-9")
    assert hc.scan(tmp_path, now=NOW + dt.timedelta(days=2), config=c, environ=ON)["calibration"] == []


def test_estimate_is_read_only(tmp_path):
    kb_run(tmp_path, dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1), [batch("h1", sources=1)])
    out = hc.estimate(tmp_path, days=28)
    assert out["by_rule"].get("weak_evidence_high_impact") == 1 and out["events"]["kb"] == 1
    assert not (tmp_path / "state" / "human-checkup").exists()


def test_prompt_has_two_parts_and_rules_for_agent(tmp_path):
    item_id = enq(tmp_path, "k")["item_id"]
    text = hc.overview(tmp_path, NOW)["items"][0]["prompt"]
    assert "【第一部分" in text and "【第二部分" in text and item_id in text
    for must in ("不许替我作答", "不许跳题", "盲测题不许透露", "human_checkup", "checkup start", "complete"):
        assert must in text
    assert "审核" not in text and "批准" not in text


def test_daily_notice_new_items_and_red_throttle(tmp_path):
    assert hc.daily_notice(tmp_path, {"queued": []}, NOW) is None
    item = enq(tmp_path, "k", rule_id="incident_rollback")["item_id"]
    assert hc.daily_notice(tmp_path, {"queued": [item]}, NOW)[0] == "EP：有事需要你判断"
    later = NOW + dt.timedelta(days=4)
    assert hc.daily_notice(tmp_path, {"queued": []}, later) is not None
    assert hc.daily_notice(tmp_path, {"queued": []}, later + dt.timedelta(days=1)) is None


def test_mcp_tool_listed_only_when_switch_on(monkeypatch):
    import evolving_profile_controller_mcp as mcp
    monkeypatch.setenv("EP_HUMAN_CHECKUP", "off")
    assert mcp._human_checkup_tools() == []
    monkeypatch.setenv("EP_HUMAN_CHECKUP", "on")
    assert [t["name"] for t in mcp._human_checkup_tools()] == ["human_checkup"]
    bad = mcp._human_checkup_call({"action": "submit", "item_id": "hc-none", "answers": {"q1": "A"}})
    assert bad["ok"] is False and bad["retryable_with_corrected_arguments"] is True


def test_cli_status_start_submit_complete(tmp_path, capsys):
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("hc_cli", Path(__file__).resolve().parent / "human-checkup.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    item_id = enq(tmp_path, "cli")["item_id"]
    assert cli.main(["--root", str(tmp_path), "status"]) == 0 and item_id in capsys.readouterr().out
    assert cli.main(["--root", str(tmp_path), "prompt"]) == 0 and "第二部分" in capsys.readouterr().out
    assert cli.main(["--root", str(tmp_path), "start", item_id, "--host", "codex"]) == 0
    capsys.readouterr()
    assert cli.main(["--root", str(tmp_path), "submit", item_id, "--answers", '{"q1":"C"}', "--comment", "虚构"]) == 0
    assert cli.main(["--root", str(tmp_path), "complete", item_id, "--summary", "说不清，未做改动"]) == 0
    capsys.readouterr()
    assert cli.main(["--root", str(tmp_path), "show", item_id]) == 0 and '"done"' in capsys.readouterr().out
    assert cli.main(["--root", str(tmp_path), "complete", item_id, "--summary", "再来一次"]) == 2


def test_calibration_sampling_is_capped_per_week(tmp_path):
    c = cfg(weekly_cap=50)
    for r in c["rules"]:
        if r["id"] == "calibration_sample":
            r["params"].update(rate=1.0, max_per_week=2)
    t = NOW - dt.timedelta(days=1)
    make_guidance(tmp_path, [(f"guidance:s{i}", 1, {"text": f"虚构情境偏好 {i}", "governance": {"tier": "situational"}}, t) for i in range(9)])
    assert len(hc.scan(tmp_path, now=NOW, config=c, environ=ON)["calibration"]) == 2
    make_more = sqlite3.connect(tmp_path / "guidance-v1" / "guidance.sqlite3")
    make_more.execute("INSERT INTO unit_revisions VALUES ('guidance:s99',1,'p',?,1,?)", (json.dumps({"text": "再来一条", "governance": {"tier": "situational"}}), (NOW + dt.timedelta(hours=1)).timestamp()))
    make_more.commit()
    make_more.close()
    assert hc.scan(tmp_path, now=NOW + dt.timedelta(hours=2), config=c, environ=ON)["calibration"] == []
