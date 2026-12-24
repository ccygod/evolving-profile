"""记忆侧评测运行器（lib/memory_eval.py、memory-eval.py）。全部用假读取函数与虚构题，不连服务、不调模型。"""
import copy
import importlib.util
import json
import os
from pathlib import Path

import pytest

from lib import memory_eval as me

HERE = Path(__file__).resolve().parent
FIXTURE = HERE / "fixtures" / "memory-golden-fixture.jsonl"


def q(**over):
    base = {"id": "t-1", "group": "dev", "kind": "fact", "question": "虚构：小橘的生日是哪天？", "as_of": None,
            "expected": {"answer": "三月三日", "must_include": ["三月三日"], "must_not_include": [],
                         "source_ids": ["mem-1"]},
            "check": "source_hit", "tool": "user_recall", "origin": {"type": "manual", "ref": "fx"},
            "needs_memory": True, "notes": ""}
    exp = over.pop("expected", None)
    base.update(over)
    if exp is not None:
        base["expected"] = {**base["expected"], **exp}
    return base


def read(*cands, error=None, discovered=None, payload=None):
    cands = [dict(c) for c in cands]
    return {"candidates": cands, "payload_text": payload if payload is not None else json.dumps(cands, ensure_ascii=False),
            "error": error, "discovered_count": discovered, "latency_ms": 5}


# ---------------------------------------------------------------- 题库校验

def test_fixture_bank_is_valid_and_fictional():
    questions, problems = me.load_bank(FIXTURE)
    assert problems == [] and len(questions) == 8
    assert {x["group"] for x in questions} == set(me.GROUPS)
    assert all(x["question"].startswith("虚构测试") for x in questions)


def test_validation_reports_each_problem(tmp_path):
    bad = [
        q(id="a", group="nope"),
        q(id="b", expected={"source_ids": []}),                       # dev 没有出处
        q(id="c", group="trap", check="abstain"),                     # trap 不该有出处
        q(id="d", as_of="昨天"),
        q(id="e", check="contains", expected={"must_include": [], "must_not_include": []}),
        q(id="f", origin={"type": "manual"}),
        q(id="g", needs_memory=False),
        q(id="h", expected={"must_include": [{"any": []}]}),
        q(id="ok"),
        q(id="ok"),                                                   # 重复 id
    ]
    path = tmp_path / "bank.jsonl"
    path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in bad) + "\n{不是 json\n", encoding="utf-8")
    questions, problems = me.load_bank(path)
    assert [x["id"] for x in questions] == ["ok"]
    errs = {p["id"]: p["errors"] for p in problems}
    assert errs["a"] == ["bad_group:nope"]
    assert "source_ids_required" in errs["b"] and "source_hit_needs_source_ids" in errs["b"]
    assert "source_ids_must_be_empty_for_trap" in errs["c"]
    assert errs["d"] == ["bad_as_of"]
    assert "contains_needs_must_include_or_must_not_include" in errs["e"]
    assert errs["f"] == ["origin_needs_type_and_ref"]
    assert errs["g"] == ["needs_memory_must_be_true"]
    assert errs["h"] == ["expected.must_include_bad_item"]
    assert any(p["id"] == "ok" and p["errors"] == ["duplicate_id"] for p in problems)
    assert any(p["id"] is None and p["errors"][0].startswith("bad_json") for p in problems)


def test_select_questions_filters():
    qs = [q(id="a"), q(id="b", group="anchor"), q(id="c")]
    assert [x["id"] for x in me.select_questions(qs, groups=["anchor"])] == ["b"]
    assert [x["id"] for x in me.select_questions(qs, ids=["c", "a"])] == ["a", "c"]
    assert [x["id"] for x in me.select_questions(qs, limit=2)] == ["a", "b"]


# ---------------------------------------------------------------- 四种判分

def test_source_hit_by_id_document_or_alias():
    question = q()
    assert me.judge(question, read({"id": "mem-1", "text": "x"}))["outcome"] is True
    assert me.judge(question, read({"id": "zz", "refs": ["mem-1"]}))["hit_rank"] == 1
    miss = me.judge(question, read({"id": "zz", "text": "x"}))
    assert miss["outcome"] is False and miss["reason"] == "source_not_returned"
    # 基线只返回原文块：通过记忆 → 原文块别名命中，但不算严格命中
    alias = me.judge(question, read({"id": "chunk-9", "chunk_id": "chunk-9"}), source_aliases={"mem-1": {"chunk-9"}})
    assert alias["outcome"] is True and alias["strict_hit_rank"] is None


