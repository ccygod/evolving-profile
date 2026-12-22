"""知识库自动复盘：门槛触发、防重入与上限、互审驳回不生效、黄金题下降自动撤销、同家族互审如实标注、开关、撤销。

全部在临时目录里的假知识库上跑，模型是打桩函数，不联网。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import importlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

RULES = ("---\nid: kb-meta-803\ntype: method\nstatus: active\nsources: []\n---\n# 沉淀说明书\n\n## 一、写\n"
         "- [g-01] 写入前先查重。\n- [g-02] 不写密钥。\n- [g-03] 讲解要先给结论。\n")

CONTENT = ("---\nid: kb-20261201-001\ntype: method\nstatus: draft\nsources:\n  - 会话提炼\n---\n# 客户交流方法论\n\n"
           "## 一、会前\n\n先查对方单位的公开资料，列出三个可能的合作切口。会前准备要落到一页纸上。\n\n"
           "## 二、会后\n\n会后整理纪要，按对方关心的问题排序。纪要发出前请同事过一遍。\n")


def _git(root, *args):
    return subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(root), *args], capture_output=True, text=True, check=True)


class FakeLLM:
    """按调用方返回预设输出，并记下每次调用。"""

    def __init__(self, draft: dict, verdict: str = "approve", reason: str = "依据充分", fail_draft: bool = False,
                 disp: dict | None = None, disp_default: str = "agree"):
        self.draft, self.verdict, self.reason, self.fail_draft = draft, verdict, reason, fail_draft
        self.disp, self.disp_default = disp or {}, disp_default
        self.calls = []
        self.prompts = []

    def __call__(self, spec, prompt, *, caller, max_tokens, timeout):
        kind = "draft" if caller.endswith("draft") else "disposition" if "终局判定" in prompt else "patch"
        self.calls.append({"caller": caller, "model": spec["model"], "provider": spec["provider"], "kind": kind})
        self.prompts.append(prompt)
        if kind == "disposition":
            ids = sorted(set(re.findall(r'"note": "(n-[0-9a-f]{8})"', prompt)))
            items = [{"note": i, "verdict": self.disp.get(i, self.disp_default), "reason": "审查理由"} for i in ids]
            return {"text": json.dumps({"items": items}, ensure_ascii=False), "tokens": 200}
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
        cfg["mounts"] = [{"id": "main-kb", "name": "kb", "path": str(self.vault), "role": "primary", "enabled": True,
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
        return {"patches": [{"target_kb_id": "kb-meta-803", "title": "收窄查重条目", "ops": [{"op": "NARROW", "id": "g-01", "text": text}],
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
        self.assertEqual(res["status"], "settled")
        b = res["batches"][0]
        self.assertEqual(b["status"], "review_rejected")
        self.assertIn("证据不支持", b["reason"])
        self.assertEqual(list((self.vault / "inbox").glob("*.md")), [])      # 不留给人审
        self.assertNotIn("[g-01] When", self.doc())                          # 规则没变
        # 补丁被驳回：这些信号草拟“暂缓”、过互审后落地（只多一次结案提交），不再挂在门槛上
        self.assertEqual([d["outcome"] for d in res["dispositions"]], ["deferred"] * 5)
        self.assertIn("review_rejected", res["dispositions"][0]["reason"])
        self.assertEqual(_git(self.vault, "log", "--format=%s", f"{head.strip()}..HEAD").stdout.count("auto-reflect dispositions"), 1)
        fr = self.kp.friction_compute(30)
        self.assertEqual((fr["count"], fr["deferred"]), (0, 5))
        # 起草与互审是不同家族（补丁互审 + 终局互审）
        self.assertEqual([c["model"] for c in llm.calls], ["gpt-x", "qwen-y", "qwen-y"])
        self.assertFalse(b["review"]["same_family"])

    def test_evidence_gate_rejects_before_review(self):
        ids = self.notes(5, kind="gap")[:1]
        draft = {"patches": [{"target_kb_id": "kb-meta-803", "title": "新增一条", "ops": [{"op": "ADD", "after": "g-03", "text": "When 新情况 → Do 新动作。"}],
                              "sources": [f"note:{ids[0]}", "note:n-deadbeef"], "rationale": "x", "explain": "y" * 200}]}
        llm = FakeLLM(draft)
        res = self.ar.run(self.kp, force=True, llm=llm)
        b = res["batches"][0]
        self.assertEqual((b["status"], b["gate"]), ("gate_rejected", "evidence"))
        self.assertEqual([c["kind"] for c in llm.calls], ["draft", "disposition"])  # 补丁没花互审 token，只审终局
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
        # 修订被自动撤销：信号不算已处理，按“修订未生效”草拟暂缓并过互审
        self.assertTrue(all(d["outcome"] == "deferred" and "golden_reverted" in d["reason"] for d in res["dispositions"]))
        self.assertEqual(self.kp.friction_compute(30)["deferred"], 5)
        self.assertEqual(res["status"], "settled")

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

    # ---- 第二轮：内容文档、终局、暂缓
    def content_setup(self):
        (self.vault / "wiki/客户交流方法论.md").write_text(CONTENT, encoding="utf-8")
        _git(self.vault, "add", "-A")
        _git(self.vault, "commit", "-qm", "add content")
        self.kp.index_build(full=True, vectors=False)

    def note(self, nid, kind="correction", rules=(), days_ago=0, text="写纪要时人名只按录音转写推断，没有核实就交付", source="agent", diagnosis=None):
        at = (dt.datetime.now().astimezone() - dt.timedelta(days=days_ago)).isoformat(timespec="seconds")
        with (self.vault / self.kp.NOTES_LOG).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"id": nid, "at": at, "kind": kind, "text": text, "rules": list(rules), "host": "claude",
                                 "source": source, "diagnosis": diagnosis}, ensure_ascii=False) + "\n")
        _git(self.vault, "add", "-A")
        _git(self.vault, "commit", "-qm", "kb(note): one")
        (self.state / "knowledge-plane/friction-cache.json").unlink(missing_ok=True)
        return nid

    def content_patch(self, ids, find="会后整理纪要，按对方关心的问题排序。",
                      replace="会后整理纪要，按对方关心的问题排序；纪要里的人名、职务先按待办出行记录、记忆系统、公开资料核实，查不到的标存疑并写明查过哪里。"):
        return {"target_kb_id": "kb-20261201-001", "title": "纪要人名先核实", "edits": [{"find": find, "replace": replace}],
                "sources": [f"note:{i}" for i in ids], "rationale": "用户纠正：人名没核实。", "explain": "会后纪要的人名要先核实。" * 12}

    def test_content_doc_fusion_applies_via_propose_and_undo_reopens(self):
        self.content_setup()
        nid = self.note("n-c0000001", rules=("kb-20261201-001",))
        others = self.notes(4)
        draft = {"patches": [self.content_patch([nid])],
                 "dispositions": [{"note": i, "outcome": "closed", "diagnosis": "not_rule", "reason": "一次性需求"} for i in others]}
        llm = FakeLLM(draft)
        res = self.ar.run(self.kp, force=True, llm=llm)
        self.assertEqual(res["status"], "applied", res)
        b = res["batches"][0]
        self.assertEqual((b["kind"], b["status"], b["target"]), ("content", "applied", "wiki/客户交流方法论.md"))
        text = (self.vault / "wiki/客户交流方法论.md").read_text(encoding="utf-8")
        self.assertIn("查不到的标存疑", text)
        self.assertIn("先查对方单位的公开资料", text)  # 其余正文原样保留
        self.assertIn(f"note:{nid}", text)             # 来源并集：信号经被引用关闭（与人主动沉淀同一条路）
        self.assertIn("id: kb-20261201-001", text)
        # 一条用户纠正（2 分）就够内容融合，不因“只有一条”暂缓
        self.assertEqual(b["checks"]["evidence"]["score"], 2.0)
        self.assertIn("第 1 处", b["diff"][0]["id"])
        outcomes = {d["note"]: d["outcome"] for d in res["dispositions"]}
        self.assertEqual(outcomes[nid], "revised")
        self.assertEqual({outcomes[i] for i in others}, {"closed"})
        self.assertEqual(self.kp.friction_compute(30)["count"], 0)
        # 撤销这次修订：它关闭的信号重新打开
        u = self.kp.review_undo(b["commit"])
        self.assertTrue(u["ok"], u)
        self.assertNotIn("查不到的标存疑", (self.vault / "wiki/客户交流方法论.md").read_text(encoding="utf-8"))
        st = self.ar.status_summary(self.kp)["runs"][0]
        self.assertTrue(next(d for d in st["dispositions"] if d["note"] == nid)["reopened"])
        self.assertEqual(self.kp.friction_compute(30)["count"], 1)

    def test_content_fusion_needs_external_anchor(self):
        self.content_setup()
        ids = [self.note(f"n-a000000{i}", kind="gap", rules=("kb-20261201-001",)) for i in range(5)]  # 只有 AI 自检：5×0.5
        llm = FakeLLM({"patches": [self.content_patch(ids)], "dispositions": []})
        res = self.ar.run(self.kp, dry_run=True, llm=llm)
        b = res["batches"][0]
        self.assertEqual((b["status"], b["gate"]), ("gate_rejected", "evidence"))
        self.assertIn("全是 AI 自检", b["reason"])
        self.assertEqual([c["kind"] for c in llm.calls], ["draft", "disposition"])
        self.assertTrue(all(d["outcome"] == "deferred" for d in res["dispositions"]))

    def test_content_edit_must_match_exactly_once(self):
        with self.assertRaises(ValueError):
            self.ar.apply_edits("甲乙丙丁戊己庚辛\n甲乙丙丁戊己庚辛\n", [{"find": "甲乙丙丁戊己庚辛", "replace": "x"}], 6)
        with self.assertRaises(ValueError):
            self.ar.apply_edits("甲乙丙丁戊己庚辛\n", [{"find": "不存在的一段文字啊", "replace": "x"}], 6)
        out, diff = self.ar.apply_edits("- 第一条内容在这里\n- 第二条\n", [{"after": "第一条内容在这里", "insert": "- 新增一条"}], 6)
        self.assertEqual(out, "- 第一条内容在这里\n- 新增一条\n- 第二条\n")
        self.assertEqual(diff[0]["change"], "新增")

    def test_numbered_docs_stay_ops_only(self):
        ids = self.notes(5)
        p = self.content_patch(ids)
        p["target_kb_id"] = "kb-meta-803"
        res = self.ar.run(self.kp, dry_run=True, llm=FakeLLM({"patches": [p]}))
        self.assertEqual(res["batches"][0]["status"], "gate_rejected")
        self.assertIn("ops", res["batches"][0]["reason"])

    def test_other_library_is_skipped_with_ownership_reason(self):
        other = Path(self.tmp.name) / "other"
        (other / "cards").mkdir(parents=True)
        (other / "cards/卡片.md").write_text("---\nid: kb-20261202-009\ntype: concept\nstatus: active\n---\n# 培训卡片\n\n正文内容。\n", encoding="utf-8")
        cfg = self.kp.load_config()
        cfg["mounts"].append({"id": "ref-notes", "name": "示例参考库", "path": str(other), "role": "reference", "enabled": True,
                              "include": ["**/*.md"], "exclude": [], "readonly_dirs": [], "health_cmd": "", "write_mode": "native_rules"})
        self.assertTrue(self.kp.config_set(cfg)["ok"])
        self.kp.index_build(full=True, vectors=False)
        nid = self.note("n-e0000001", rules=("kb-20261202-009",))
        self.notes(4)
        p = self.content_patch([nid])
        p["target_kb_id"] = "kb-20261202-009"
        llm = FakeLLM({"patches": [p]})
        res = self.ar.run(self.kp, dry_run=True, llm=llm)
        b = res["batches"][0]
        self.assertEqual(b["gate"], "ownership")
        self.assertIn("示例参考库", b["reason"])
        self.assertIn("示例参考库", llm.prompts[0])  # 起草时就告诉模型这个库不归自动复盘写

    def test_a_tool_defect_leaves_the_rule_review_for_good(self):
        self.content_setup()
        ids = [self.note(f"n-d000001{i}", kind="gap", rules=("g-02",), text="提案工具缺一个参数，换什么写法都报同样的错") for i in range(5)]
        draft = {"patches": [], "dispositions": [{"note": i, "outcome": "deferred", "diagnosis": "tool_defect", "reason": "缺参数，填类型即复现"} for i in ids]}
        res = self.ar.run(self.kp, force=True, llm=FakeLLM(draft))
        self.assertEqual(res["status"], "settled", res)
        f = self.kp.friction_compute(30)
        self.assertEqual((f["count"], f["deferred"], len(f["tool_defects"])), (0, 0, 5))

    def test_golden_counts_compare_as_numbers(self):
        self.assertFalse(self.ar.golden_declined({"cases": 44, "mrr": .8, "hit_at_3_count": "9/44"}, {"cases": 44, "mrr": .8, "hit_at_3_count": "10/44"}))

    def test_dispositions_close_defer_dispute_and_undo_restores(self):
        self.content_setup()
        a = self.note("n-d0000001", text="一次性的格式需求", diagnosis="not_rule")
        b = self.note("n-d0000002", rules=("kb-20261201-001",))
        c = self.note("n-d0000003", rules=("kb-20261201-001",), text="会前没查资料")
        d = self.note("n-d0000004", kind="gap", rules=("g-02",))
        e = self.note("n-d0000005", kind="correction", rules=("g-03",))
        draft = {"patches": [], "dispositions": [
            {"note": a, "outcome": "closed", "diagnosis": "not_rule", "reason": "一次性需求，不是规则问题"},
            {"note": b, "outcome": "closed", "diagnosis": "rule_missing", "reason": "已写进方法论",
             "covered_by": {"kb_id": "kb-20261201-001", "quote": "纪要发出前请同事过一遍"}},
            {"note": c, "outcome": "closed", "diagnosis": "rule_missing", "reason": "已写进",
             "covered_by": {"kb_id": "kb-20261201-001", "quote": "这句话原文里根本没有"}},
            {"note": d, "outcome": "deferred", "reason": "只有 AI 自检，缺外部证据"}]}  # e 漏判
        llm = FakeLLM(draft, disp={e: "disagree"})
        head = _git(self.vault, "rev-parse", "HEAD").stdout.strip()
        res = self.ar.run(self.kp, force=True, llm=llm)
        self.assertEqual(res["status"], "settled", res)
        got = {x["note"]: x for x in res["dispositions"]}
        self.assertEqual(got[a]["outcome"], "closed")
        self.assertEqual((got[b]["outcome"], got[b]["diagnosis"]), ("closed", "rule_missing"))
        self.assertEqual((got[c]["outcome"], got[c]["by"]), ("deferred", "close_unverified"))  # 摘句对不上：不许关闭
        self.assertEqual(got[d]["outcome"], "deferred")
        self.assertEqual((got[e]["outcome"], got[e]["proposed"], got[e]["by"]), ("open", "deferred", "missing"))  # 互审不同意：留着
        self.assertIn("kb-20261201-001", got[c]["rules"])
        rec = json.loads((self.vault / self.kp.ARCHIVE_DIR / f"{self.kp.AUTO_DISPOSITION_PREFIX}{res['id']}.json").read_text(encoding="utf-8"))
        self.assertEqual([x["ref"] for x in rec["closed"]], [f"note:{a}", f"note:{b}"])
        self.assertNotIn("note:", json.dumps(rec["deferred"], ensure_ascii=False))  # 暂缓只写裸编号，不算已处理
        fr = self.kp.friction_compute(30)
        self.assertEqual((fr["count"], fr["deferred"]), (1, 2))  # 门槛只剩互审不同意的那条
        commit = res["disposition_commit"]
        self.assertEqual(self.kp._undo_window(self.kp.load_config(), commit), 168.0)
        st = self.ar.status_summary(self.kp)["runs"][0]
        self.assertTrue(st["disposition_undoable"])
        self.assertEqual(st["outcome_counts"], {"revised": 0, "closed": 2, "deferred": 2, "open": 1})
        # 撤销结案提交：关闭与暂缓一并恢复
        self.assertTrue(self.kp.review_undo(commit)["ok"])
        fr = self.kp.friction_compute(30)
        self.assertEqual((fr["count"], fr["deferred"]), (5, 0))
        st = self.ar.status_summary(self.kp)["runs"][0]
        self.assertTrue(st["disposition_undone"])
        self.assertTrue(all(x["reopened"] for x in st["dispositions"] if x["outcome"] in ("closed", "deferred")))
        self.assertNotEqual(head, _git(self.vault, "rev-parse", "HEAD").stdout.strip())

    def test_deferred_reopens_on_new_signal_for_same_entry_or_expiry(self):
        self.content_setup()
        ids = [self.note(f"n-f000000{i}", kind="gap", rules=("kb-20261201-001",)) for i in range(5)]
        llm = FakeLLM({"patches": [], "dispositions": [{"note": i, "outcome": "deferred", "reason": "只有 AI 自检"} for i in ids]})
        res = self.ar.run(self.kp, force=True, llm=llm)
        self.assertEqual(res["status"], "settled")
        self.assertEqual(self.kp.friction_compute(30)["count"], 0)
        self.assertEqual(self.ar.due(self.kp, now=dt.datetime.now().astimezone() + dt.timedelta(hours=7))["state"], "waiting_signals")
        # 指向别的条目的新信号：不影响暂缓
        self.note("n-f1000001", kind="gap", rules=("g-02",))
        self.assertEqual(self.kp.friction_compute(30)["count"], 1)
        # 指向同一文档的新信号：同一文档的暂缓信号提前重开
        self.note("n-f1000002", kind="correction", rules=("kb-20261201-001",))
        fr = self.kp.friction_compute(30)
        self.assertEqual((fr["count"], fr["deferred"]), (7, 0))
        # 到期：重新计入
        f = self.vault / self.kp.ARCHIVE_DIR / f"{self.kp.AUTO_DISPOSITION_PREFIX}{res['id']}.json"
        rec = json.loads(f.read_text(encoding="utf-8"))
        rec["at"] = "2999-01-01T00:00:00+00:00"  # 让“新信号”判定失效，只看到期
        for x in rec["deferred"]:
            x["until"] = "2000-01-01T00:00:00+00:00"
        f.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(self.kp.friction_compute(30)["deferred"], 0)

    def test_draft_prompt_states_correction_weight_and_hard_floor(self):
        self.content_setup()
        self.note("n-b0000001", rules=("kb-20261201-001",))
        self.notes(4)
        llm = FakeLLM({"patches": [], "dispositions": []})
        self.ar.run(self.kp, dry_run=True, llm=llm)
        p = llm.prompts[0]
        self.assertIn("一条用户纠正就有 2 分", p)
        self.assertIn("不要因为“只有一条”就暂缓", p)
        self.assertIn('"severity":"hard"', p)
        self.assertIn("只有 AI 自检信号（0.5 分）的条目，攒再多也只作候选", p)
        self.assertIn("内容文档 kb-20261201-001", p)    # 信号点名的内容文档送给了起草模型
        self.assertIn("n-b0000001", p.rsplit("恰好一次", 1)[1])  # 每条都要给终局
        self.assertIn("用户纠正（kind=correction，2 分）一条就够", llm.prompts[-1])  # 终局互审也讲了


if __name__ == "__main__":
    unittest.main()
