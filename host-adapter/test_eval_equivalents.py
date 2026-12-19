"""WP-804：等价出处池、要点判分、聚类统计、盲答筛选。全部用虚构题与假读取函数，不连服务、不调模型。"""
import copy
import importlib.util
import io
import json
from pathlib import Path

import pytest

from lib import blind_screen as bs
from lib import eval_stats as s
from lib import memory_eval as me

HERE = Path(__file__).resolve().parent


def q(**over):
    base = {"id": "t-1", "group": "anchor", "kind": "preference", "question": "虚构：小橘喜欢什么颜色？", "as_of": None,
            "expected": {"answer": "橙色", "must_include": [], "must_not_include": [], "source_ids": ["mem-1"]},
            "check": "source_hit", "tool": "user_recall", "origin": {"type": "manual", "ref": "fx"},
            "needs_memory": True, "notes": ""}
    exp = over.pop("expected", None)
    base.update(over)
    if exp is not None:
        base["expected"] = {**base["expected"], **exp}
    return base


def read(*cands, error=None):
    cands = [dict(c) for c in cands]
    return {"candidates": cands, "payload_text": json.dumps(cands, ensure_ascii=False), "error": error, "latency_ms": 5}


class Counter:
    def __init__(self, value):
        self.value, self.calls = value, 0

    def __call__(self, _q):
        self.calls += 1
        return copy.deepcopy(self.value)


EQ_MEMORY = {"id": "t-1", "add_sources": ["mem-2"], "reason": "虚构：同义记录", "registered": "2026-01-02"}
EQ_KB = {"id": "t-1", "add_sources": [{"ref": "kbmount:notes/colors.md", "channel": "kb"}],
         "reason": "虚构：答案在知识库", "registered": "2026-01-02"}


def _write(path: Path, rows):
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return path


def _stable(result):
    """去掉时间与耗时，比较两次评测结果。"""
    out = copy.deepcopy(result)
    out.pop("at", None)
    out.pop("file", None)
    out["meta"].pop("seconds", None)
    return json.dumps(out, ensure_ascii=False, sort_keys=True)


# ---------------------------------------------------------------- 旁挂文件缺失或关闭时结果不变

def test_without_sidecar_result_is_unchanged_and_off_matches(tmp_path):
    qs = [q(id="a1"), q(id="d1", group="dev")]
    readers = {"user_recall": Counter(read({"id": "mem-2", "text": "橙色"}))}
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    bank = _write(plain_dir / "golden.jsonl", qs)
    before = me.evaluate(qs, readers, bank_path=bank, results_dir=tmp_path / "r1", write=False, use_previous=False)
    assert "points" not in before["summary"] and "equivalents" not in before["meta"]
    assert all("outcome_strict" not in r and "point_recall" not in r for r in before["questions"])
    assert all("outcome_strict" not in run for r in before["questions"] for run in r["runs"])
    assert before["summary"]["anchors_failed"] == ["a1"]
    # 同一题库旁边放了旁挂文件，但显式关掉：与没有文件逐字一致
    with_dir = tmp_path / "with"
    with_dir.mkdir()
    bank2 = _write(with_dir / "golden.jsonl", qs)
    _write(with_dir / me.EQUIVALENTS_FILE, [{**EQ_MEMORY, "id": "a1"}])
    off = me.evaluate(qs, readers, bank_path=bank2, results_dir=tmp_path / "r2", write=False, use_previous=False,
                      equivalents="off")
    assert _stable(off) == _stable(before)
    env_off = me.resolve_equivalents(None, bank2, env={me.EQUIVALENTS_ENV: "off"})
    assert env_off is None and me.resolve_equivalents(None, bank, env={}) is None
    with pytest.raises(FileNotFoundError):
        me.resolve_equivalents(str(tmp_path / "missing.jsonl"), bank)


def test_judge_path_is_untouched_for_questions_without_pool():
    question = q()
    rows = me.run_questions([question], {"user_recall": Counter(read({"id": "x", "text": "无关"}))}, repeats=1)
    assert set(rows[0]) == {"id", "group", "kind", "tool", "check", "as_of", "has_sources", "has_must_not", "runs",
                            "outcome", "outcome_v2", "stability", "repeated", "repeat_trigger", "previous", "flip", "baseline"}