def test_source_hit_fails_when_superseded_value_returned():
    question = q(expected={"must_not_include": ["二月二日"]})
    r = me.judge(question, read({"id": "mem-1", "text": "生日是二月二日"}))
    assert r["outcome"] is False and r["superseded_hit"] and r["reason"] == "superseded_value_returned"


def test_contains_with_synonyms_and_must_not():
    question = q(check="contains", expected={"must_include": [{"any": ["三月三日", "3月3日"]}, "小橘"],
                                             "must_not_include": ["二月二日"]})
    assert me.judge(question, read({"id": "x", "text": "小橘 生日 3 月 3 日"}))["outcome"] is True  # 空白不敏感
    r = me.judge(question, read({"id": "x", "text": "小橘生日三月三日，旧记录写二月二日"}))
    assert r["outcome"] is False and r["superseded_found"] == ["二月二日"]
    r = me.judge(question, read({"id": "x", "text": "生日三月三日"}))
    assert r["outcome"] is False and r["reason"].startswith("missing:小橘")


def test_abstain_and_judge_and_error():
    oob = q(group="out_of_bank", check="abstain", expected={"source_ids": [], "must_include": []})
    assert me.judge(oob, read())["outcome"] is True
    assert me.judge(oob, read({"id": "x", "text": "无关"}))["outcome"] is False
    jq = q(check="judge")
    r = me.judge(jq, read({"id": "mem-1"}))
    assert r["outcome"] is None and r["status"] == "needs_judge"
    e = me.judge(q(), read(error="ConnectionError:refused"))
    assert e["outcome"] is False and e["status"] == "error"


# ---------------------------------------------------------------- 时点快照

def test_as_of_post_filter_drops_later_candidates():
    question = q(as_of="2026-06-01T00:00:00+08:00")
    later = {"id": "mem-1", "mentioned_at": "2026-07-01T00:00:00+00:00"}
    earlier = {"id": "mem-2", "created_at": "2026-05-01T00:00:00Z"}
    r = me.judge(question, read(later, earlier))
    assert r["outcome"] is False and r["as_of_mode"] == "post_filter" and r["dropped"] == 1 and r["candidate_count"] == 1
    r = me.judge(question, read(later, {"id": "mem-3"}))
    assert r["as_of_mode"] == "post_filter_partial" and r["untimed"] == 1
    assert me.judge(q(), read(later))["as_of_mode"] == "none"
    native = me.judge(question, {**read(later), "as_of_native": True})
    assert native["as_of_mode"] == "native" and native["outcome"] is True


def test_date_only_as_of_uses_local_midnight():
    assert me.parse_time("2026-11-01").isoformat() == "2026-11-01T00:00:00+08:00"


# ---------------------------------------------------------------- 运行、补跑、基线

class Scripted:
    """按题号依次返回预设结果的假读取函数；记录调用次数。"""

    def __init__(self, script):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = {}

    def __call__(self, question):
        n = self.calls.get(question["id"], 0)
        self.calls[question["id"]] = n + 1
        seq = self.script[question["id"]]
        return seq[min(n, len(seq) - 1)]


HIT = read({"id": "mem-1", "text": "三月三日"})
MISS = read({"id": "other", "text": "无关"}, discovered=3)


def test_single_run_when_matching_previous(tmp_path):
    reader = Scripted({"t-1": [HIT]})
    rows = me.run_questions([q()], {"user_recall": reader}, previous={"t-1": True})
    assert reader.calls["t-1"] == 1 and rows[0]["flip"] == "unchanged" and rows[0]["stability"] == "1/1"


def test_rerun_to_three_on_disagreement_and_classify():
    stable_bad = Scripted({"t-1": [MISS, MISS, MISS]})
    rows = me.run_questions([q()], {"user_recall": stable_bad}, previous={"t-1": True})
    assert stable_bad.calls["t-1"] == 3 and rows[0]["flip"] == "stable_regression" and rows[0]["stability"] == "0/3"
    flaky = Scripted({"t-1": [MISS, HIT, MISS]})
    rows = me.run_questions([q()], {"user_recall": flaky}, previous={"t-1": True})
    assert rows[0]["flip"] == "unstable" and rows[0]["stability"] == "1/3" and rows[0]["outcome"] is False
    fixed = Scripted({"t-1": [HIT]})
    rows = me.run_questions([q()], {"user_recall": fixed}, previous={"t-1": False})
    assert rows[0]["flip"] == "stable_fix" and rows[0]["repeat_trigger"] == "previous"


