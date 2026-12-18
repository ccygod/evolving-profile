"""知识库自动复盘：门槛触发、防重入与上限、互审驳回不生效、黄金题下降自动撤销、同家族互审如实标注、开关、撤销。

全部在临时目录里的假知识库上跑，模型是打桩函数，不联网。
"""
import datetime as dt
import hashlib
import importlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

RULES = ("---\nid: kb-meta-003\ntype: method\nstatus: active\nsources: []\n---\n# 沉淀说明书\n\n## 一、写\n"
         "- [g-01] 写入前先查重。\n- [g-02] 不写密钥。\n- [g-03] 讲解要先给结论。\n")


def _git(root, *args):
    return subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(root), *args], capture_output=True, text=True, check=True)


class FakeLLM:
    """按调用方返回预设输出，并记下每次调用。"""

    def __init__(self, draft: dict, verdict: str = "approve", reason: str = "依据充分", fail_draft: bool = False):
        self.draft, self.verdict, self.reason, self.fail_draft = draft, verdict, reason, fail_draft
        self.calls = []

    def __call__(self, spec, prompt, *, caller, max_tokens, timeout):
        self.calls.append({"caller": caller, "model": spec["model"], "provider": spec["provider"]})
        if caller.endswith("draft"):
            if self.fail_draft:
                raise RuntimeError("provider down")
            return {"text": "```json\n" + json.dumps(self.draft, ensure_ascii=False) + "\n```", "tokens": 1000}
        return {"text": json.dumps({"verdict": self.verdict, "reason": self.reason, "risks": []}, ensure_ascii=False), "tokens": 300}


class AutoReflectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.state = base / "state"
        self.vault = base / "vault"
        (self.vault / "meta").mkdir(parents=True)
        (self.vault / "wiki").mkdir()
        (self.vault / "inbox/rejected").mkdir(parents=True)
        (self.vault / "meta/沉淀说明书.md").write_text(RULES, encoding="utf-8")
        _git(self.vault, "init", "-q")
        _git(self.vault, "config", "user.email", "t@example.invalid")
        _git(self.vault, "config", "user.name", "t")
        _git(self.vault, "add", "-A")
        _git(self.vault, "commit", "-qm", "init")
        os.environ["EVOLVING_PROFILE_STATE_ROOT"] = str(self.state)
        import lib.knowledge_plane as kp
        self.kp = importlib.reload(kp)
        import lib.kb_auto_reflect as ar
        self.ar = importlib.reload(ar)
        cfg = self.kp.load_config()
        cfg["mounts"] = [{"id": "personal-kb", "name": "kb", "path": str(self.vault), "role": "primary", "enabled": True,
                          "include": ["**/*.md"], "exclude": [], "readonly_dirs": ["raw/"], "health_cmd": ""}]
        cfg["retrieval"]["vector_enabled"] = False
        cfg["retrieval"]["auto_refresh_seconds"] = 0
        self.assertTrue(self.kp.config_set(cfg)["ok"])
        self.kp.index_build(full=True, vectors=False)
        self.providers(("https://gw-a.example.invalid/v1", "gpt-x"), ("https://gw-b.example.invalid/v1", "qwen-y"))
        self.spawned = []

    def tearDown(self):
        os.environ.pop("EVOLVING_PROFILE_STATE_ROOT", None)
        self.tmp.cleanup()

    # ---- helpers
    def providers(self, *pairs):
        f = self.state / "config/runtime-settings.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        prov = [{"name": f"p{i}", "base_url": u, "model": m, "api_key": "test-key"} for i, (u, m) in enumerate(pairs)]
        f.write_text(json.dumps({"providers": {"primary": prov[0], "fallbacks": prov[1:]}}), encoding="utf-8")

    def notes(self, n, kind="correction", rules=("g-01",)):
        f = self.vault / self.kp.NOTES_LOG
        f.parent.mkdir(parents=True, exist_ok=True)
        ids = []
        today = dt.datetime.now().astimezone()
        with f.open("a", encoding="utf-8") as fh:
            for i in range(n):
                nid = "n-" + hashlib.sha1(f"{i}-{n}-{kind}".encode()).hexdigest()[:8]
                at = (today - dt.timedelta(days=i % 3)).isoformat(timespec="seconds")
                fh.write(json.dumps({"id": nid, "at": at, "kind": kind, "text": f"第 {i} 条测试信号：写入前没有查重",
                                     "rules": list(rules), "host": "claude" if i % 2 else "codex", "source": "agent"}, ensure_ascii=False) + "\n")
                ids.append(nid)
        _git(self.vault, "add", "-A")
        _git(self.vault, "commit", "-qm", "kb(note): test")
        (self.state / "knowledge-plane/friction-cache.json").unlink(missing_ok=True)
        return ids

    def narrow(self, ids, text="When 写入任何文档前 → Do 先 kb_search 查重并读最相近的两篇。"):
        return {"patches": [{"target_kb_id": "kb-meta-003", "title": "收窄查重条目", "ops": [{"op": "NARROW", "id": "g-01", "text": text}],
                             "sources": [f"note:{i}" for i in ids], "rationale": "多次写入前没查重。",
                             "explain": "这条规则原来太笼统，Agent 不知道查重具体要做什么。" * 4}], "skipped": []}

    def doc(self):
        return (self.vault / "meta/沉淀说明书.md").read_text(encoding="utf-8")

    def spawn(self, kp, trigger):
        self.spawned.append(trigger)

    # ---- 触发
    def test_ripe_signals_trigger_a_background_run(self):
        self.notes(5)
        res = self.ar.maybe_trigger(self.kp, trigger="auto", spawn=self.spawn)
        self.assertEqual(res, {"triggered": True, "state": "spawned"})
        self.assertEqual(self.spawned, ["auto"])
        # 刚启动：再查一次不会重复起进程（节流 + starting）
        self.assertFalse(self.ar.maybe_trigger(self.kp, trigger="schedule", spawn=self.spawn)["triggered"])
        self.assertEqual(self.spawned, ["auto"])

    def test_below_threshold_never_triggers(self):
        self.notes(4)
        res = self.ar.maybe_trigger(self.kp, trigger="schedule", spawn=self.spawn)
        self.assertFalse(res["triggered"])
        self.assertEqual(res["state"], "waiting_signals")
        self.assertEqual(self.spawned, [])
        self.assertIn("再攒 1 条", self.ar.due(self.kp)["text"])

    def test_inbox_autoapply_hook_checks_only_for_auto_and_schedule(self):
        self.notes(5)
        calls = []
        self.ar._spawn_default = lambda kp, trigger: calls.append(trigger)
        self.kp.inbox_autoapply(host="claude")
        self.assertEqual(calls, [])
        self.kp.inbox_autoapply(host="schedule")
        self.assertEqual(calls, ["schedule"])

    # ---- 防重入、每日上限、间隔、退避
    def test_lock_daily_cap_and_interval(self):
        self.notes(5)
        a = self.ar.acfg(self.kp)
        self.assertTrue(self.ar.acquire_lock(self.kp, a, "other"))
        self.assertEqual(self.ar.due(self.kp)["state"], "running")
        llm = FakeLLM(self.narrow([]))
        self.assertEqual(self.ar.run(self.kp, force=True, llm=llm)["reason"], "running")
        self.assertEqual(llm.calls, [])
        self.ar.release_lock(self.kp, "other")
        # 残留锁（持有进程已不在）自动清掉
        (self.state / "knowledge-plane" / self.ar.LOCK_FILE).write_text(json.dumps({"pid": 999999, "at": "2020-01-01T00:00:00+00:00", "run": "x"}))
        self.assertIsNone(self.ar.lock_info(self.kp, a))
        now = dt.datetime.now().astimezone()
        with (self.state / "knowledge-plane" / self.ar.RUNS_FILE).open("a", encoding="utf-8") as fh:
            for _ in range(2):
                fh.write(json.dumps({"id": "r", "at": now.isoformat(), "status": "nothing", "tokens": {"total": 10}}) + "\n")
        self.assertEqual(self.ar.due(self.kp)["state"], "daily_cap")
        (self.state / "knowledge-plane" / self.ar.RUNS_FILE).unlink()
        st = self.ar.load_state(self.kp)
        st["last_run_at"] = now.isoformat()
        self.ar.save_state(self.kp, st)
        self.assertEqual(self.ar.due(self.kp)["state"], "interval")

    def test_failure_backs_off(self):
        ids = self.notes(5)
        res = self.ar.run(self.kp, force=True, llm=FakeLLM(self.narrow(ids), fail_draft=True))
        self.assertEqual(res["status"], "failed")
        self.assertEqual(len(res["errors"]), 2)  # 两个候选都试过
        d = self.ar.due(self.kp)
        self.assertEqual(d["state"], "backoff")
        self.assertIn("draft_failed", d["text"])
        self.assertNotIn("[g-01] When", self.doc())

    def test_token_cap(self):
        ids = self.notes(5)
        cfg = self.kp.load_config(); cfg["auto_reflect"] = {"daily_token_cap": 500}; self.kp._save_config(cfg)
        llm = FakeLLM(self.narrow(ids))
        res = self.ar.run(self.kp, force=True, llm=llm)
        # 起草用掉 1000 已超上限：互审不再调用，补丁不生效
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["reason"], "token_cap")
        self.assertEqual([c["caller"] for c in llm.calls], ["kb_auto_reflect.draft"])
        self.assertNotIn("[g-01] When", self.doc())
        self.assertEqual(self.ar.due(self.kp)["state"], "backoff")

    # ---- 互审
    def test_review_rejection_changes_nothing_and_keeps_signals(self):
        ids = self.notes(5)
        head = _git(self.vault, "rev-parse", "HEAD").stdout
        llm = FakeLLM(self.narrow(ids), verdict="reject", reason="证据不支持这样改")
        res = self.ar.run(self.kp, force=True, llm=llm)
        self.assertEqual(res["status"], "rejected")
        b = res["batches"][0]
        self.assertEqual(b["status"], "review_rejected")
        self.assertIn("证据不支持", b["reason"])
        self.assertEqual(_git(self.vault, "rev-parse", "HEAD").stdout, head)  # 没有任何提交
        self.assertEqual(list((self.vault / "inbox").glob("*.md")), [])      # 不留给人审
        self.assertEqual(self.kp.friction_compute(30)["count"], 5)            # 信号留着
        # 信号没变：下一次不重复花模型
        self.assertEqual(self.ar.due(self.kp, now=dt.datetime.now().astimezone() + dt.timedelta(hours=7))["state"], "unchanged")
        # 起草与互审是不同家族
        self.assertEqual([c["model"] for c in llm.calls], ["gpt-x", "qwen-y"])
        self.assertFalse(b["review"]["same_family"])

    def test_evidence_gate_rejects_before_review(self):
        ids = self.notes(5, kind="gap")[:1]
        draft = {"patches": [{"target_kb_id": "kb-meta-003", "title": "新增一条", "ops": [{"op": "ADD", "after": "g-03", "text": "When 新情况 → Do 新动作。"}],
                              "sources": [f"note:{ids[0]}", "note:n-deadbeef"], "rationale": "x", "explain": "y" * 200}]}
        llm = FakeLLM(draft)
        res = self.ar.run(self.kp, force=True, llm=llm)
        b = res["batches"][0]
        self.assertEqual((b["status"], b["gate"]), ("gate_rejected", "evidence"))
        self.assertEqual([c["caller"] for c in llm.calls], ["kb_auto_reflect.draft"])  # 没花互审 token
        self.assertEqual(b["sources"], [f"note:{ids[0]}"])  # 不认识的信号编号被剔除

    def test_same_family_review_is_labelled(self):
        self.providers(("https://gw-a.example.invalid/v1", "qwen-a"), ("https://gw-b.example.invalid/v1", "qwen-b"))
        ids = self.notes(5)
        res = self.ar.run(self.kp, dry_run=True, llm=FakeLLM(self.narrow(ids)))
        self.assertEqual(res["status"], "would_apply")
        self.assertTrue(res["pairing"]["same_family"])
        self.assertEqual(res["pairing"]["label"], "同家族互审（只有一个家族可用）")
        self.assertTrue(res["batches"][0]["review"]["same_family"])
        # 只有一个模型：不能互审，不跑
        self.providers(("https://gw-a.example.invalid/v1", "qwen-a"))
        self.assertEqual(self.ar.due(self.kp)["state"], "no_model")

    def test_dry_run_writes_nothing(self):
        ids = self.notes(5)
        res = self.ar.run(self.kp, dry_run=True, llm=FakeLLM(self.narrow(ids)))
        self.assertEqual(res["batches"][0]["status"], "would_apply")
        self.assertTrue(res["batches"][0]["diff"])
        self.assertFalse((self.state / "knowledge-plane" / self.ar.RUNS_FILE).exists())
        self.assertNotIn("[g-01] When", self.doc())

    # ---- 生效、撤销、黄金题
    def test_applied_patch_is_recorded_undoable_and_undo_restores(self):
        ids = self.notes(5)
        res = self.ar.run(self.kp, force=True, llm=FakeLLM(self.narrow(ids)))
        self.assertEqual(res["status"], "applied", res)
        b = res["batches"][0]
        self.assertTrue(b["commit"])
        self.assertIn("[g-01] When 写入任何文档前", self.doc())
        self.assertEqual(self.kp.friction_compute(30)["count"], 0)  # 引用的信号已处理
        st = self.ar.status_summary(self.kp)
        item = st["runs"][0]["batches"][0]
        self.assertTrue(item["undoable"])
        self.assertEqual(st["runs"][0]["drafter"]["model"], "gpt-x")
        self.assertEqual(st["runs"][0]["reviewer"]["model"], "qwen-y")
        self.assertEqual(st["runs"][0]["signal_count"], 5)
        # 撤销窗口：自动复盘的修订 7 天，其他提案照旧 24 小时
        cfg = self.kp.load_config()
        self.assertEqual(self.kp._undo_window(cfg, b["commit"]), 168.0)
        self.assertEqual(self.kp._undo_window(cfg, "abcdef1"), 24.0)
        recent = next(r for r in self.kp.review_list()["recent_actions"] if r["commit"] == b["commit"])
        self.assertTrue(recent["auto_reflect"])
        self.assertEqual(recent["undo_window_hours"], 168.0)
        undo = self.kp.review_undo(b["commit"])
        self.assertTrue(undo["ok"], undo)
        self.assertNotIn("[g-01] When", self.doc())
        item = self.ar.status_summary(self.kp)["runs"][0]["batches"][0]
        self.assertTrue(item["undone"])
        self.assertFalse(item["undoable"])

    def test_golden_decline_reverts_automatically(self):
        ids = self.notes(5)
        runs = iter([{"hit_at_3_count": 5, "mrr": 0.8, "cases": 6, "at": "a"}, {"hit_at_3_count": 4, "mrr": 0.7, "cases": 6, "at": "b"}])
        self.kp._golden = lambda: [{"id": "x"}]
        self.kp.golden_run = lambda reason="manual": next(runs)
        res = self.ar.run(self.kp, force=True, llm=FakeLLM(self.narrow(ids)))
        b = res["batches"][0]
        self.assertEqual(b["status"], "golden_reverted", b)
        self.assertTrue(b["golden"]["declined"])
        self.assertNotIn("[g-01] When", self.doc())
        self.assertEqual(list((self.vault / "inbox").glob("*.md")), [])  # 不留给人审
        self.assertTrue(list((self.vault / "inbox/rejected").glob("*.md")))
        self.assertEqual(self.kp.friction_compute(30)["count"], 5)  # 信号重新打开，下次再处理
        self.assertEqual(res["status"], "rejected")

    def test_golden_flat_keeps_the_patch(self):
        self.assertFalse(self.ar.golden_declined({"hit_at_3_count": 5, "mrr": 0.8, "cases": 6}, {"hit_at_3_count": 5, "mrr": 0.8, "cases": 6}))
        self.assertTrue(self.ar.golden_declined({"hit_at_3_count": 5, "mrr": 0.8, "cases": 6}, {"hit_at_3_count": 5, "mrr": 0.79, "cases": 6}))
        self.assertFalse(self.ar.golden_declined({"hit_at_3_count": 5, "mrr": 0.8, "cases": 6}, {"hit_at_3_count": 3, "mrr": 0.5, "cases": 9}))

    # ---- 开关
    def test_switch_off_means_nothing_runs(self):
        self.notes(5)
        cfg = self.kp.load_config(); cfg["auto_reflect"] = {"enabled": False}; self.kp._save_config(cfg)
        self.ar._spawn_default = lambda kp, trigger: self.spawned.append(trigger)
        self.kp.inbox_autoapply(host="auto")
        self.kp.inbox_autoapply(host="schedule")
        self.assertEqual(self.spawned, [])
        self.assertFalse((self.state / "knowledge-plane" / self.ar.STATE_FILE).exists())
        llm = FakeLLM(self.narrow([]))
        self.assertEqual(self.ar.run(self.kp, force=True, llm=llm)["reason"], "disabled")
        self.assertEqual(llm.calls, [])
        self.assertEqual(self.kp.review_pending()["auto_reflect"]["state"], "disabled")

    def test_auto_accept_off_pauses(self):
        self.notes(5)
        cfg = self.kp.load_config(); cfg["write"]["auto_accept"] = False; self.kp._save_config(cfg)
        self.assertEqual(self.ar.due(self.kp)["state"], "auto_accept_off")

    def test_model_family_and_reviewer_order(self):
        self.assertEqual(self.ar.model_family("gpt-6.1-terra"), "openai")
        self.assertEqual(self.ar.model_family("qwen3.7-flash"), "qwen")
        self.assertEqual(self.ar.model_family("claude-haiku-5-5"), "anthropic")
        c = lambda u, m: self.ar._spec("x", u, m, "k", "t")  # noqa: E731
        d = c("https://a.example.invalid/v1", "gpt-a")
        order = self.ar.reviewer_order([d, c("https://a.example.invalid/v1", "gpt-b"), c("https://b.example.invalid/v1", "gpt-c"),
                                        c("https://c.example.invalid/v1", "qwen-z")], d)
        self.assertEqual([o["model"] for o in order], ["qwen-z", "gpt-c", "gpt-b"])

    def test_meta_review_no_longer_asks_for_human_or_manual_cross_review(self):
        self.notes(5)
        how = self.kp.meta_review(30)["how_to_revise"]
        self.assertNotIn("请用另一家的模型审", how)
        self.assertIn("自动复盘", how)
        fw = self.kp.flywheel(30)
        self.assertIn("next", fw["auto_reflect"])


if __name__ == "__main__":
    unittest.main()