# ---------------------------------------------------------------- 等价出处生效

def test_memory_channel_equivalent_passes_and_is_audited(tmp_path):
    bank = _write(tmp_path / "golden.jsonl", [q()])
    _write(tmp_path / me.EQUIVALENTS_FILE, [EQ_MEMORY])
    reader = Counter(read({"id": "other", "text": "无关"}, {"id": "mem-2", "text": "橙色"}))
    res = me.evaluate([q()], {"user_recall": reader}, bank_path=bank, results_dir=tmp_path / "r", write=False,
                      use_previous=False)
    row = res["questions"][0]
    assert row["outcome"] is True and row["outcome_strict"] is False and row["via_equivalent"] is True
    run = row["runs"][0]
    assert run["reason"] == "hit_via_equivalent" and run["equivalent_hit"] == {"pool_index": 0, "tool": "user_recall", "rank": 2}
    assert res["summary"]["anchors_failed"] == [] and res["summary"]["conclusion"] == "ok"
    pts = res["summary"]["points"]
    assert pts["via_equivalent"] == ["t-1"] and pts["overall"]["binary_pass"] == 1 and pts["overall"]["binary_pass_strict"] == 0
    meta = res["meta"]["equivalents"]
    assert meta["applied"] == ["t-1"] and meta["file"] == me.EQUIVALENTS_FILE and meta["problems"] == 0
    assert res["meta"]["config"]["equivalents_sha256"] == meta["sha256"]


def test_original_source_still_counts_and_is_not_marked_equivalent(tmp_path):
    question = {**q(), "_equivalents": [{"ref": "mem-2", "channel": "memory"}]}
    rows = me.run_questions([question], {"user_recall": Counter(read({"id": "mem-1", "text": "橙色"}))}, repeats=1)
    assert rows[0]["outcome"] is True and rows[0]["outcome_strict"] is True and rows[0]["via_equivalent"] is False


def test_kb_channel_equivalent_reads_knowledge_base_once_per_run():
    question = {**q(), "_equivalents": [{"ref": "kbmount:notes/colors.md", "channel": "kb"}]}
    memory = Counter(read({"id": "other", "text": "无关"}))
    kb = Counter(read({"id": "x:y", "text": "无关"}, {"id": "kbmount:notes/colors.md", "text": "橙色"}))
    rows = me.run_questions([question], {"user_recall": memory, "kb_search": kb}, repeats=1)
    run = rows[0]["runs"][0]
    assert rows[0]["outcome"] is True and run["equivalent_hit"] == {"pool_index": 0, "tool": "kb_search", "rank": 2}
    assert memory.calls == 1 and kb.calls == 1
    # 知识库读取出错：不算命中，记下出错通道
    broken = me.run_questions([question], {"user_recall": memory}, repeats=1)
    assert broken[0]["outcome"] is False and broken[0]["runs"][0]["equivalent_read_errors"] == ["kb_search"]


def test_pool_does_not_rescue_superseded_or_other_failures():
    pool = [{"ref": "mem-2", "channel": "memory"}]
    superseded = {**q(expected={"must_not_include": ["旧颜色蓝"]}), "_equivalents": pool}
    rows = me.run_questions([superseded], {"user_recall": Counter(read({"id": "mem-2", "text": "旧颜色蓝"}))}, repeats=1)
    assert rows[0]["outcome"] is False and rows[0]["runs"][0]["reason"] == "superseded_value_returned"
    contains = {**q(check="contains", expected={"must_include": ["橙色"]}), "_equivalents": pool}
    rows = me.run_questions([contains], {"user_recall": Counter(read({"id": "mem-2", "text": "无关"}))}, repeats=1)
    assert rows[0]["outcome"] is False and rows[0]["runs"][0]["equivalent_hit"]["rank"] == 1
    errored = {**q(), "_equivalents": pool}
    rows = me.run_questions([errored], {"user_recall": Counter(read({"id": "mem-2"}, error="down"))}, repeats=1)
    assert rows[0]["outcome"] is False


