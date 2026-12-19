"""WP-814：封印组评测。全部用虚构题与假读取函数，不连服务、不调模型。

重点：对外输出（终端、结果文件、compare、stats、status）里不得出现任何题号、题面、出处；账本计数；过期提示。"""
import importlib.util
import json
from pathlib import Path

import pytest

from lib import memory_eval as me
from lib import sealed_eval as se

HERE = Path(__file__).resolve().parent
SECRET_TEXT = "虚构题面暗号"
SECRET_SOURCE = "虚构出处暗号"


def sq(i, kind="fact", absent=False, twin=None):
    qid = f"SECRETQID{i:03d}"
    q = {"id": qid, "group": "sealed", "kind": kind, "question": f"{SECRET_TEXT}{i}：小橘第{i}件事是什么？", "as_of": None,
         "expected": {"answer": f"答案{i}", "must_include": [], "must_not_include": [],
                      "source_ids": [] if absent else [f"{SECRET_SOURCE}-{i}", f"{SECRET_SOURCE}-{i}-b"]},
         "check": "abstain" if absent else "source_hit", "tool": "user_recall",
         "origin": {"type": "history", "ref": f"{SECRET_SOURCE}-{i}"}, "needs_memory": True, "notes": ""}
    if twin:
        q["twin"] = twin
    if not absent and i % 2 == 0:
        q["points"] = [{"sources": [f"{SECRET_SOURCE}-{i}"]}, {"any": [f"不会出现的要点{i}"]}]
    return q


def bank_questions():
    qs = [sq(i, "fact") for i in range(12)]
    qs += [sq(100 + i, "preference") for i in range(4)]
    qs += [sq(200 + i, "process") for i in range(3)]
    for j in range(10):  # 10 对孪生题
        qs.append(sq(300 + j, "fact", twin={"pair": f"p{j}", "role": "answerable", "type": "near_miss"}))
        qs.append(sq(400 + j, "fact", absent=True, twin={"pair": f"p{j}", "role": "absent", "type": "false_premise"}))
    return qs


def write_bank(tmp_path, qs):
    path = tmp_path / "sealed-v1.jsonl"
    path.write_text("\n".join(json.dumps(q, ensure_ascii=False) for q in qs) + "\n", encoding="utf-8")
    return path


class Reader:
    """命中率可调的假读取：hit(qid) 为真时返回期望出处，否则返回一条无关记录；库里没有的题什么都不返回。"""

    def __init__(self, hit):
        self.hit = hit

    def __call__(self, question):
        sources = question["expected"]["source_ids"]
        if not sources:
            return {"candidates": [], "payload_text": "", "error": None, "latency_ms": 3}
        cands = [{"id": sources[0], "text": "虚构记录"}] if self.hit(question["id"]) else [{"id": "other", "text": "别的"}]
        return {"candidates": cands, "payload_text": json.dumps(cands, ensure_ascii=False), "error": None, "latency_ms": 3}


def assert_no_leak(text, qs):
    assert SECRET_TEXT not in text and SECRET_SOURCE not in text
    for q in qs:
        assert q["id"] not in text


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.delenv(se.LIMIT_ENV, raising=False)
    (tmp_path / "state" / "eval" / "memory-golden").mkdir(parents=True)
    return tmp_path


def run_once(env, qs, hit, cap=None, notify=None):
    bank = write_bank(env, qs)
    return se.run(qs, {"user_recall": Reader(hit)}, bank=bank, results_base=env / "results",
                  ledger=env / "ledger.jsonl", cap=cap, notify=notify)


# ---------------------------------------------------------------- 校验与选题

def test_sealed_questions_validate_and_are_excluded_by_default():
    qs = bank_questions()
    assert all(me.validate_question(q) == [] for q in qs)
    bad = sq(1, absent=True)
    bad["expected"]["source_ids"] = ["x"]
    assert "source_ids_must_be_empty_for_sealed" in me.validate_question(bad)
    bad_twin = sq(2, twin={"pair": "", "role": "maybe", "type": "nope"})
    errs = me.validate_question(bad_twin)
    assert {"twin.pair_missing", "twin.bad_role:maybe", "twin.bad_type:nope"} <= set(errs)
    normal = {**sq(3), "group": "dev"}
    assert me.select_questions(qs + [normal]) == [normal]  # 不点名就不跑封印题
    assert len(me.select_questions(qs + [normal], groups=["sealed"])) == len(qs)
    assert me.select_questions([normal]) == [normal]  # 没有封印题时选题结果不变


# ---------------------------------------------------------------- 只出聚合

def test_run_outputs_only_aggregates(env):
    qs = bank_questions()
    result = run_once(env, qs, hit=lambda qid: int(qid[-3:]) % 3 != 0)
    text = json.dumps(result, ensure_ascii=False)
    assert_no_leak(text, qs)
    assert_no_leak("\n".join(se.format_summary(result)), qs)
    on_disk = (env / "results" / "sealed" / result["file"]).read_text(encoding="utf-8")
    assert_no_leak(on_disk, qs)
    s = result["summary"]
    assert s["answerable"]["scored"] == 29 and s["answerable"]["ci95"]
    assert all(cell.get("questions", 0) >= se.MIN_CELL or key == "未单列" for key, cell in s["by_kind"].items())
    assert "preference" not in s["by_kind"] and "process" not in s["by_kind"]  # 不足 10 题的格不单列
    assert s["absent"]["strict"]["pass"] == 10 and s["twin_answerable"]["scored"] == 10
    assert s["points"]["questions_with_points"] > 0