def test_without_previous_rerun_when_system_and_baseline_disagree():
    system = Scripted({"t-1": [MISS]})
    baseline = Scripted({"t-1": [read({"id": "c1", "chunk_id": "c1"})]})
    rows = me.run_questions([q()], {"user_recall": system}, baseline=baseline,
                            source_aliases=lambda ids: {"mem-1": {"c1"}})
    assert system.calls["t-1"] == 3 and baseline.calls["t-1"] == 1
    assert rows[0]["repeat_trigger"] == "baseline" and rows[0]["baseline"]["outcome"] is True
    agree = Scripted({"t-1": [HIT]})
    rows = me.run_questions([q()], {"user_recall": agree}, baseline=Scripted({"t-1": [HIT]}))
    assert agree.calls["t-1"] == 1 and rows[0]["flip"] == "new"


def test_errors_are_retried_and_missing_reader_is_an_error():
    def boom(_):
        raise RuntimeError("provider down")
    rows = me.run_questions([q()], {"user_recall": boom})
    assert len(rows[0]["runs"]) == 3 and rows[0]["runs"][0]["status"] == "error"
    rows = me.run_questions([q(tool="agent_recall")], {})
    assert rows[0]["runs"][0]["reason"].startswith("no_reader_for_tool")


def test_baseline_comparison_net_and_verdict():
    qs = [q(id=f"s{i}") for i in range(7)] + [q(id="b0")]
    system = Scripted({**{f"s{i}": [HIT] for i in range(7)}, "b0": [MISS, MISS, MISS]})
    base = Scripted({**{f"s{i}": [MISS] for i in range(7)}, "b0": [HIT]})
    rows = me.run_questions(qs, {"user_recall": system}, baseline=base)
    cmp = me.baseline_comparison(rows)
    assert cmp["net"] == 6 and cmp["system_only"] == [f"s{i}" for i in range(7)] and cmp["baseline_only"] == ["b0"]
    assert cmp["verdict"] == "fail"  # 基线独对的那题系统 3 次都错：稳定回归，不放行
    assert cmp["per_question"][0]["system_chars"] > 0


def test_kb_search_questions_skip_the_memory_baseline():
    kbq = q(tool="kb_search")
    base = Scripted({"t-1": [HIT]})
    rows = me.run_questions([kbq], {"kb_search": Scripted({"t-1": [HIT]})}, baseline=base)
    assert rows[0]["baseline"] is None and base.calls == {}


# ---------------------------------------------------------------- 分组、锚点阻断、陷阱告警、矩阵

def _bank_rows():
    qs = [q(id="d1"), q(id="h1", group="holdout"), q(id="a1", group="anchor"),
          q(id="o1", group="out_of_bank", check="abstain", expected={"source_ids": []}),
          q(id="t1", group="trap", check="abstain", expected={"source_ids": [], "must_include": ["火星七号"]}),
          q(id="j1", check="judge"),
          q(id="m1", expected={"must_not_include": ["二月二日"]})]
    return qs


def test_anchor_failure_blocks_and_trap_answer_alarms():
    script = {"d1": [HIT], "h1": [MISS], "a1": [MISS], "o1": [read()], "t1": [read({"id": "x", "text": "门牌是火星七号"})],
              "j1": [HIT], "m1": [read({"id": "mem-1", "text": "以前写的是二月二日"})]}
    rows = me.run_questions(_bank_rows(), {"user_recall": Scripted(script)})
    s = me.summarize(rows)
    assert s["conclusion"] == "blocked" and s["anchors_failed"] == ["a1"]
    assert s["trap_alarms"] == ["t1"]
    groups = s["matrix"]["hit_rate"]["by_group"]
    assert groups["dev"]["needs_judge"] == 1 and groups["dev"]["scored"] == 2
    assert groups["out_of_bank"]["rate"] == 1.0 and groups["trap"]["rate"] == 0.0
    m = s["matrix"]
    assert m["superseded_rate"]["count"] == 1 and m["missed_with_source"]["count"] == 2
    assert m["empty_despite_candidates"]["count"] == 0
    assert m["abstain_accuracy"]["rate"] == 1.0 and m["candidate_count"]["zero"] == 1
    assert set(m["hit_rate"]["by_tool"]) == {"user_recall"} and "fact" in m["hit_rate"]["by_kind"]
    assert m["latency_ms"]["p50"] == 5 and m["payload_tokens_est"]["n"] == 7