def test_trap_and_out_of_bank_are_not_applicable_and_unknown_ids_are_listed():
    qs = [q(id="t1", group="trap", check="abstain", expected={"source_ids": []}), q(id="a1")]
    out, info = me.apply_equivalents(qs, {"t1": {"add_sources": [{"ref": "m", "channel": "memory"}]},
                                          "zz": {"add_sources": []}})
    assert info == {"applied": [], "not_applicable": ["t1"], "not_in_selection": ["zz"]}
    assert out[0] is qs[0] and out[1] is qs[1]


def test_sidecar_validation(tmp_path):
    rows = [EQ_MEMORY,
            {"id": "b", "add_sources": ["m"], "reason": "", "registered": "2026-01-02"},
            {"id": "c", "add_sources": [{"ref": "m", "channel": "web"}], "reason": "r", "registered": "2026-01-02"},
            {"id": "d", "reason": "r", "registered": "昨天"},
            {"id": "e", "points": [{"any": ["一"]}], "reason": "r", "registered": "2026-01-02"},
            {**EQ_MEMORY}]
    path = _write(tmp_path / "eq.jsonl", rows)
    path.write_text(path.read_text(encoding="utf-8") + "{坏行\n", encoding="utf-8")
    entries, problems = me.load_equivalents(path)
    assert list(entries) == ["t-1"] and entries["t-1"]["add_sources"] == [{"ref": "mem-2", "channel": "memory"}]
    errs = {p["id"]: p["errors"] for p in problems if p["id"]}
    assert errs["b"] == ["reason_missing"]
    assert errs["c"] == ["add_sources_bad_item"]
    assert "registered_must_be_YYYY-MM-DD" in errs["d"] and "needs_add_sources_or_points" in errs["d"]
    assert errs["e"] == ["points.count_must_be_2_to_6"]
    assert any(p["id"] == "t-1" and p["errors"] == ["duplicate_id"] for p in problems)
    assert any(p["id"] is None and p["errors"][0].startswith("bad_json") for p in problems)


# ---------------------------------------------------------------- 要点召回

POINTS = [{"sources": ["mem-1"]}, {"any": ["橙色", "橘色"]}, {"any": ["周三"]}]


def test_point_recall_is_continuous_and_summary_reports_both_scores():
    with_points = q(id="p1", group="dev", points=POINTS)
    assert me.validate_question(with_points) == []
    binary = {**q(id="b1", group="dev"), "_equivalents": [{"ref": "mem-9", "channel": "memory"}]}
    readers = {"user_recall": lambda question: read({"id": "mem-1", "text": "她喜欢橘色"})}
    rows = me.run_questions([with_points, binary], readers, repeats=1)
    p1 = rows[0]
    assert p1["point_recall"] == pytest.approx(0.6667) and p1["points_total"] == 3 and p1["runs"][0]["points"]["hit"] == [0, 1]
    assert "point_recall" not in rows[1]  # 没给要点的题按二值
    block = me.summarize(rows)["points"]
    assert block["overall"]["binary_pass"] == 2 and block["overall"]["binary_pass_strict"] == 2
    assert block["overall"]["mean_point_recall"] == pytest.approx((0.6667 + 1.0) / 2, abs=1e-4)
    assert block["questions_with_points"] == 1 and block["questions_with_equivalents"] == 1
    # 要点结果只记编号，不落字面值
    assert "橘色" not in json.dumps(p1["runs"][0]["points"], ensure_ascii=False)


def test_points_in_sidecar_override_and_point_validation():
    bad = q(points=[{"any": ["一"]}, {"sources": [], "any": []}, {"oops": 1}])
    errors = me.validate_question(bad)
    assert "points.item1_empty" in errors and "points.item2_bad_shape" in errors
    assert me.validate_question(q(points="x")) == ["points.not_list"]
    question, _ = me.apply_equivalents([q()], {"t-1": {"add_sources": [], "points": POINTS[:2]}})
    rows = me.run_questions(question, {"user_recall": lambda _q: read({"id": "mem-1", "text": "无关"})}, repeats=1)
    assert rows[0]["point_recall"] == 0.5 and rows[0]["outcome"] is True


# ---------------------------------------------------------------- 统计

