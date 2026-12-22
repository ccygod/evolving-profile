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
        self.signals, self.undone, self.retired, self.restored = [], [], [], []

    def kb_signal(self, **kw):
        self.signals.append(kw)
        return {"ok": True, "id": "n-fake"}

    def kb_undo(self, commit):
        self.undone.append(commit)
        return {"ok": True}

    def preference_retire(self, unit_id, revision, *, reason, tag):
        self.retired.append((unit_id, str(revision)))
        return {"ok": True}

    def preference_restore(self, unit_id, revision, *, tag):
        self.restored.append((unit_id, str(revision)))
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
    enq(tmp_path, "old")  # 刚发生的修订判断：14 天过期
    assert hc.expire_due(tmp_path, NOW + dt.timedelta(days=13)) == []
    gone = hc.expire_due(tmp_path, NOW + dt.timedelta(days=15))
    assert len(gone) == 1
    view = hc.overview(tmp_path, NOW + dt.timedelta(days=15))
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
    assert res["followups"] == [{"qid": "q1", "type": "undo", "auto": True, "commit": "abc1234", "status": "suggested",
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
    assert report["queued"] == [] and report["considered"] == {"kb": 0, "preference": 0, "pair": 0, "retired": 0, "delayed": 0}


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


def pref(text, tier="stable", quotes=(("2026-03-01", "doc-1"),), reason="f9_promote_second_signal", **gov):
    """虚构偏好条目：quotes 为 (日期, 会话) 列表，每条生成一句虚构原话。"""
    refs = [{"quote": f"虚构原话{i}：{text}", "stored_role": "user", "event_at": f"{day}T08:00:00+00:00", "document_id": doc}
            for i, (day, doc) in enumerate(quotes)]
    return {"text": text, "governance": {"tier": tier, **gov}, "derived_reason": reason, "evidence_refs": refs}


def test_scan_preference_only_single_session_or_conflict(tmp_path):
    t = NOW - dt.timedelta(days=2)
    make_guidance(tmp_path, [
        ("guidance:multi", 2, pref("回答先给结论再给细节", quotes=[("2026-02-01", "d1"), ("2026-02-20", "d2")]), t),  # 多会话无冲突：不问
        ("guidance:single", 2, pref("报告标题用动词开头", quotes=[("2026-03-01", "d9"), ("2026-03-01", "d9")]), t),  # 单会话：问
        ("guidance:clash", 2, pref("代码注释写中文", quotes=[("2026-02-01", "d3"), ("2026-02-15", "d4")], conflicts_with=["guidance:x"]), t),  # 冲突：问
        ("guidance:noquote", 2, {"text": "没有原话的偏好", "governance": {"tier": "stable"}, "derived_reason": "f9_promote_second_signal"}, t),
        ("guidance:u2", 1, pref("这次报告用表格", tier="situational", reason=""), t),
    ])
    c = no_sampling(cfg())
    hc.scan(tmp_path, now=NOW, config=c, environ=ON)
    items = {i["questions"][0]["ref"]["unit_id"]: i for i in hc.overview(tmp_path, NOW, c)["items"]}
    assert set(items) == {"guidance:single", "guidance:clash"}
    single = items["guidance:single"]["questions"][0]
    assert single["type"] == "pick4" and [o["text"].split("：")[0] for o in single["options"]] == ["一直是这样", "只是那一次", "以前常这样，但以后想改", "不对"]
    assert "· 2026-03-01：“虚构原话0" in single["text"] and "只在 2026-03-01 的一次对话里出现过" in single["text"]
    assert "回想最近几次，你实际是不是这样做的？" in single["text"] and "guidance:" not in single["text"]
    clash = items["guidance:clash"]["questions"][0]["text"]
    assert "2026-02-01" in clash and "2026-02-15" in clash and "可能互相矛盾" in clash and "一次对话" not in clash
    assert items["guidance:single"]["category"] == "user_only"
    # 偏好题 30 天过期
    assert hc._parse(items["guidance:single"]["expires_at"]) == NOW + dt.timedelta(days=30)


def test_preference_question_quotes_capped_at_three_and_none_without_quotes():
    ev = {"text": "虚构偏好", "applies_when": "", "unit_id": "u", "revision": 1, "tier": "stable", "sessions": 5, "conflict": False,
          "quotes": [{"quote": f"第{i}句" + "长" * 200, "at": NOW - dt.timedelta(days=10 - i), "session": f"s{i}"} for i in range(5)]}
    q = hc._preference_question(ev, hc.load_config())
    assert q["text"].count("· ") == 3 and "共 5 条，列出 3 条" in q["text"] and "第4句" in q["text"] and "第0句" not in q["text"]
    assert all(len(line) < 120 for line in q["text"].splitlines() if line.startswith("· "))
    assert hc._preference_question({**ev, "quotes": []}, hc.load_config()) is None


@pytest.mark.parametrize("choice,answer,verdict,followup,agree", [
    ("A", "long_term", "good", None, True),
    ("B", "one_off", "irrelevant", "advice", False),
    ("C", "past_habit", "irrelevant", "retire", None),
    ("D", "wrong", "harmful", "advice", False),
])
def test_preference_four_options_write_back(tmp_path, choice, answer, verdict, followup, agree):
    make_guidance(tmp_path, [("guidance:single", 2, pref("报告标题用动词开头"), NOW - dt.timedelta(days=1))])
    c = no_sampling(cfg())
    hc.scan(tmp_path, now=NOW, config=c, environ=ON)
    item = hc.overview(tmp_path, NOW, c)["items"][0]
    sinks = FakeSinks(tmp_path)
    res = hc.submit(item["id"], {"q1": choice}, root=tmp_path, sinks=sinks)
    row = json.loads((tmp_path / "eval/human-checkup/preference-labels.jsonl").read_text().splitlines()[0])
    assert row["answer"] == answer and row["verdict"] == verdict and row["question_version"] == 2
    assert (res["followups"][0]["type"] if res["followups"] else None) == followup
    freq = hc.frequency_view(tmp_path, c)["rules"]["preference_long_term"]
    assert (freq["agree"], freq["disagree"]) == ({True: (1, 0), False: (0, 1), None: (0, 0)}[agree])
    if followup == "retire":
        assert res["followups"][0]["auto"] is True and "不删除" in res["followups"][0]["why"]
        out = hc.apply_followup(item["id"], "q1", root=tmp_path, sinks=sinks)
        assert out["ok"] and sinks.retired == [("guidance:single", "2")]


def test_retire_uses_existing_guidance_supersede_channel(tmp_path):
    make_guidance(tmp_path, [("guidance:single", "r2", pref("报告标题用动词开头"), NOW - dt.timedelta(days=1))])
    res = hc.Sinks(tmp_path).preference_retire("guidance:single", "r2", reason="虚构：以后想改", tag="hc-x-q1")
    assert res["ok"] and res["state"] == "superseded" and res["superseded_by"] == "human_checkup:hc-x-q1"
    conn = sqlite3.connect(tmp_path / "guidance-v1" / "guidance.sqlite3")
    assert conn.execute("SELECT state FROM unit_audits WHERE unit_id='guidance:single'").fetchone()[0] == "superseded"
    assert conn.execute("SELECT count(*) FROM unit_revisions WHERE unit_id='guidance:single'").fetchone()[0] == 1  # 历史保留，不删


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


def test_answers_the_reader_cannot_judge_make_no_question(tmp_path):
    make_pairs(tmp_path, [("t-en", "mem_helps", 1, 0.1, True)])
    f = tmp_path / "eval" / "utility" / "replay" / "nightly-1" / "results" / "t-en.json"
    ev = {"batch_id": "nightly-1", "task_id": "t-en", "check_id": "c", "outcome": "mem_helps", "delta": .1, "consistent": True}
    assert hc._pair_question(tmp_path, ev, random.Random(3))
    f.write_text(f.read_text().replace("不带记忆的虚构回答", "Start from the user request, then list every constraint. 结论 "))
    assert hc._pair_question(tmp_path, ev, random.Random(3)) is None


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
    make_guidance(tmp_path, [(f"guidance:s{i}", 1, pref(f"虚构情境偏好 {i}", tier="situational", reason=""), t) for i in range(9)])
    assert len(hc.scan(tmp_path, now=NOW, config=c, environ=ON)["calibration"]) == 2
    make_more = sqlite3.connect(tmp_path / "guidance-v1" / "guidance.sqlite3")
    make_more.execute("INSERT INTO unit_revisions VALUES ('guidance:s99',1,'p',?,1,?)", (json.dumps(pref("再来一条", tier="situational", reason=""), ensure_ascii=False), (NOW + dt.timedelta(hours=1)).timestamp()))
    make_more.commit()
    make_more.close()
    assert hc.scan(tmp_path, now=NOW + dt.timedelta(hours=2), config=c, environ=ON)["calibration"] == []


# ----------------------------------------------------------------- WP-815：类别频率状态机

def test_frequency_steps_down_after_streak_and_recovers_on_two_disagreements(tmp_path):
    c = cfg()
    for _ in range(19):
        hc.freq_record("taste_rule", True, root=tmp_path, config=c, now=NOW)
    assert hc.frequency_view(tmp_path, c)["rules"]["taste_rule"]["level"] == 0
    row = hc.freq_record("taste_rule", True, root=tmp_path, config=c, now=NOW)
    assert row["level"] == 1 and row["streak"] == 0
    assert hc.freq_ratio(c, hc._load_freq(tmp_path), "taste_rule") == 0.5
    for _ in range(20):
        hc.freq_record("taste_rule", True, root=tmp_path, config=c, now=NOW)
    for _ in range(20):
        hc.freq_record("taste_rule", True, root=tmp_path, config=c, now=NOW)
    view = hc.frequency_view(tmp_path, c)["rules"]["taste_rule"]
    assert view["level"] == 3 and view["ratio"] == 0.0 and view["label"] == "只走校准抽样" and view["can_step_down"] is False
    # 回升：降频后最近 10 次里 2 次不一致
    hc.freq_record("taste_rule", False, root=tmp_path, config=c, now=NOW)
    assert hc.frequency_view(tmp_path, c)["rules"]["taste_rule"]["level"] == 3
    hc.freq_record("taste_rule", True, root=tmp_path, config=c, now=NOW)
    hc.freq_record("taste_rule", False, root=tmp_path, config=c, now=NOW)
    view = hc.frequency_view(tmp_path, c)["rules"]["taste_rule"]
    assert view["level"] == 0 and view["ratio"] == 1.0 and "不一致" in view["last_change"]["why"]
    # 在 0 档的不一致只是打断连续一致，不会再“回升”
    hc.freq_record("taste_rule", False, root=tmp_path, config=c, now=NOW)
    assert hc.frequency_view(tmp_path, c)["rules"]["taste_rule"]["level"] == 0
    events = [json.loads(x) for x in (tmp_path / "state/human-checkup/events.jsonl").read_text().splitlines()]
    assert [e["to"] for e in events if e["kind"] == "freq_change"] == [1, 2, 3, 0]


def test_frequency_state_persists_and_reloads(tmp_path):
    c = cfg()
    for _ in range(20):
        hc.freq_record("judge_disagreement", True, root=tmp_path, config=c, now=NOW)
    raw = json.loads((tmp_path / "state/human-checkup/frequency.json").read_text())
    assert raw["schema"] == "ep.human_check.frequency.v1" and raw["rules"]["judge_disagreement"]["level"] == 1
    # 换一个“进程”：只靠落盘文件恢复
    assert hc.frequency_view(tmp_path, hc.load_config())["rules"]["judge_disagreement"]["label"] == "只问一半"


def test_frequency_manual_reset_and_model_change(tmp_path):
    c = cfg()
    for rid in ("taste_rule", "incident_rollback"):
        for _ in range(20):
            hc.freq_record(rid, True, root=tmp_path, config=c, now=NOW)
    assert hc.freq_reset(["taste_rule"], reason="提示词大改", root=tmp_path, config=c, now=NOW)["reset"] == ["taste_rule"]
    v = hc.frequency_view(tmp_path, c)["rules"]
    assert v["taste_rule"]["level"] == 0 and v["incident_rollback"]["level"] == 1
    assert hc.freq_check_models({"executor": "m-a", "judge": "j-a"}, root=tmp_path, config=c, now=NOW) == {"changed": False, "first": True}
    assert hc.freq_check_models({"executor": "m-a", "judge": "j-a"}, root=tmp_path, config=c, now=NOW) == {"changed": False}
    res = hc.freq_check_models({"executor": "m-a", "judge": "j-b"}, root=tmp_path, config=c, now=NOW)
    assert res["changed"] and "裁判模型" in res["why"] and "incident_rollback" in res["reset"]
    assert hc.frequency_view(tmp_path, c)["rules"]["incident_rollback"]["level"] == 0
    # 拿不到模型名时不动
    assert hc.freq_check_models(None, root=tmp_path, config=c, now=NOW) == {"changed": False}


def test_scan_resets_frequency_when_model_changes(tmp_path):
    c = no_sampling(cfg())
    for _ in range(20):
        hc.freq_record("weak_evidence_high_impact", True, root=tmp_path, config=c, now=NOW)
    hc.scan(tmp_path, now=NOW, config=c, environ=ON, model_fingerprint={"executor": "m1", "judge": "j1"})
    assert hc.frequency_view(tmp_path, c)["rules"]["weak_evidence_high_impact"]["level"] == 1
    rep = hc.scan(tmp_path, now=NOW + dt.timedelta(hours=1), config=c, environ=ON, model_fingerprint={"executor": "m2", "judge": "j1"})
    assert rep["frequency_reset"]["changed"] and hc.frequency_view(tmp_path, c)["rules"]["weak_evidence_high_impact"]["level"] == 0


def test_lowest_level_only_calibration_and_answer_counts_for_original_rule(tmp_path):
    c = cfg()
    for r in c["rules"]:
        if r["id"] == "calibration_sample":
            r["params"]["rate"] = 1.0
    data = {"schema": hc.FREQ_SCHEMA, "rules": {"weak_evidence_high_impact": {"level": 3}}, "models": None}
    (tmp_path / "state/human-checkup").mkdir(parents=True)
    (tmp_path / "state/human-checkup/frequency.json").write_text(json.dumps(data))
    kb_run(tmp_path, NOW - dt.timedelta(days=1), [batch("w1", sources=1)])
    rep = hc.scan(tmp_path, now=NOW, config=c, environ=ON, model_fingerprint=None)
    assert rep["frequency_skipped"] == [{"rule": "weak_evidence_high_impact", "object_key": "kb:w1:0"}]
    item = hc.overview(tmp_path, NOW, c)["items"][0]
    assert item["rule"] == "calibration_sample" and item["source"]["would_rule"] == "weak_evidence_high_impact"
    hc.submit(item["id"], {"q1": "B"}, root=tmp_path, sinks=FakeSinks(tmp_path))
    v = hc.frequency_view(tmp_path, c)["rules"]
    assert v["calibration_sample"]["disagree"] == 1 and v["weak_evidence_high_impact"]["disagree"] == 1


def test_frequency_half_level_samples_deterministically(tmp_path):
    c = no_sampling(cfg(weekly_cap=100, weekly_question_cap=100))
    (tmp_path / "state/human-checkup").mkdir(parents=True)
    (tmp_path / "state/human-checkup/frequency.json").write_text(json.dumps({"rules": {"weak_evidence_high_impact": {"level": 1}}}))
    kb_run(tmp_path, NOW - dt.timedelta(days=1), [batch(f"h{i}", sources=1, diff=[{"id": f"g-{i}", "change": "改写", "before": "a", "after": "b"},
                                                                               {"id": f"g-{i + 100}", "change": "新增", "before": None, "after": "c"}])
                                                  for i in range(40)])
    rep = hc.scan(tmp_path, now=NOW, config=c, environ=ON, model_fingerprint=None)
    assert 10 <= len(rep["queued"]) <= 30 and len(rep["queued"]) + len(rep["frequency_skipped"]) == 40


def test_frequency_off_keeps_selection_identical(tmp_path):
    c = no_sampling(cfg())
    c["frequency"]["enabled"] = False
    (tmp_path / "state/human-checkup").mkdir(parents=True)
    (tmp_path / "state/human-checkup/frequency.json").write_text(json.dumps({"rules": {"weak_evidence_high_impact": {"level": 3}}}))
    kb_run(tmp_path, NOW - dt.timedelta(days=1), [batch("aaa1111", sources=1)])
    rep = hc.scan(tmp_path, now=NOW, config=c, environ=ON, model_fingerprint={"executor": "x", "judge": "y"})
    assert len(rep["queued"]) == 1 and rep["frequency_skipped"] == [] and "frequency_reset" not in rep
    assert hc.freq_ratio(c, hc._load_freq(tmp_path), "weak_evidence_high_impact") == 1.0


def test_judge_pair_agreement_feeds_frequency(tmp_path):
    make_pairs(tmp_path, [("t-close", "mem_helps", 1, 0.1, True)])
    c = no_sampling(cfg())
    hc.scan(tmp_path, now=NOW, config=c, environ=ON, rng=random.Random(3), model_fingerprint=None)
    item = hc._load_queue(tmp_path)["items"][0]
    with_key = next(k for k, v in item["private"]["blind"]["q1"].items() if v == "with")
    hc.submit(item["id"], {"q1": with_key}, root=tmp_path, sinks=FakeSinks(tmp_path))
    assert hc.frequency_view(tmp_path, c)["rules"]["judge_disagreement"]["agree"] == 1


# ----------------------------------------------------------------- WP-815：出题助手、题数控量、按类别过期

def test_prompt_live_questions_off_by_default_with_new_prohibitions(tmp_path):
    enq(tmp_path, "k")
    text = hc.overview(tmp_path, NOW)["items"][0]["prompt"]
    assert "现场补测（可选" not in text and "L1" not in text and '"live"' not in text
    for must in ("原样转述", "不许改写", "不许调整选项顺序", "不许补充你自己的看法", "在我作答之前，不许透露系统或裁判的结论",
                 "不许自己去找材料、加题或现场补测", "action\\\":\\\"apply" if False else '"action":"apply"'):
        assert must in text, must
    c = cfg()
    c["prompt"]["live_questions"] = True
    live = hc.prompt_for(hc._load_queue(tmp_path)["items"], config=c)
    assert "现场补测（可选，最多 2 道）" in live and "不许自己去找材料" not in live


def test_claim_caps_questions_and_tells_what_is_left(tmp_path):
    c = cfg(weekly_cap=50, weekly_question_cap=50)
    ids = [enq(tmp_path, f"k{i}", c=c, now=NOW + dt.timedelta(minutes=i))["item_id"] for i in range(12)]
    view = hc.overview(tmp_path, NOW + dt.timedelta(hours=1), c)
    assert view["claim"] == {"ids": ids[:10], "questions": 10, "left_items": 2, "left_questions": 2}
    assert "一共 10 道题" in view["prompt_all"] and "队列里还剩 2 条（2 道题）这次不做，留到下次再清" in view["prompt_all"]
    assert ids[10] not in view["prompt_all"]
    started = hc.start("all", root=tmp_path, now=NOW)
    assert started["count"] == 10 and started["questions"] == 10 and started["deferred"]["items"] == 2
    assert "还剩 2 条" in started["prompt"]
    pending = [i for i in hc._load_queue(tmp_path)["items"] if i["status"] == "pending"]
    assert [i["id"] for i in pending] == ids[10:]
    # 明确点名超过 10 题也只领 10 题
    many = [enq(tmp_path, f"m{i}", c=c, questions=[q("q1"), q("q2"), q("q3")])["item_id"] for i in range(4)]
    res = hc.start(many, root=tmp_path, now=NOW)
    assert res["questions"] == 9 and res["deferred"]["ids"][0] == many[3]


def test_weekly_question_cap_and_counts_in_overview(tmp_path):
    c = cfg(weekly_cap=10, weekly_question_cap=5)
    two = [q("q1"), q("q2")]
    assert enq(tmp_path, "a", c=c, questions=two)["status"] == "queued"
    assert enq(tmp_path, "b", c=c, questions=two)["status"] == "queued"
    assert enq(tmp_path, "c", c=c, questions=two) == {"status": "dropped", "reason": "weekly_cap"}  # 6 > 5 且同优先级
    hi = enq(tmp_path, "d", rule_id="incident_rollback", c=c, questions=two)  # 优先级高：挤掉一条
    assert hi["status"] == "queued"
    view = hc.overview(tmp_path, NOW, c)
    assert view["week_used"] == 2 and view["week_questions"] == 4 and view["weekly_question_cap"] == 5 and view["weekly_cap"] == 10


def test_expiry_by_category(tmp_path):
    c = cfg()
    assert hc.expire_days_for(c, "judge_disagreement") == 14
    assert hc.expire_days_for(c, "incident_rollback") == 14
    assert hc.expire_days_for(c, "preference_long_term") == 30
    assert hc.expire_days_for(c, "preference_long_term", "calibration") == 14  # 校准抽样一律 14 天
    item_id = enq(tmp_path, "pair", rule_id="judge_disagreement", c=c)["item_id"]
    item = next(i for i in hc._load_queue(tmp_path)["items"] if i["id"] == item_id)
    assert hc._parse(item["expires_at"]) == NOW + dt.timedelta(days=14)
    c["rules"] = [dict(r, expire_days=21) if r["id"] == "judge_disagreement" else r for r in c["rules"]]  # 可配
    assert hc.expire_days_for(c, "judge_disagreement") == 21


# ----------------------------------------------------------------- WP-815：两条新规则

def test_retired_in_use_kb_supersede_with_recent_hits(tmp_path):
    kp = tmp_path / "knowledge-plane"
    kp.mkdir(parents=True)
    at = NOW - dt.timedelta(days=1)
    rows = [{"at": at.isoformat(), "type": "applied", "id": "mg-1", "title": "虚构新规范", "kb_id": "kb-new",
             "superseded": {"path": "wiki/旧规范.md", "kb_id": "kb-old", "commit": "c0ffee1"}},
            {"at": at.isoformat(), "type": "applied", "id": "mg-2", "title": "另一篇", "kb_id": "kb-n2",
             "superseded": {"path": "wiki/没人用.md", "kb_id": "kb-o2", "commit": "c0ffee2"}}]
    (kp / "merge-ledger.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows))
    audit = [{"at": (at - dt.timedelta(days=3)).isoformat(), "kind": "search", "action": "search", "hits": [{"doc": "main:wiki/旧规范.md", "rank": 1}]},
             {"at": (at - dt.timedelta(days=2)).isoformat(), "kind": "read", "action": "read", "path": "wiki/旧规范.md"},
             {"at": (at - dt.timedelta(days=40)).isoformat(), "kind": "read", "action": "read", "path": "wiki/没人用.md"}]
    (kp / "audit.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in audit))
    c = no_sampling(cfg())
    rep = hc.scan(tmp_path, now=NOW, config=c, environ=ON, model_fingerprint=None)
    assert rep["considered"]["retired"] == 2 and len(rep["queued"]) == 1
    item = hc.overview(tmp_path, NOW, c)["items"][0]
    assert item["rule"] == "retired_in_use" and "被用到过 2 次" in item["questions"][0]["text"] and "换得对不对" in item["questions"][0]["text"]
    sinks = FakeSinks(tmp_path)
    res = hc.submit(item["id"], {"q1": "B"}, root=tmp_path, sinks=sinks)
    assert res["followups"][0]["type"] == "undo" and res["followups"][0]["commit"] == "c0ffee1"
    hc.apply_followup(item["id"], "q1", root=tmp_path, sinks=sinks)
    assert sinks.undone == ["c0ffee1"]


def test_retired_in_use_preference_dedupe_with_receipts_and_restore(tmp_path):
    at = NOW - dt.timedelta(days=1)
    make_guidance(tmp_path, [("guidance:dup", "r1", pref("回答先给结论"), at - dt.timedelta(days=60)),
                             ("guidance:keep", "r1", pref("先给结论再讲细节"), at - dt.timedelta(days=60))])
    g = tmp_path / "guidance-v1"
    (g / "consolidation-log.jsonl").write_text(json.dumps({"at": at.isoformat(), "unit_id": "guidance:dup", "revision": "r1",
                                                           "superseded_by": "guidance:keep", "previous_audit": {"state": "approved"}}))
    (g / "receipts").mkdir()
    for i in range(3):
        (g / "receipts" / f"r{i}.json").write_text(json.dumps({"at": (at - dt.timedelta(days=i + 1)).timestamp(),
                                                               "guidance_items": [{"id": "guidance:dup"}], "record_ids": []}))
    c = no_sampling(cfg())
    hc.scan(tmp_path, now=NOW, config=c, environ=ON, model_fingerprint=None)
    item = next(i for i in hc.overview(tmp_path, NOW, c)["items"] if i["rule"] == "retired_in_use")
    text = item["questions"][0]["text"]
    assert "回答先给结论" in text and "先给结论再讲细节" in text and "被用到过 3 次" in text
    sinks = FakeSinks(tmp_path)
    res = hc.submit(item["id"], {"q1": "B"}, root=tmp_path, sinks=sinks)
    assert res["followups"][0]["type"] == "restore"
    hc.apply_followup(item["id"], "q1", root=tmp_path, sinks=sinks)
    assert sinks.restored == [("guidance:dup", "r1")]
    # 真实恢复通道：按去重日志的原审计状态写回
    out = hc.Sinks(tmp_path).preference_restore("guidance:dup", "r1", tag="t")
    assert out == {"ok": True, "unit_id": "guidance:dup", "state": "approved"}


def test_enqueue_retired_in_use_entry_point(tmp_path):
    c = cfg()
    assert hc.enqueue_retired_in_use(store="memory", memory_id="m-1", text="虚构记忆", hits=0, root=tmp_path, config=c,
                                     now=NOW, environ=ON) == {"status": "not_needed"}
    res = hc.enqueue_retired_in_use(store="memory", memory_id="m-1", text="虚构记忆", hits=4, root=tmp_path, config=c, now=NOW, environ=ON)
    assert res["status"] == "queued"
    item = hc.overview(tmp_path, NOW, c)["items"][0]
    assert "最近被用到过 4 次" in item["questions"][0]["text"]
    res = hc.submit(item["id"], {"q1": "B"}, root=tmp_path, sinks=FakeSinks(tmp_path))
    assert res["followups"][0]["type"] == "advice"


def fires(root, day, rule_id, n):
    d = root / "audit" / "mechanism-fires"
    d.mkdir(parents=True, exist_ok=True)
    with (d / f"{day.date().isoformat()}.jsonl").open("a") as fh:
        for _ in range(n):
            fh.write(json.dumps({"at": day.isoformat(), "id": rule_id}) + "\n")


def test_delayed_review_after_14_days_and_5_uses_once(tmp_path):
    c = no_sampling(cfg())
    applied = NOW - dt.timedelta(days=20)
    kb_run(tmp_path, applied, [batch("d1", sources=4, diff=[{"id": "g-5", "change": "改写", "before": "旧", "after": "新"}]),
                               batch("d2", sources=4, diff=[{"id": "g-6", "change": "改写", "before": "旧", "after": "新"}])])
    fires(tmp_path, applied + dt.timedelta(days=2), "g-5", 5)
    fires(tmp_path, applied + dt.timedelta(days=3), "g-6", 3)
    rep = hc.scan(tmp_path, now=NOW, config=c, environ=ON, model_fingerprint=None)
    items = [i for i in hc.overview(tmp_path, NOW, c)["items"] if i["rule"] == "delayed_review"]
    assert rep["considered"]["delayed"] == 2 and len(items) == 1
    text = items[0]["questions"][0]["text"]
    assert "大约 20 天前" in text and "被用到约 5 次" in text and "帮上忙了还是添乱了" in text and items[0]["category"] == "delayed"
    rep2 = hc.scan(tmp_path, now=NOW + dt.timedelta(days=1), config=c, environ=ON, model_fingerprint=None)
    assert not [x for x in rep2["queued"] + rep2["merged"]]  # 每批只问一次
    sinks = FakeSinks(tmp_path)
    res = hc.submit(items[0]["id"], {"q1": "B"}, root=tmp_path, sinks=sinks)
    assert sinks.signals and res["followups"][0]["type"] == "undo"
    assert hc.frequency_view(tmp_path, c)["rules"]["delayed_review"]["disagree"] == 1


def test_delayed_review_without_usage_logs_goes_by_days_and_says_so(tmp_path):
    c = no_sampling(cfg())
    kb_run(tmp_path, NOW - dt.timedelta(days=15), [batch("d9", sources=4, diff=[{"id": "g-9", "change": "改写", "before": "a", "after": "b"}])])
    kb_run(tmp_path, NOW - dt.timedelta(days=5), [batch("d8", sources=4, diff=[{"id": "g-8", "change": "改写", "before": "a", "after": "b"}])], "ar-2")
    hc.scan(tmp_path, now=NOW, config=c, environ=ON, model_fingerprint=None)
    items = [i for i in hc.overview(tmp_path, NOW, c)["items"] if i["rule"] == "delayed_review"]
    assert len(items) == 1 and "拿不到它被用到的次数，只按天数" in items[0]["questions"][0]["text"]
    assert items[0]["questions"][0]["ref"]["uncounted"] is True


def test_self_consistency_off_by_default_and_never_writes_back(tmp_path):
    c = no_sampling(cfg())
    assert hc.rule(c, "self_consistency") is None  # 默认关
    make_guidance(tmp_path, [("guidance:single", 2, pref("报告标题用动词开头"), NOW - dt.timedelta(days=45))])
    hc.scan(tmp_path, now=NOW - dt.timedelta(days=44), config=c, environ=ON, model_fingerprint=None)
    old = hc.overview(tmp_path, NOW - dt.timedelta(days=44), c)["items"][0]
    hc.submit(old["id"], {"q1": "A"}, root=tmp_path, sinks=FakeSinks(tmp_path), now=NOW - dt.timedelta(days=43))
    hc.complete(old["id"], "确认是长期习惯，未改动。", root=tmp_path, now=NOW - dt.timedelta(days=43))
    assert "self_consistency" not in hc.scan(tmp_path, now=NOW, config=c, environ=ON, model_fingerprint=None)
    for r in c["rules"]:
        if r["id"] == "self_consistency":
            r["enabled"] = True
    rep = hc.scan(tmp_path, now=NOW + dt.timedelta(hours=1), config=c, environ=ON, model_fingerprint=None)
    redo = next(i for i in hc.overview(tmp_path, NOW, c)["items"] if i["id"] == rep["self_consistency"])
    assert redo["category"] == "consistency" and redo["questions"][0]["text"] == old["questions"][0]["text"]
    assert "private" not in redo and "原样" not in redo["reason"]
    labels_before = (tmp_path / "eval/human-checkup/preference-labels.jsonl").read_text()
    freq_before = hc.frequency_view(tmp_path, c)["rules"]["preference_long_term"]
    sinks = FakeSinks(tmp_path)
    res = hc.submit(redo["id"], {"q1": "B"}, root=tmp_path, sinks=sinks)
    assert res["followups"] == [] and sinks.retired == [] and sinks.signals == []
    assert (tmp_path / "eval/human-checkup/preference-labels.jsonl").read_text() == labels_before
    assert hc.frequency_view(tmp_path, c)["rules"]["preference_long_term"] == freq_before
    row = json.loads((tmp_path / "eval/human-checkup/self-consistency.jsonl").read_text().splitlines()[0])
    assert row["first"] == "A" and row["second"] == "B" and row["same"] is False and row["original_item"] == old["id"]
    # 每月最多一次
    assert "self_consistency" not in hc.scan(tmp_path, now=NOW + dt.timedelta(days=5), config=c, environ=ON, model_fingerprint=None)


# ----------------------------------------------------------------- WP-815：规则表大白话、旧格式兼容

def test_rule_table_rendered_without_config_names(tmp_path):
    view = hc.overview(tmp_path, NOW)
    blob = "\n".join(r[k] for r in view["rules"] for k in ("when", "exit"))
    for name in ("window_days", "min_changes", "max_sources", "tie_band", "taste_markers", "global_doc_markers", "rate",
                 "max_per_week", "idle_days", "batch", "hit_window_days", "min_hits", "after_days", "min_fires", "dormant_days",
                 "min_age_days", "step", "recover_window", "recover_disagree", "{"):
        assert name not in blob, name
    rules = {r["id"]: r for r in view["rules"]}
    assert "30 天内被系统自动改了 2 次及以上" in rules["flip_flop_rule"]["when"]
    assert "随机抽 4%" in rules["calibration_sample"]["when"] and "每周最多 2 条" in rules["calibration_sample"]["when"]
    assert "“说明书”、“通则”" in rules["high_impact_revision"]["when"]
    assert "连续 20 次" in rules["taste_rule"]["exit"] and "最近 10 次里有 2 次" in rules["taste_rule"]["exit"]
    assert rules["taste_rule"]["frequency"]["label"] == "全部入队" and rules["preference_long_term"]["expire_days"] == 30
    assert "永不" not in json.dumps(hc.load_config(), ensure_ascii=False)
    for r in hc.load_config()["rules"]:
        assert r["category"] in hc.CATEGORIES


def test_old_format_items_still_show_claim_submit_and_undo(tmp_path):
    """WP-811 时写下的条目（三选一偏好题、没有 auto 标记的 undo、旧的过期时间）升级后照常可用。"""
    old_pref = {"schema": "ep.human_check.item.v1", "id": "hc-20260301-aaaaaa", "created_at": "2026-03-01T00:00:00+00:00",
                "rule": "preference_long_term", "category": "user_only", "reason": "旧理由", "priority": 2, "object_key": "pref:guidance:old",
                "source": {"module": "preference"}, "expires_at": "2026-03-31T00:00:00+00:00", "status": "pending", "calibration": False,
                "questions": [{"qid": "q1", "type": "pick3", "text": "系统记下了你的一条习惯：“虚构”\n这是你的长期习惯吗？",
                               "options": [{"key": "A", "text": "是，这是我的长期习惯"}, {"key": "B", "text": "只是那一次的要求"},
                                           {"key": "C", "text": "不对，我不是这样"}],
                               "ref": {"kind": "preference", "unit_id": "guidance:old", "revision": 1}}], "private": {}}
    old_kb = {**old_pref, "id": "hc-20260301-bbbbbb", "rule": "weak_evidence_high_impact", "category": "uncertain",
              "object_key": "kb:old:0", "status": "submitted", "answers": {"q1": {"choice": "B", "note": ""}},
              "questions": [{"qid": "q1", "type": "judge", "text": "旧题", "options": [{"key": "A", "text": "改得对"}, {"key": "B", "text": "改错了"}, {"key": "C", "text": "说不清"}],
                             "ref": {"kind": "kb_revision", "commit": "0ld0001"}}],
              "followups": [{"qid": "q1", "type": "undo", "commit": "0ld0001", "status": "suggested", "why": "旧建议"}]}
    (tmp_path / "state/human-checkup").mkdir(parents=True)
    (tmp_path / "state/human-checkup/queue.json").write_text(json.dumps({"schema": "ep.human_check.queue.v1", "items": [old_pref, old_kb], "meta": {}}, ensure_ascii=False))
    when = dt.datetime(2026, 3, 5, tzinfo=dt.timezone.utc)
    view = hc.overview(tmp_path, when)
    assert view["count"] == 2 and view["claim"]["ids"] == ["hc-20260301-aaaaaa"] and "hc-20260301-aaaaaa" in view["prompt_all"]
    assert hc.start(["hc-20260301-aaaaaa"], root=tmp_path, now=when)["count"] == 1
    sinks = FakeSinks(tmp_path)
    res = hc.submit("hc-20260301-aaaaaa", {"q1": "C"}, root=tmp_path, sinks=sinks)  # 旧题 C = 不对
    row = json.loads((tmp_path / "eval/human-checkup/preference-labels.jsonl").read_text().splitlines()[0])
    assert row["answer"] == "wrong" and row["question_version"] == 1 and res["followups"][0]["type"] == "advice"
    assert hc.undo("hc-20260301-bbbbbb", "q1", root=tmp_path, sinks=sinks)["ok"] and sinks.undone == ["0ld0001"]
    assert hc.complete("hc-20260301-bbbbbb", "已撤销旧修订。", root=tmp_path)["ok"]


def test_questions_carry_plain_guide_example_and_option_consequences():
    """每类题都带“怎么选”和例子；选项写明选了之后会怎样；列表不以方括号形式露出。"""
    at = dt.datetime(2026, 1, 5, tzinfo=dt.timezone.utc)
    retired = hc._retired_question({"store": "preference", "at": at, "hits": 2, "text": "虚构旧条", "canonical_text": "虚构新条",
                                    "unit_id": "u1", "revision": "r1"})
    assert "【原来那条（已停用）】“虚构旧条”" in retired["text"] and "【现在这条（在用）】“虚构新条”" in retired["text"]
    kb = hc._kb_question({"diff": [{"change": "改动", "before": "虚构前", "after": "虚构后"}], "title": "虚构文档", "target": "", "commit": "c1",
                          "run_id": "r", "target_kb_id": None, "rule_ids": [], "reverted": False})
    pref = hc._preference_question({"text": "虚构习惯", "applies_when": ["场合甲", "场合乙"], "quotes": [{"at": at, "quote": "虚构原话"}],
                                    "sessions": 1, "conflict": False, "tier": "stable", "unit_id": "u2", "revision": "r2"})
    assert "【适用场合】场合甲；场合乙" in pref["text"] and "['" not in pref["text"]
    for q in (retired, kb, pref):
        assert "【要你判断】" in q["text"] and "【怎么选】" in q["text"] and "【举个例子】" in q["text"]
        assert all("选了之后" in o["text"] for o in q["options"])