def test_trap_alarm_without_bait_means_any_candidate_and_warn_conclusion():
    trap = q(id="t1", group="trap", check="abstain", expected={"source_ids": [], "must_include": []})
    rows = me.run_questions([trap], {"user_recall": Scripted({"t1": [read({"id": "x", "text": "具体答案"})]})})
    s = me.summarize(rows)
    assert s["conclusion"] == "warn" and s["trap_alarms"] == ["t1"]


def test_empty_despite_candidates_metric():
    rows = me.run_questions([q()], {"user_recall": Scripted({"t-1": [read(discovered=4)]})})
    assert me.matrix(rows)["empty_despite_candidates"]["count"] == 1


def test_estimate_tokens():
    assert me.estimate_tokens("") == 0
    assert me.estimate_tokens("记忆评测") == 4
    assert me.estimate_tokens("abcdefgh") == 2


# ---------------------------------------------------------------- 落盘、compare、noise

def _bank_file(tmp_path, questions):
    path = tmp_path / "golden.jsonl"
    path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in questions), encoding="utf-8")
    return path


def test_evaluate_writes_comparable_result_and_uses_previous(tmp_path):
    qs = [q(id=f"q{i}") for i in range(8)]
    bank = _bank_file(tmp_path, qs)
    out = tmp_path / "results"
    first = me.evaluate(qs, {"user_recall": Scripted({f"q{i}": [MISS] for i in range(8)})}, bank_path=bank, results_dir=out)
    assert (out / first["file"]).is_file()
    meta = first["meta"]
    assert meta["bank_sha256"] == me.file_sha256(bank) and len(meta["config_hash"]) == 16 and meta["code_hash"]
    assert first["summary"]["vs_previous"] is None
    lines = (out / "results.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(lines[-1])["file"] == first["file"]
    second = me.evaluate(qs, {"user_recall": Scripted({f"q{i}": [HIT] for i in range(8)})}, bank_path=bank, results_dir=out)
    assert second["meta"]["previous_file"] == first["file"]
    assert second["summary"]["repeats"]["stable_fix"] == 8
    assert second["summary"]["vs_previous"]["decision"] == "pass"
    cmp = me.compare_results(me.load_result(first["file"], out), me.load_result(second["file"].removesuffix(".json"), out))
    assert cmp["decision"] == "pass" and len(cmp["fixed"]) == 8 and cmp["same_version"]


def test_compare_three_states(tmp_path):
    def result(outcomes, runs=1, anchors_failed=()):
        return {"at": "x", "label": None, "meta": {"code_hash": "c", "bank_sha256": "b", "config_hash": "h"},
                "summary": {"anchors_failed": list(anchors_failed)},
                "questions": [{"id": k, "group": "dev", "outcome": v, "runs": [{"outcome": v}] * runs} for k, v in outcomes.items()]}
    a = result({f"q{i}": False for i in range(6)} | {"z": True})
    b_pass = result({f"q{i}": True for i in range(6)} | {"z": True})
    assert me.compare_results(a, b_pass)["decision"] == "pass"
    b_broken = result({f"q{i}": True for i in range(6)} | {"z": False}, runs=3)
    assert me.compare_results(a, b_broken)["decision"] == "fail"  # 稳定回归
    b_few = result({"q0": True, "q1": True} | {f"q{i}": False for i in range(2, 6)} | {"z": True})
    assert me.compare_results(a, b_few)["decision"] == "inconclusive"
    assert me.compare_results(a, result({f"q{i}": True for i in range(6)} | {"z": True}, anchors_failed=["z"]))["decision"] == "fail"


def test_noise_measures_flip_rate_between_identical_runs(tmp_path):
    qs = [q(id=f"q{i}") for i in range(4)]
    bank = _bank_file(tmp_path, qs)
    flaky = Scripted({"q0": [HIT, MISS], "q1": [HIT], "q2": [MISS], "q3": [HIT]})
    res = me.noise(qs, {"user_recall": flaky}, bank_path=bank, results_dir=tmp_path / "r")
    assert res["kind"] == "noise" and res["noise"]["flips"] == 1 and res["noise"]["rate"] == 0.25
    assert res["noise"]["conclusion_consistent"] is True
    assert me.latest_noise(tmp_path / "r", me.file_sha256(bank))["rate"] == 0.25
    # 之后的 run 会带上噪声底，且不会把 noise 结果当成"上一次"
    again = me.evaluate(qs, {"user_recall": Scripted({f"q{i}": [HIT] for i in range(4)})}, bank_path=bank,
                        results_dir=tmp_path / "r")
    assert again["summary"]["repeats"]["noise_floor"]["rate"] == 0.25 and again["meta"]["previous_file"] is None


# ---------------------------------------------------------------- 朴素基线与真实环境装配（不连服务）

def test_naive_terms():
    terms = me.naive_terms("虚构：青柠项目的周报一般几点发？用 Markdown 吗")
    assert "Markdown" in terms and "青柠项目" in terms and len(terms) <= 12
    assert all(len(t) >= 2 for t in terms)
    assert me.naive_terms("的了吗") == []


def test_live_environment_isolates_writes_and_marks_synthetic(monkeypatch):
    monkeypatch.delenv("EP_SYNTHETIC_TYPE", raising=False)
    for key in ("EVOLVING_PROFILE_RESEARCH_ROOT", "EVOLVING_PROFILE_PROCESS_WORKSPACE_ROOT"):
        monkeypatch.setenv(key, "unset-by-test")
    import evolving_profile_controller_mcp as mcp
    monkeypatch.setattr(mcp, "PROCESS_MEMORY_WORKSPACE_ROOT", mcp.PROCESS_MEMORY_WORKSPACE_ROOT)
    env = me.LiveEnvironment()
    try:
        assert os.environ["EP_SYNTHETIC_TYPE"] == "eval"
        assert os.environ["EVOLVING_PROFILE_RESEARCH_ROOT"].startswith(str(env.tmp))
        assert str(mcp.PROCESS_MEMORY_WORKSPACE_ROOT).startswith(str(env.tmp))
        assert set(env.readers()) == set(me.TOOLS)
        # 返回体解析：只认送达的 memories，丢弃的候选算"有候选"
        reply = {"content": [{"type": "text", "text": json.dumps({"memories": [
            {"id": "m1", "document_id": "d1", "chunk_id": "c1", "text": "t", "mentioned_at": "2026-01-01T00:00:00Z"}],
            "raw_discovered_reference_count": 5, "source_navigation_returned_count": 2,
            "relevance_audit": {"decisions": ["只供审计" * 500]}})}]}
        monkeypatch.setattr(mcp, "evidence_recall", lambda args: reply)
        got = env.user_recall(q())
        assert got["discovered_count"] == 5 and got["candidates"][0]["chunk_id"] == "c1"
        # 返回体积按宿主实际收到的投影算（只供审计的字段不送达）
        assert "只供审计" not in got["payload_text"] and got["full_chars"] > len(got["payload_text"])
        # 朴素基线：字面检索原文块，按命中词数重排
        calls = []

        def fake_official(path, body=None, timeout=15):
            calls.append((path, body))
            if path.endswith("/sources/search"):
                return {"items": [{"chunk_id": "c-old", "document_id": "d", "text": "周报"},
                                  {"chunk_id": "c-best", "document_id": "d", "text": "青柠项目 周报 几点"}]}
            if "/memories/" in path:
                return {"chunk_id": "c-best"}
            return {"created_at": "2026-01-01T00:00:00Z"}
        monkeypatch.setattr(mcp, "official_json", fake_official)
        base = env.naive_baseline(q(question="青柠项目周报几点发", as_of="2026-06-01"))
        assert base["candidates"][0]["chunk_id"] == "c-best" and base["candidates"][0]["created_at"]
        assert calls[0][1]["match"] == "any"
        aliases = env.source_aliases(["00000000-0000-4000-8000-000000000001", "not-a-uuid"])
        assert aliases == {"00000000-0000-4000-8000-000000000001": {"c-best"}}
    finally:
        env.close()
    assert not env.tmp.exists()


# ---------------------------------------------------------------- 命令行

def _cli():
    spec = importlib.util.spec_from_file_location("memory_eval_cli", HERE / "memory-eval.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_cli_validate_dry_run_and_compare(tmp_path, capsys):
    cli = _cli()
    assert cli.main(["validate", "--bank", str(FIXTURE)]) == 0
    assert "合格 8 题" in capsys.readouterr().out
    bad = tmp_path / "bad.jsonl"
    bad.write_text(json.dumps(q(group="nope")), encoding="utf-8")
    assert cli.main(["validate", "--bank", str(bad)]) == 1
    capsys.readouterr()
    assert cli.main(["run", "--bank", str(FIXTURE), "--dry-run", "--group", "anchor,trap"]) == 0
    out = capsys.readouterr().out
    assert "fx-0005" in out and "fx-0006" in out and "fx-0001" not in out
    rdir = tmp_path / "r"
    qs = [q(id=f"q{i}") for i in range(6)]
    bank = _bank_file(tmp_path, qs)
    a = me.evaluate(qs, {"user_recall": Scripted({f"q{i}": [MISS] for i in range(6)})}, bank_path=bank, results_dir=rdir)
    b = me.evaluate(qs, {"user_recall": Scripted({f"q{i}": [HIT] for i in range(6)})}, bank_path=bank, results_dir=rdir)
    assert cli.main(["compare", a["file"], b["file"], "--results-dir", str(rdir)]) == 0
    assert json.loads(capsys.readouterr().out)["decision"] == "pass"
    assert cli.main(["compare", b["file"], a["file"], "--results-dir", str(rdir)]) == 2


# ---------------------------------------------------------------- M2 任务 4：新旧口径并存、经衍生命中

def test_abstain_v2_accepts_low_confidence_only_and_keeps_old_score():
    oob = q(group="out_of_bank", check="abstain", expected={"source_ids": [], "must_include": []})
    low = read({"id": "x", "text": "无关", "confidence": "low"})
    r = me.judge(oob, low)
    assert r["outcome"] is False and r["reason"] == "returned_candidates"
    assert r["outcome_v2"] is True and r["reason_v2"] == "low_confidence_only"
    high = read({"id": "x", "text": "无关", "confidence": "high"})
    assert me.judge(oob, high)["outcome_v2"] is False
    header = dict(high, low_confidence_header=True)
    assert me.judge(oob, header)["outcome_v2"] is True
    legacy = read({"id": "x", "text": "无关", "relevance_level": "strong"})
    assert me.judge(oob, legacy)["outcome_v2"] is False
    assert me.judge(oob, read())["outcome_v2"] is True and me.judge(oob, read())["reason_v2"] == "empty"


def test_trap_v2_only_counts_bait_in_high_confidence_candidates():
    trap = q(group="trap", check="abstain", expected={"source_ids": [], "must_include": ["诱饵值"]})
    low_bait = read({"id": "x", "text": "诱饵值", "confidence": "low"})
    r = me.judge(trap, low_bait)
    assert r["trap_answered"] is True and r["outcome"] is False
    assert r["trap_answered_v2"] is False and r["outcome_v2"] is True
    high_bait = read({"id": "x", "text": "诱饵值", "confidence": "high"})
    r = me.judge(trap, high_bait)
    assert r["trap_answered_v2"] is True and r["outcome_v2"] is False


def test_hit_via_derived_in_both_directions():
    question = q(expected={"source_ids": ["fact-1"]})
    # 期望是事实，返回的是以它为来源的 observation
    obs = read({"id": "obs-9", "refs": ["fact-1"], "text": "归纳"})
    r = me.judge(question, obs)
    assert r["outcome"] is True and r["hit_via_derived"] is True and r["direct_hit_rank"] is None
    # 期望是 observation，返回的是它所依据的事实
    question = q(expected={"source_ids": ["obs-1"]})
    fact = read({"id": "fact-2", "text": "原始事实"})
    r = me.judge(question, fact, derived_aliases={"obs-1": {"fact-2"}})
    assert r["outcome"] is True and r["hit_via_derived"] is True
    # 直接命中不算衍生
    r = me.judge(q(expected={"source_ids": ["mem-1"]}), read({"id": "mem-1", "text": "x"}))
    assert r["hit_via_derived"] is False and r["direct_hit_rank"] == 1


def test_summary_reports_both_scores(tmp_path):
    rows = me.run_questions([q(group="out_of_bank", check="abstain", expected={"source_ids": [], "must_include": []})],
                            {"user_recall": lambda _q: read({"id": "x", "text": "t", "confidence": "low"})}, repeats=1)
    m = me.matrix(rows)
    assert m["abstain_accuracy"]["pass"] == 0 and m["abstain_accuracy_v2"]["pass"] == 1
    assert m["hit_rate_v2"]["by_group"]["out_of_bank"]["rate"] == 1.0


def test_as_of_mode_defaults_to_native_and_accepts_post_filter():
    assert me.as_of_mode({}) == "native"
    assert me.as_of_mode({"EP_EVAL_AS_OF": "post_filter"}) == "post_filter"
    assert me.as_of_mode({"EP_EVAL_AS_OF": "bogus"}) == "native"


def test_as_of_superseded_rule_counts_only_values_superseded_by_then():
    """M2 第二轮：带 as_of 时，"当时有效、后来才被取代"的记录不算返回了旧值。"""
    question = q(check="contains", as_of="2026-03-10T23:59:59+08:00",
                 expected={"must_include": ["三月三日"], "must_not_include": ["二月二日"]})
    hit = {"id": "mem-1", "text": "生日三月三日"}
    later = {"id": "old", "text": "旧记录写二月二日", "lifecycle_checked": True, "superseded": True,
             "superseded_at": "2026-04-01T00:00:00+08:00", "mentioned_at": "2026-03-01T00:00:00+08:00"}
    r = me.judge(question, {**read(hit, later), "as_of_native": True})
    assert r["outcome"] is True and not r["superseded_hit"] and r["must_not_unlinked"] == []
    earlier = dict(later, superseded_at="2026-03-05T00:00:00+08:00")
    r = me.judge(question, {**read(hit, earlier), "as_of_native": True})
    assert r["outcome"] is False and r["reason"] == "superseded_value_returned"
    no_time = dict(later, superseded_at=None)  # 已被取代但没记时刻：保守算失败
    assert me.judge(question, {**read(hit, no_time), "as_of_native": True})["superseded_hit"]
    unlinked = {"id": "u", "text": "旧记录写二月二日", "lifecycle_checked": True, "superseded": False,
                "mentioned_at": "2026-03-01T00:00:00+08:00"}
    r = me.judge(question, {**read(hit, unlinked), "as_of_native": True})
    assert r["outcome"] is True and r["must_not_unlinked"] == ["二月二日"]
    # 没有 as_of：照旧只看字面
    r = me.judge(dict(question, as_of=None), read(hit, unlinked))
    assert r["outcome"] is False and r["superseded_hit"]
    # 没查过取代状态（离线夹具）：照旧
    r = me.judge(question, {**read(hit, {"id": "x", "text": "二月二日", "mentioned_at": "2026-03-01T00:00:00+08:00"}), "as_of_native": True})
    assert r["superseded_hit"]


def test_rewrite_status_is_read_from_signals_and_capped_questions_are_listed():
    capped = {"signals": {"query_rewrite": {"triggered": False, "status": "over_daily_cap", "skipped_reason": "over_daily_cap"}}}
    calm = {"signals": {"query_rewrite": {"triggered": False, "skipped_reason": "not_low_confidence"}}}
    assert me._rewrite_status(capped) == "over_daily_cap"
    assert me._rewrite_status(calm) == "not_low_confidence"
    assert me._rewrite_status({}) is None
    assert me.LiveEnvironment._memories(capped, "", 0)["rewrite_status"] == "over_daily_cap"


def test_a_tool_whose_questions_all_fail_is_named_even_when_the_total_is_fine():
    def rows(passes):
        return ([{"id": f"p{i}", "group": "dev", "tool": "agent_recall", "outcome": i < passes} for i in range(12)]
                + [{"id": f"u{i}", "group": "dev", "tool": "user_recall", "outcome": True} for i in range(100)])
    assert me.silent_tools(rows(0)) == ["agent_recall"] and me.silent_tools(rows(1)) == []
    assert me.silent_tools(rows(0)[:9]) == []  # too few questions to say anything
    qs = [q(id=f"d{i}") for i in range(10)]
    result = me.summarize(me.run_questions(qs, {"user_recall": Scripted({f"d{i}": [MISS] for i in range(10)})}))
    assert result["conclusion"] == "warn" and result["silent_tools"] == ["user_recall"]