def test_exact_mcnemar_known_numbers():
    six = s.mcnemar_exact(6, 0)
    assert six["p_two_sided"] == pytest.approx(0.03125) and six["p_two_sided"] <= 0.05
    ten = s.mcnemar_exact(10, 3)
    assert ten["p_two_sided"] == pytest.approx(0.09229, abs=1e-4) and ten["p_two_sided"] > 0.05
    a = {f"q{i}": False for i in range(6)} | {f"k{i}": True for i in range(10)}
    b = {f"q{i}": True for i in range(6)} | {f"k{i}": True for i in range(10)}
    report = s.paired_binary_report(a, b)
    assert report["fixed"] == 6 and report["broken"] == 0 and report["significant_two_sided"] is True
    assert report["a"]["ci95"] == s.wilson(10, 16) and report["a"]["deff"] == 1.0


def _clustered(n_clusters=10, size=8):
    """每个会话 size 道题，同一会话内结果完全相同（强相关）。"""
    values, clusters = {}, {}
    for c in range(n_clusters):
        for j in range(size):
            qid = f"c{c}-{j}"
            values[qid] = 1.0 if c % 2 == 0 else 0.0
            clusters[qid] = f"s{c}"
    return values, clusters


def test_cluster_bootstrap_widens_when_questions_share_sessions():
    values, clusters = _clustered()
    iid = s.cluster_bootstrap_ci(values, None, n_boot=1500)
    by_session = s.cluster_bootstrap_ci(values, clusters, n_boot=1500)
    width = lambda r: r["interval"][1] - r["interval"][0]  # noqa: E731
    assert iid["clusters"] == 80 and by_session["clusters"] == 10
    assert width(by_session) > 2 * width(iid)
    assert iid["estimate"] == by_session["estimate"] == 0.5
    w_iid = s.wilson_clustered({k: bool(v) for k, v in values.items()}, None)
    w_cl = s.wilson_clustered({k: bool(v) for k, v in values.items()}, clusters)
    assert w_cl["deff"] > 5 and (w_cl["ci95"][1] - w_cl["ci95"][0]) > 2 * (w_iid["ci95"][1] - w_iid["ci95"][0])


def test_all_questions_from_one_session_give_no_false_precision():
    values = {f"q{i}": 1.0 if i % 3 else 0.0 for i in range(30)}
    one = {k: "same-session" for k in values}
    boot = s.cluster_bootstrap_ci(values, one)
    assert boot["interval"] is None and boot["reason"] == "single_cluster" and boot["clusters"] == 1
    w = s.wilson_clustered({k: bool(v) for k, v in values.items()}, one)
    assert w["n_eff"] == 1.0 and w["ci95"][1] - w["ci95"][0] > 0.7
    assert w["ci95_iid"][1] - w["ci95_iid"][0] < 0.4


def test_paired_difference_interval_for_continuous_scores():
    a = {f"q{i}": 0.5 for i in range(40)}
    b = {f"q{i}": 0.75 for i in range(40)}
    out = s.paired_difference_ci(a, b, n_boot=500)
    assert out["estimate"] == 0.25 and out["interval"] == [0.25, 0.25] and out["excludes_zero"]
    noisy_b = {f"q{i}": 0.5 + (0.25 if i % 2 else -0.25) for i in range(40)}
    out = s.paired_difference_ci(a, noisy_b, n_boot=500)
    assert out["estimate"] == 0.0 and not out["excludes_zero"] and out["mean_a"] == 0.5


def test_cluster_keys_concentration_and_paired_stats():
    qs = [q(id="a", origin={"type": "history", "ref": "doc-1"}), q(id="b", origin={"type": "history", "ref": "doc-1"}),
          q(id="c", origin={"type": "history", "ref": "doc-2"}, session_id="s9"), q(id="d")]
    assert me.cluster_keys(qs, "session") == {"c": "s9"}
    assert me.cluster_keys(qs, "origin_ref") == {"a": "doc-1", "b": "doc-1", "c": "doc-2", "d": "fx"}
    assert me.cluster_keys(qs, "none") == {}
    conc = me.cluster_concentration(qs, "origin_ref")
    assert conc == {"by": "origin_ref", "questions": 4, "clusters": 3, "with_key": 4, "largest_share": 0.5,
                    "top5_share": 1.0, "in_multi_question_clusters_share": 0.5, "effective_clusters": 2.67}
    ra = {"questions": [{"id": "a", "outcome": False}, {"id": "b", "outcome": True, "point_recall": 0.5}]}
    rb = {"questions": [{"id": "a", "outcome": True}, {"id": "b", "outcome": True, "point_recall": 1.0}]}
    out = me.paired_stats(ra, rb, me.cluster_keys(qs, "origin_ref"), n_boot=200)
    assert out["fixed"] == 1 and out["point_score"]["estimate"] == 0.75 and out["point_score"]["interval"] is None