def test_rows_file_has_warning_header_and_no_content(env):
    qs = bank_questions()
    result = run_once(env, qs, hit=lambda qid: True)
    raw = (env / "results" / "sealed" / result["rows_file"]).read_text(encoding="utf-8")
    data = json.loads(raw)
    assert list(data)[0] == "_warning" and "不得用于调试" in data["_warning"]
    assert SECRET_TEXT not in raw and SECRET_SOURCE not in raw  # 逐题文件只有题号与对错，没有题面与出处
    assert {"id", "outcome", "kind"} <= set(data["rows"][0])


def test_paired_comparison_reports_counts_only(env):
    qs = bank_questions()
    first = run_once(env, qs, hit=lambda qid: False)
    second = run_once(env, qs, hit=lambda qid: True)
    v = second["vs_previous"]
    assert v["fixed"] == 29 and v["broken"] == 0 and v["significant_two_sided"] and v["decision"] == "pass"
    assert first["vs_previous"] is None
    sdir = env / "results" / "sealed"
    out = json.dumps([se.compare(first, second, sdir), se.paired_stats(first, second, sdir)], ensure_ascii=False)
    assert_no_leak(out, qs)


# ---------------------------------------------------------------- 暴露账本与过期

def test_ledger_counts_and_retire_and_expired(env):
    qs = bank_questions()
    sent = []
    r1 = run_once(env, qs, hit=lambda qid: True, cap=2, notify=lambda t, m: sent.append((t, m)))
    assert r1["exposure"] == {"used": 1, "limit": 2, "remaining": 1, "retire_due": False, "expired": False}
    assert not sent and se.RETIRE_MESSAGE not in "\n".join(se.format_summary(r1))
    r2 = run_once(env, qs, hit=lambda qid: True, cap=2, notify=lambda t, m: sent.append((t, m)))
    assert r2["exposure"]["retire_due"] and not r2["exposure"]["expired"]
    assert se.RETIRE_MESSAGE in "\n".join(se.format_summary(r2)) and len(sent) == 1
    r3 = run_once(env, qs, hit=lambda qid: True, cap=2, notify=lambda t, m: sent.append((t, m)))
    assert r3["meta"]["expired"] and "已过期批次" in "\n".join(se.format_summary(r3))
    ledger = se.read_ledger(env / "ledger.jsonl", "sealed-v1.jsonl")
    assert [row["run_no"] for row in ledger] == [1, 2, 3] and [row["expired"] for row in ledger] == [False, False, True]
    assert {"at", "label", "commit", "code_hash", "pass", "scored", "rate"} <= set(ledger[0])
    assert_no_leak(json.dumps(ledger, ensure_ascii=False), qs)
    st = se.status(env / "sealed-v1.jsonl", env / "ledger.jsonl", cap=2)
    assert st["used"] == 3 and st["remaining"] == 0 and st["expired"] and st["questions"] == len(qs)


def test_limit_env(monkeypatch):
    monkeypatch.setenv(se.LIMIT_ENV, "5")
    assert se.limit() == 5
    monkeypatch.setenv(se.LIMIT_ENV, "abc")
    assert se.limit() == se.DEFAULT_LIMIT
    monkeypatch.delenv(se.LIMIT_ENV)
    assert se.limit() == 12


# ---------------------------------------------------------------- 命令行

def _cli():
    spec = importlib.util.spec_from_file_location("memory_eval_cli", HERE / "memory-eval.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeEnv:
    def __init__(self, k=8):
        self.naive_baseline = None
        self.source_aliases = None
        self.derived_aliases = None

    def readers(self):
        return {"user_recall": Reader(lambda qid: int(qid[-3:]) % 2 == 0)}

    def close(self):
        pass


def test_cli_sealed_run_status_compare(env, capsys, monkeypatch):
    cli = _cli()
    qs = bank_questions()
    write_bank(env / "state" / "eval" / "memory-golden", qs)
    monkeypatch.setattr(cli.me, "LiveEnvironment", FakeEnv)
    rdir = env / "res"
    assert cli.main(["run", "--group", "sealed,holdout", "--results-dir", str(rdir)]) == 1
    assert cli.main(["run", "--group", "sealed", "--results-dir", str(rdir), "--ids", qs[0]["id"]]) == 1
    capsys.readouterr()
    assert cli.main(["run", "--group", "sealed", "--results-dir", str(rdir), "--dry-run"]) == 0
    assert cli.main(["run", "--group", "sealed", "--results-dir", str(rdir), "--no-baseline", "--json"]) == 0
    assert cli.main(["run", "--group", "sealed", "--results-dir", str(rdir), "--no-baseline"]) == 0
    assert cli.main(["sealed", "status"]) == 0
    captured = capsys.readouterr()
    assert_no_leak(captured.out + captured.err, qs)
    assert "已用 2 次" in captured.out and "剩余 10 次" in captured.out
    files = sorted(p.name for p in (rdir / "sealed").glob("*.json") if not p.name.endswith(".rows.json"))
    assert len(files) == 2 and not (rdir / "results.jsonl").exists()  # 不进普通结果目录与摘要
    assert cli.main(["compare", files[0], files[1], "--results-dir", str(rdir)]) == 0
    assert cli.main(["stats", files[0], files[1], "--results-dir", str(rdir)]) == 0
    captured = capsys.readouterr()
    assert_no_leak(captured.out + captured.err, qs)
    assert '"fixed": 0' in captured.out
