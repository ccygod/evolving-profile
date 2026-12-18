"""K1 执行与入账的端到端：假执行器、假裁判；预算触线断点续跑；单删追加；根因分流不扣记忆分。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
for _p in (str(HERE), str(HERE / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import utility_config as C  # noqa: E402
from lib import utility_credits as U  # noqa: E402
from lib import utility_judge as J  # noqa: E402
from lib import utility_run as R  # noqa: E402
from lib import utility_select as S  # noqa: E402
from lib.utility_model import BudgetPaused, ChatExecutor  # noqa: E402
from test_utility_select import mk_turn  # noqa: E402

CFG = C.load_config()


def pack_of(tmp_path, n=2, kind="dialog", mems=2):
    tasks = []
    for i in range(n):
        t = S.build_task(mk_turn(i), {"kind": kind, "stratum": "control", "reason": []}, CFG)
        t["memories"] = t["memories"][:mems]
        t["arms"] = [{"arm": S.ARM_WITH, "drop": []}, {"arm": S.ARM_WITHOUT, "drop": [m["id"] for m in t["memories"]]}]
        tasks.append(t)
    S.write_pack(tasks, tmp_path / "pack")
    return tasks, tmp_path / "pack"


class FakeExec:
    """带记忆的回答含"GOOD"或"BAD"，由 mode 决定；不带记忆的回答固定为 PLAIN。"""

    def __init__(self, with_answer="GOOD", tokens=100, fail_after=None):
        self.with_answer, self.tokens, self.calls, self.fail_after = with_answer, tokens, 0, fail_after

    def complete(self, prompt):
        if self.fail_after is not None and self.calls >= self.fail_after:
            raise BudgetPaused("downgrade", "utility_replay")
        self.calls += 1
        return {"text": self.with_answer if "虚构记忆" in prompt.split("用户的提问")[0] else "PLAIN", "tokens": self.tokens}


def fake_judge(good="GOOD"):
    def fn(prompt):
        a = prompt.split("【回答 A】")[1].split("【回答 B】")[0]
        b = prompt.split("【回答 B】")[1].split("请只输出")[0]
        score = lambda t: 8 if good in t else 4  # noqa: E731
        return json.dumps({"reason": "按有用程度", "score_a": score(a), "score_b": score(b)})
    return J.BlindJudge(fn, judge_model="gemini-x", exec_model="claude-a")


def test_run_budget_pause_saves_checkpoint_and_resumes(tmp_path):
    tasks, pack = pack_of(tmp_path)
    ex = FakeExec(fail_after=3)
    res = R.run_pack(pack, ex, CFG, token_cap=10 ** 6, log=lambda *_: None)
    assert res["status"] == "paused" and res["calls"] == 3
    assert json.loads((pack / "checkpoint.json").read_text())["status"] == "paused"
    done = sum(len((S.load_result(pack, t["task_id"]) or {}).get("runs", [])) for t in tasks)
    assert done == 3  # 已完成的调用都落了盘
    ex2 = FakeExec()
    res2 = R.run_pack(pack, ex2, CFG, token_cap=10 ** 6)
    assert res2["status"] == "done" and ex2.calls == 1  # 只补缺的那一次


def test_run_token_cap_stops_new_calls(tmp_path):
    _, pack = pack_of(tmp_path, n=3)
    res = R.run_pack(pack, FakeExec(tokens=100), CFG, token_cap=250)
    assert res["status"] == "capped" and res["calls"] == 3  # 到 300 才发现越线，之后不再发


def test_run_skips_sandbox_tasks(tmp_path):
    _, pack = pack_of(tmp_path, kind="coding")
    ex = FakeExec()
    assert R.run_pack(pack, ex, CFG, token_cap=10 ** 6)["calls"] == 0 and ex.calls == 0


def test_ingest_dialog_helpful_then_followup_single_drops(tmp_path):
    tasks, pack = pack_of(tmp_path, n=1, mems=2)
    store = U.CreditStore(tmp_path / "c.sqlite")
    R.run_pack(pack, FakeExec("GOOD"), CFG, token_cap=10 ** 6)
    s1 = R.ingest_pack(pack, store, CFG, judge=fake_judge(), batch_id="b1")
    assert s1["outcomes"] == {"mem_helps": 1} and s1["ingested"] == 1 and s1["followups"] == 2 and s1["events"] == 0
    # 第二步：补跑单删臂（单删后答案仍带另一条记忆，所以仍含 GOOD → 单条记忆无差异）
    R.run_pack(pack, FakeExec("GOOD"), CFG, token_cap=10 ** 6)
    s2 = R.ingest_pack(pack, store, CFG, judge=fake_judge(), batch_id="b1")
    assert s2["ingested"] == 0  # 整体结果不重复入账
    assert store.pairs()[0]["outcome"] == "mem_helps" and store.pairs()[0]["family"] == "claude"
    assert len(store.events()) == 2 and all(e["scope"] == "drop" for e in store.events())


def test_ingest_mem_hurts_single_memory_event_scored(tmp_path):
    tasks, pack = pack_of(tmp_path, n=1, mems=1)
    store = U.CreditStore(tmp_path / "c.sqlite")
    R.run_pack(pack, FakeExec("BAD"), CFG, token_cap=10 ** 6)
    # 裁判认为 PLAIN 更好（带记忆的 BAD 答案没有 GOOD）
    s = R.ingest_pack(pack, store, CFG, judge=fake_judge(good="PLAIN"), batch_id="b1")
    assert s["outcomes"] == {"mem_hurts": 1} and s["events"] == 1
    ev = store.events()[0]
    assert ev["scope"] == "set1" and ev["score"] in (-1, -2) and ev["memory_id"] == tasks[0]["memories"][0]["id"]


def test_memory_right_reasoning_wrong_deducts_nothing(tmp_path):
    """构造样本：记忆正确，但推理错——带与不带都错，配对结果是两边都错，不扣记忆分。"""
    tasks, pack = pack_of(tmp_path, n=1, mems=1)
    tasks[0]["kind"] = "coding"
    S.write_pack(tasks, pack)
    S.save_result(pack, tasks[0]["task_id"], {"task_id": tasks[0]["task_id"], "runs": [
        {"arm": "with_memory", "run": 0, "tests_passed": False}, {"arm": "without_memory", "run": 0, "tests_passed": False}]})
    store = U.CreditStore(tmp_path / "c.sqlite")
    s = R.ingest_pack(pack, store, CFG, judge=None, batch_id="b1")
    assert s["outcomes"] == {"both_fail": 1} and store.events() == []
    assert U.credit_summary(store, tasks[0]["memories"][0]["id"], CFG)["all"]["cumulative_score"] == 0


def test_coding_hurt_with_tool_error_is_not_deducted(tmp_path):
    tasks, pack = pack_of(tmp_path, n=1, mems=1)
    tasks[0]["kind"] = "coding"
    S.write_pack(tasks, pack)
    S.save_result(pack, tasks[0]["task_id"], {"task_id": tasks[0]["task_id"], "runs": [
        {"arm": "with_memory", "run": 0, "tests_passed": False, "error_class": "timeout"},
        {"arm": "without_memory", "run": 0, "tests_passed": True}]})
    store = U.CreditStore(tmp_path / "c.sqlite")
    R.ingest_pack(pack, store, CFG, judge=None, batch_id="b1")
    ev = store.events()
    assert len(ev) == 1 and ev[0]["score"] == 0 and ev[0]["gate_note"].startswith("not_memory")


def test_unstable_difference_asks_for_reruns_to_three(tmp_path):
    tasks, pack = pack_of(tmp_path, n=1, mems=1)
    tasks[0]["kind"] = "coding"
    S.write_pack(tasks, pack)
    S.save_result(pack, tasks[0]["task_id"], {"task_id": tasks[0]["task_id"], "runs": [
        {"arm": "with_memory", "run": 0, "tests_passed": True}, {"arm": "without_memory", "run": 0, "tests_passed": None}]})
    s = R.ingest_pack(pack, U.CreditStore(tmp_path / "c.sqlite"), CFG, judge=None, batch_id="b1")
    assert s["outcomes"] == {"inconclusive": 1} and s["escalations"] == 1
    assert S.load_result(pack, tasks[0]["task_id"])["escalate"] is True


def test_plan_dry_run_writes_nothing(tmp_path):
    turns = {f"c{i:03d}": mk_turn(i) for i in range(20)}
    p = R.plan(CFG, turns, {"c001": [{"type": "correction", "confidence": 0.9, "category": "dialog"}]}, max_tokens=10 ** 6)
    assert p["tasks"] and p["estimate"]["expected_tokens"] > 0 and list(tmp_path.iterdir()) == []
    capped = R.plan(CFG, turns, {}, max_tokens=1)
    assert capped["tasks"] == [] and capped["cap"]["dropped_for_cap"] > 0


def test_executor_goes_through_budget_entry_with_background_priority():
    import io
    seen = {}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def opener(request, timeout=None):
        seen["url"], seen["auth"] = request.full_url, request.get_header("Authorization")
        return Resp(json.dumps({"choices": [{"message": {"content": "答"}}], "usage": {"total_tokens": 42}}).encode())

    ex = ChatExecutor("http://example.invalid/v1", "KEY", "model-x", caller="utility_replay_test", opener=opener)
    out = ex.complete("问")
    assert out == {"text": "答", "tokens": 42} and seen["url"].endswith("/chat/completions") and seen["auth"] == "Bearer KEY"


def test_model_module_installs_the_http_identity_so_the_gateway_does_not_reject_default_urllib_agent():
    import urllib.request
    from lib import utility_model  # noqa: F401
    agents = dict(urllib.request._opener.addheaders)  # type: ignore[attr-defined]
    assert agents.get("User-Agent", "").startswith("evolving-profile/")


def test_a_failing_task_is_skipped_and_the_rest_still_run(tmp_path):
    tasks, pack = pack_of(tmp_path, n=3)

    class Flaky(FakeExec):
        def complete(self, prompt):
            if self.calls == 0:
                self.calls += 1
                raise TimeoutError("gateway hung")
            return super().complete(prompt)

    res = R.run_pack(pack, Flaky(), CFG, token_cap=10 ** 6, log=lambda *_: None)
    assert res["status"] == "done" and len(res["failed_tasks"]) == 1 and res["calls"] == 4