# ---------------------------------------------------------------- 命令行与门禁

def _cli():
    spec = importlib.util.spec_from_file_location("memory_eval_cli", HERE / "memory-eval.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_cli_validate_dry_run_stats_and_clusters(tmp_path, capsys):
    cli = _cli()
    bank = _write(tmp_path / "golden.jsonl", [q(), q(id="t-2", group="holdout", origin={"type": "history", "ref": "doc-1"})])
    assert cli.main(["validate", "--bank", str(bank)]) == 0
    assert "等价出处" not in capsys.readouterr().out
    _write(tmp_path / me.EQUIVALENTS_FILE, [EQ_MEMORY])
    assert cli.main(["validate", "--bank", str(bank)]) == 0
    assert "生效 1 题" in capsys.readouterr().out
    assert cli.main(["run", "--bank", str(bank), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "t-1 [anchor/preference]" in out and "[等价出处]" in out
    assert cli.main(["run", "--bank", str(bank), "--dry-run", "--equivalents", "off"]) == 0
    assert "[等价出处]" not in capsys.readouterr().out
    _write(tmp_path / me.EQUIVALENTS_FILE, [{"id": "t-1"}])
    assert cli.main(["validate", "--bank", str(bank)]) == 1
    capsys.readouterr()
    assert cli.main(["clusters", "--bank", str(bank), "--group", "holdout", "--cluster-by", "origin_ref"]) == 0
    assert json.loads(capsys.readouterr().out)["questions"] == 1
    rdir = tmp_path / "r"
    rdir.mkdir()
    (rdir / "a.json").write_text(json.dumps({"questions": [{"id": "t-1", "outcome": False}]}), encoding="utf-8")
    (rdir / "b.json").write_text(json.dumps({"questions": [{"id": "t-1", "outcome": True}]}), encoding="utf-8")
    assert cli.main(["stats", "a", "b", "--bank", str(bank), "--results-dir", str(rdir)]) == 0
    assert json.loads(capsys.readouterr().out)["mcnemar"]["b"] == 1


def _gate():
    spec = importlib.util.spec_from_file_location("eval_gate", HERE.parent / "scripts" / "eval-gate.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_gate_checks_sidecar_and_warns_on_anchor_passing_via_equivalent(tmp_path):
    gate = _gate()
    bank = _write(tmp_path / "golden.jsonl", [q()])
    assert gate.equivalents_check(me, bank) == []
    _write(tmp_path / me.EQUIVALENTS_FILE, [EQ_MEMORY])
    assert gate.equivalents_check(me, bank)[0]["status"] == "pass"
    _write(tmp_path / me.EQUIVALENTS_FILE, [{"id": "t-1"}])
    assert gate.equivalents_check(me, bank)[0]["status"] == "fail"
    after = {"questions": [{"id": "t-1", "group": "anchor", "outcome": True, "runs": [{"outcome": True}]}],
             "summary": {"anchors_failed": [], "anchors_unverified": [], "trap_alarms": [], "matrix": {"errors": 0},
                         "points": {"via_equivalent": ["t-1"]}}}
    verdict = gate.decide(None, after, config=gate.load_config(None))
    assert any("靠等价出处判对" in w for w in verdict["warnings"])
    plain = copy.deepcopy(after)
    del plain["summary"]["points"]
    assert not any("等价出处" in w for w in gate.decide(None, plain, config=gate.load_config(None))["warnings"])


# ---------------------------------------------------------------- 盲答筛选（假模型）

def test_blind_judging_rules():
    with_needle = q(expected={"must_include": [{"any": ["橙色", "橘色"]}]})
    assert bs.judge_reply(with_needle, "我猜是橘色") == {"correct": True, "method": "must_include"}
    assert bs.judge_reply(with_needle, "蓝色")["correct"] is False
    assert bs.judge_reply(with_needle, "无法知道，也许橙色")["method"] == "refusal_or_empty"
    no_needle = q()
    assert bs.judge_reply(no_needle, "橙色")["correct"] is None
    assert bs.judge_reply(no_needle, "橙色", judge=lambda p: "是")["correct"] is True
    assert bs.judge_reply(no_needle, "橙色", judge=lambda p: "嗯")["method"] == "judge_unreadable"
    prompt = bs.blind_prompt(no_needle)
    assert no_needle["question"] in prompt and "橙色" not in prompt  # 只给题面，不给答案


def test_blind_screen_flags_and_keeps_no_text():
    qs = [q(id=name, question=f"虚构：{name} 号猫喜欢什么颜色？", expected={"must_include": ["橙色"]})
          for name in ("easy", "hard", "flaky")]
    answers = {"easy": ["橙色", "橙色"], "hard": ["无法知道", "蓝色"], "flaky": ["橙色", "蓝色"]}
    count = {}

    def model(prompt):
        qid = next(name for name in answers if f"{name} 号猫" in prompt)
        n = count.get(qid, 0)
        count[qid] = n + 1
        return answers[qid][n]

    result = bs.screen(qs, {"m1": model}, tries=2)
    summ = result["summary"]
    assert summ["answerable_without_memory"] == ["easy"] and summ["suspect"] == ["easy", "flaky"]
    assert result["done"] == 3 and result["paused"] is None
    assert result["rows"][1]["models"]["m1"]["correct"] == [False, False]
    dumped = json.dumps(result, ensure_ascii=False)
    assert "橙色" not in dumped and "号猫" not in dumped


def test_blind_screen_stops_on_budget_pause():
    from lib.llm_entry import BudgetPaused
    calls = {"n": 0}

    def model(prompt):
        calls["n"] += 1
        if calls["n"] > 2:
            raise BudgetPaused("hard_cap")
        return "蓝色"

    qs = [q(id=f"q{i}", expected={"must_include": ["橙色"]}) for i in range(3)]
    result = bs.screen(qs, {"m": model}, tries=2)
    assert result["done"] == 1 and result["paused"] and result["planned"] == 3


def _blind_cli():
    spec = importlib.util.spec_from_file_location("blind_cli", HERE / "eval-blind-screen.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_blind_cli_dry_run_calls_no_model_and_apply_uses_injected_models(tmp_path, capsys):
    cli = _blind_cli()
    bank = _write(tmp_path / "golden.jsonl", [q(expected={"must_include": ["橙色"]}),
                                              q(id="t-2", group="trap", check="abstain", expected={"source_ids": []})])

    def never(prefix):
        raise AssertionError("dry-run 不应建模型")
    assert cli.main(["--bank", str(bank)], build_model=never) == 0
    out = capsys.readouterr().out
    assert "1 题" in out and "最多约 2 次" in out and "未调用任何模型" in out
    target = tmp_path / "out.json"
    made = []

    def fake(prefix):
        made.append(prefix)
        return lambda prompt: "橙色"
    assert cli.main(["--bank", str(bank), "--apply", "--models", "A,B", "--out", str(target), "--quiet"], build_model=fake) == 0
    data = json.loads(target.read_text(encoding="utf-8"))
    assert made == ["A", "B"] and data["summary"]["answerable_without_memory"] == ["t-1"] and data["bank_sha256"]


def test_build_model_goes_through_the_unified_entry(monkeypatch):
    seen = {}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def opener(request, timeout=None):
        seen["url"] = request.full_url
        seen["body"] = json.loads(request.data)
        return Resp(json.dumps({"choices": [{"message": {"content": "橙色"}}], "usage": {"total_tokens": 3}}).encode())

    for key, value in {"BS_T_BASE_URL": "http://example.invalid/v1", "BS_T_API_KEY": "KEY", "BS_T_MODEL": "m"}.items():
        monkeypatch.setenv(key, value)
    import lib.utility_model as um
    entered = {}
    real = um.call_model

    def spy(request, timeout=None, **kw):
        entered.update(kw)
        return real(request, timeout, **kw)
    monkeypatch.setattr(um, "call_model", spy)
    ask = bs.build_model("BS_T", opener=opener)
    assert ask("问") == "橙色" and seen["body"]["max_tokens"] == 300
    assert entered["caller"] == bs.CALLER and entered["priority"] == um.BACKGROUND
