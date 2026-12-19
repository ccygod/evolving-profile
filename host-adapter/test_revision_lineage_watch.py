"""修订血缘与观察期（WP-813）：血缘圈定、两档处理、预演不改数据；观察期状态机；熔断与累积检验触发；
影子模式不动数据；回滚写记录并抑制重提；开关关时行为不变。

全部在临时目录里的假知识库上跑，内容虚构；观察期的对话与负面信号由打桩的数据源给出。
"""
from __future__ import annotations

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


def _git(root, *args):
    return subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(root), *args], capture_output=True, text=True, check=True)


DOC_A = ("---\nid: kb-20261101-001\ntype: method\nstatus: active\nsources: []\n---\n# 会议纪要写法\n\n"
         "纪要先写结论，再写待办。每条待办写清负责人与截止日期。\n\n纪要发出前核对人名与数字。\n")
DOC_Z = ("---\nid: kb-20261101-002\ntype: method\nstatus: active\nsources: []\n---\n# 报价单格式\n\n"
         "报价单按项目分组列出单价与数量。合计金额放在最后一行。\n\n报价有效期写在抬头下方。\n")


class Clock:
    """每次取时间前进一分钟，保证同一测试里的登记、写入、撤销先后分明。"""

    def __init__(self):
        self.t = dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.timezone.utc).astimezone()

    def __call__(self):
        self.t += dt.timedelta(minutes=1)
        return self.t


class FakeProvider:
    """观察期内的相关对话由 turns 给出；基线窗口内给 base 轮（全不负面）；全局负面率 5%。"""

    def __init__(self, turns: list[int], base: int = 0):
        self.turns, self.base = turns, base

    def related_turns(self, target, kb_ids, since, until):
        if self._is_baseline(since, until):
            return [{"at": "", "check_id": f"b{i}", "negative": False} for i in range(self.base)]
        return [{"at": "", "check_id": f"t{i}", "negative": bool(x)} for i, x in enumerate(self.turns)]

    def global_rate(self, since, until):
        return 5, 100

    @staticmethod
    def _is_baseline(since, until):
        return (until - since) >= dt.timedelta(days=29)


class Base(unittest.TestCase):
    revisions: dict | None = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.state, self.vault = base / "state", base / "vault"
        for d in ("meta", "wiki", "inbox/rejected"):
            (self.vault / d).mkdir(parents=True)
        (self.vault / "wiki/会议纪要写法.md").write_text(DOC_A, encoding="utf-8")
        (self.vault / "wiki/报价单格式.md").write_text(DOC_Z, encoding="utf-8")
        _git(self.vault, "init", "-q")
        _git(self.vault, "config", "user.email", "t@example.invalid")
        _git(self.vault, "config", "user.name", "t")
        _git(self.vault, "add", "-A")
        _git(self.vault, "commit", "-qm", "init")
        os.environ["EVOLVING_PROFILE_STATE_ROOT"] = str(self.state)
        import lib.knowledge_plane as kp
        self.kp = importlib.reload(kp)
        import lib.revision_lineage as rl
        import lib.revision_watch as rw
        self.rl = importlib.reload(rl)
        self.rw = importlib.reload(rw)
        self.clock = Clock()
        self.rl.now_dt = self.clock
        cfg = self.kp.load_config()
        cfg["mounts"] = [{"id": "main-kb", "name": "kb", "path": str(self.vault), "role": "primary", "enabled": True,
                          "include": ["**/*.md"], "exclude": [], "readonly_dirs": ["raw/"], "health_cmd": ""}]
        cfg["retrieval"]["vector_enabled"] = False
        cfg["retrieval"]["auto_refresh_seconds"] = 0
        cfg.setdefault("auto_reflect", {})["enabled"] = False
        if self.revisions is not None:
            cfg["revisions"] = dict(self.revisions)
        self.assertTrue(self.kp.config_set(cfg)["ok"])
        self.kp.index_build(full=True, vectors=False)

    def tearDown(self):
        os.environ.pop("EVOLVING_PROFILE_STATE_ROOT", None)
        self.tmp.cleanup()

    def set_rev(self, **kw):
        cfg = self.kp.load_config()
        cfg["revisions"] = {**(cfg.get("revisions") or {}), **kw}
        self.assertTrue(self.kp.config_set(cfg)["ok"])

    def new_doc(self, title, body, host="claude"):
        res = self.kp._propose(title, body, host=host)
        self.assertTrue(res.get("applied"), res)
        return res

    def revise(self, kb_id, rel, extra, host="claude"):
        text = (self.vault / rel).read_text(encoding="utf-8")
        body = self.kp.parse_frontmatter(text)[1].rstrip() + "\n\n" + extra + "\n"
        res = self.kp._propose("修订：" + extra[:10], body, host=host, target_kb_id=kb_id)
        self.assertTrue(res.get("applied"), res)
        return res

    def revs(self):
        return self.rl.load(self.kp)

    def rev_of(self, commit):
        return self.rl.find_by_commit(self.revs(), commit)[0]

    def rdir_digest(self):
        d = Path(self.kp.KP_ROOT) / "revisions"
        if not d.exists():
            return None
        return {p.name: hashlib.sha1(p.read_bytes()).hexdigest() for p in sorted(d.iterdir())}


# =========================================================================== 开关关时行为不变

class SwitchesOffTest(Base):
    revisions = None

    def test_off_writes_nothing_and_search_undo_unchanged(self):
        res = self.revise("kb-20261101-001", "wiki/会议纪要写法.md", "纪要标题写会议日期。")
        self.assertIsNone(self.rdir_digest(), "开关全关时不应写 revisions 目录")
        self.assertTrue(self.kp.review_undo(res["apply_commit"])["ok"])
        self.assertIsNone(self.rdir_digest())
        before = self.kp.search("纪要 结论 待办", host="test", record=False)
        # 显式写成关（off/False）与完全没有 revisions 段，检索结果逐字一致（去掉耗时字段）
        self.set_rev(revision_lineage_cleanup=False, revision_watch="off")
        after = self.kp.search("纪要 结论 待办", host="test", record=False)
        for r in (before, after):
            r.pop("latency_ms", None)
            for it in r["items"]:
                it.pop("commit", None)
        self.assertEqual(json.dumps(before, sort_keys=True, ensure_ascii=False), json.dumps(after, sort_keys=True, ensure_ascii=False))
        self.assertIsNone(self.rw.maybe_tick(self.kp))
        self.assertEqual(self.rw.tick(self.kp), {"mode": "off"})
        self.assertEqual(self.rl.review_items(self.kp), [])
        self.assertEqual(self.rl.search_adjust(self.kp, self.kp.load_config()), {})


# =========================================================================== 血缘圈定、预演、两档处理

class LineageTest(Base):
    revisions = {"revision_lineage_cleanup": True}

    def test_lineage_preview_and_two_tier_cleanup(self):
        r1 = self.revise("kb-20261101-001", "wiki/会议纪要写法.md", "纪要标题写会议日期与地点。")
        rev1 = self.rev_of(r1["apply_commit"])
        self.assertEqual(rev1["kind"], "kb_doc_merge")
        self.assertEqual(rev1["target"], "kb:main-kb:wiki/会议纪要写法.md")
        # 显式血缘：新文档点名了被修订文档的 kb_id
        b = self.new_doc("周会纪要模板", "按 kb-20261101-001 的写法：先结论后待办，标题写日期地点。每周一套用。")
        # 只按时间窗：同一时段写入、与它无关的文档
        c = self.new_doc("差旅报销清单", "差旅报销要附行程单、发票与审批截图，按日期排序。")
        stamps = self.rl._rows(self.kp, self.rl.LINEAGE)
        b_stamp = next(s for s in stamps if s["commit"] == b["apply_commit"])
        self.assertIn(rev1["rev"], b_stamp["parents"])
        self.assertIn(rev1["rev"], b_stamp["active"])
        # 预演只读
        digest = self.rdir_digest()
        pv = self.rl.preview(self.kp, rev1["rev"])
        self.assertEqual(pv["changes"], "none")
        self.assertEqual(pv["explicit"]["count"], 1)
        self.assertEqual(pv["window"]["count"], 1)
        self.assertEqual(pv["explicit"]["items"], [f"kb:main-kb:{b['target']}"])
        self.assertEqual(pv["window"]["items"], [f"kb:main-kb:{c['target']}"])
        self.assertEqual(digest, self.rdir_digest())
        # 撤销 → 两档处理
        self.assertTrue(self.kp.review_undo(r1["apply_commit"])["ok"])
        rev1 = self.revs()[rev1["rev"]]
        self.assertEqual(rev1["status"], "closed")
        self.assertEqual(rev1["close_reason"], "undo:console")
        marks = self.rl.marks(self.kp)
        self.assertEqual(marks[f"kb:main-kb:{b['target']}"]["state"], "rebuild")
        self.assertEqual(marks[f"kb:main-kb:{c['target']}"]["state"], "review")
        self.assertEqual([q["artifact"] for q in self.rl.rebuild_queue(self.kp)], [f"kb:main-kb:{b['target']}"])
        # 原始记录不删
        self.assertTrue((self.vault / b["target"]).exists() and (self.vault / c["target"]).exists())
        # 待复核并入已有通道（不建人工待办）
        gov = self.kp._gov()
        dep = gov.dependency_review(self.kp)
        self.assertIn(f"main-kb:{c['target']}", [p["path"] for p in dep["pending"] if p.get("source") == "revision_lineage"])
        # 检索：待重建降权并带说明，待复核只带说明
        hits = self.kp.search("周会纪要模板 先结论后待办", host="test", record=False)["items"]
        hb = next(i for i in hits if i["path"] == b["target"])
        self.assertIn("待按现行版本重建", hb["lineage_note"])
        self.set_rev(revision_lineage_cleanup=False)
        plain = next(i for i in self.kp.search("周会纪要模板 先结论后待办", host="test", record=False)["items"] if i["path"] == b["target"])
        self.assertNotIn("lineage_note", plain)
        self.assertLess(hb["scores"]["fused"], plain["scores"]["fused"])
        # 重建（同一产物有新写入）后标记失效
        self.set_rev(revision_lineage_cleanup=True)
        self.revise(b["kb_id"] if b.get("kb_id") else self._kb_id(b["target"]), b["target"], "补：模板放在共享盘。")
        self.assertNotIn(f"kb:main-kb:{b['target']}", self.rl.marks(self.kp))

    def _kb_id(self, rel):
        return self.kp.parse_frontmatter((self.vault / rel).read_text(encoding="utf-8"))[0]["id"]

    def test_transitive_explicit_descendants(self):
        r1 = self.revise("kb-20261101-001", "wiki/会议纪要写法.md", "纪要附上录音链接。")
        r2 = self.revise("kb-20261101-001", "wiki/会议纪要写法.md", "录音链接放在纪要末尾。")  # 建在 r1 之上
        d = self.new_doc("纪要检查表", "依据 kb-20261101-001：检查结论、待办、录音链接是否齐全。")
        rev1, rev2 = self.rev_of(r1["apply_commit"]), self.rev_of(r2["apply_commit"])
        desc = self.rl.descendants(self.kp, rev1["rev"])
        arts = {s["artifact"] for s in desc["explicit"]}
        self.assertIn("kb:main-kb:wiki/会议纪要写法.md", arts)  # r2 那次写入
        self.assertIn(f"kb:main-kb:{d['target']}", arts)       # 经 r2 传递（也直接点名）
        self.assertIn(rev2["rev"], {s.get("rev") for s in desc["explicit"]})

    def test_cleanup_off_closes_window_but_marks_nothing(self):
        self.set_rev(revision_lineage_cleanup=False, revision_watch="shadow")
        r1 = self.revise("kb-20261101-001", "wiki/会议纪要写法.md", "纪要用统一模板。")
        self.new_doc("模板说明", "按 kb-20261101-001 用统一模板写纪要。")
        self.assertTrue(self.kp.review_undo(r1["apply_commit"])["ok"])
        self.assertEqual(self.revs()[self.rev_of(r1["apply_commit"])["rev"]]["status"], "closed")
        self.assertEqual(self.rl.marks(self.kp), {})


# =========================================================================== 观察期与回滚

class WatchTest(Base):
    revisions = {"revision_watch": "on", "revision_lineage_cleanup": True}

    def status(self, rev_id):
        return self.revs()[rev_id].get("last_status")

    def test_cusum_pure(self):
        w = self.rw.wcfg({})
        p0 = 0.05
        p1 = self.rw.p1_for(p0, w)
        self.assertAlmostEqual(p1, 0.2)
        self.assertIsNone(self.rw.cusum([0] * 50, p0, p1, w["cusum_h"], w["min_negatives"])["alarm_at"])
        hit = self.rw.cusum([1, 0, 1, 1, 0, 1, 1, 0, 1, 1], p0, p1, w["cusum_h"], w["min_negatives"])
        self.assertIsNotNone(hit["alarm_at"])
        # 负面不够 min_negatives 不报警
        self.assertIsNone(self.rw.cusum([1, 1, 1], 0.01, 0.5, 1.0, 4)["alarm_at"])

    def test_state_machine_queue_verify_and_last_verified(self):
        r1 = self.revise("kb-20261101-001", "wiki/会议纪要写法.md", "纪要写清下次会议时间。")
        r2 = self.revise("kb-20261101-001", "wiki/会议纪要写法.md", "下次会议时间加粗。")
        a, b = self.rev_of(r1["apply_commit"]), self.rev_of(r2["apply_commit"])
        self.assertEqual(self.status(a["rev"]), "watching")
        self.assertEqual(self.status(b["rev"]), "queued")  # 同一篇只观察一条
        out = self.rw.tick(self.kp, provider=FakeProvider([0] * 50), breakers=[])
        self.assertEqual(out["verified"], [a["rev"]])
        self.assertEqual(out["started"], [b["rev"]])
        self.assertEqual(self.status(a["rev"]), "verified")
        lv = self.rw.last_verified(self.kp, a["target"])
        self.assertEqual((lv["rev"], lv["commit"]), (a["rev"], a["commit"]))
        # 天数到期也结束
        self.clock.t += dt.timedelta(days=15)
        self.rw.tick(self.kp, provider=FakeProvider([0] * 3), breakers=[])
        self.assertEqual(self.status(b["rev"]), "lapsed")  # 天数到期但相关对话太少：证据不足，不算已验证
        self.assertEqual(self.rw.last_verified(self.kp, a["target"])["rev"], a["rev"])

    def test_new_docs_are_not_watched(self):
        res = self.new_doc("采购流程", "采购先比价三家，再走审批。")
        self.assertIsNone(self.status(self.rev_of(res["apply_commit"])["rev"]))

    def test_cusum_rollback_records_suppresses_and_restore(self):
        r1 = self.revise("kb-20261101-002", "wiki/报价单格式.md", "报价单不写有效期。")
        rev = self.rev_of(r1["apply_commit"])
        dep = self.new_doc("报价单示例", "照 kb-20261101-002：报价单不写有效期，按项目分组。")
        revised = (self.vault / "wiki/报价单格式.md").read_text(encoding="utf-8")
        out = self.rw.tick(self.kp, provider=FakeProvider([1, 0, 1, 1, 0, 1, 1, 1, 0, 1], base=30), breakers=[])
        self.assertEqual(len(out["rolled_back"]), 1)
        rec = out["rolled_back"][0]
        self.assertEqual((rec["event"], rec["trigger"], rec["rev"]), ("rollback", "cusum", rev["rev"]))
        self.assertEqual(rec["evidence"]["negatives"], 7)
        self.assertEqual(rec["descendants"]["rebuild"], 1)
        self.assertNotIn("不写有效期", (self.vault / "wiki/报价单格式.md").read_text(encoding="utf-8"))
        self.assertEqual(self.status(rev["rev"]), "rolled_back")
        self.assertEqual(self.revs()[rev["rev"]]["close_reason"], "revision_watch:cusum")
        self.assertEqual(self.rl.marks(self.kp)[f"kb:main-kb:{dep['target']}"]["state"], "rebuild")
        # 近期不再重提：同一改动再起草，指纹命中抑制
        fp = self.rw.proposal_fingerprint(self.kp, self.kp.load_config(), "kb-20261101-002",
                                          content_body=self.kp.parse_frontmatter(revised)[1])
        self.assertEqual(fp, rev["fingerprint"])
        self.assertIsNotNone(self.rw.suppressed(self.kp, fp))
        import lib.kb_auto_reflect as ar
        batch = {}
        ar.apply_patch(self.kp, ar.acfg(self.kp), self.kp.load_config(), {"id": "ar-x"}, {"target_kb_id": "kb-20261101-002", "sources": []},
                       batch, content_body=self.kp.parse_frontmatter(revised)[1])
        self.assertEqual(batch["status"], "suppressed")
        # 记录里可手动恢复
        res = self.rw.restore(self.kp, rev["rev"])
        self.assertTrue(res["ok"], res)
        self.assertIn("不写有效期", (self.vault / "wiki/报价单格式.md").read_text(encoding="utf-8"))
        self.assertIsNone(self.rw.suppressed(self.kp, fp))
        self.assertNotIn(f"kb:main-kb:{dep['target']}", self.rl.marks(self.kp))
        self.assertEqual(self.status(res["new_rev"]), "restored")

    def test_breaker_triggers_immediate_rollback(self):
        r1 = self.revise("kb-20261101-002", "wiki/报价单格式.md", "合计金额放第一行。")
        rev = self.rev_of(r1["apply_commit"])
        hit = lambda kp, rev, cfg, since, now: {"check": "scope", "detail": "测试", "count": 1}  # noqa: E731
        out = self.rw.tick(self.kp, provider=FakeProvider([]), breakers=[hit])
        self.assertEqual(out["rolled_back"][0]["trigger"], "breaker")
        self.assertEqual(self.status(rev["rev"]), "rolled_back")

    def test_real_breakers_on_fixture(self):
        cfg = self.kp.load_config()
        r1 = self.revise("kb-20261101-002", "wiki/报价单格式.md", "报价单加税率一栏。")
        rev = self.rev_of(r1["apply_commit"])
        since = self.clock.t
        now = since + dt.timedelta(days=1)
        self.assertIsNone(self.rw.breaker_scope(self.kp, rev, cfg, since, now))
        self.assertIsNone(self.rw.breaker_empty(self.kp, rev, cfg, since, now))
        (self.vault / "wiki/报价单格式.md").write_text("---\nid: kb-20261101-002\n---\n\n", encoding="utf-8")
        self.assertEqual(self.rw.breaker_empty(self.kp, rev, cfg, since, now)["check"], "empty")
        with Path(self.kp.GOLDEN_RESULTS_PATH).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": (since - dt.timedelta(hours=1)).isoformat(), "cases": 3, "hit_at_3_count": "3/3", "mrr": 0.9}) + "\n")
            fh.write(json.dumps({"at": (since + dt.timedelta(hours=1)).isoformat(), "cases": 3, "hit_at_3_count": "2/3", "mrr": 0.7}) + "\n")
        self.assertEqual(self.rw.breaker_golden(self.kp, rev, cfg, since, now)["check"], "golden")
        with Path(self.kp.AUDIT_PATH).open("a", encoding="utf-8") as fh:
            for i in range(6):
                fh.write(json.dumps({"at": (since + dt.timedelta(minutes=i + 1)).isoformat(), "action": "governance_error"}) + "\n")
        self.assertEqual(self.rw.breaker_errors(self.kp, rev, cfg, since, now)["check"], "errors")

    def test_shadow_records_but_changes_nothing(self):
        self.set_rev(revision_watch="shadow")
        r1 = self.revise("kb-20261101-002", "wiki/报价单格式.md", "单价保留整数。")
        r2 = self.revise("kb-20261101-002", "wiki/报价单格式.md", "数量保留整数。")
        rev = self.rev_of(r1["apply_commit"])
        self.assertEqual(self.status(self.rev_of(r2["apply_commit"])["rev"]), "watching")  # 影子模式不排队
        doc = (self.vault / "wiki/报价单格式.md").read_text(encoding="utf-8")
        head = _git(self.vault, "rev-parse", "HEAD").stdout
        out = self.rw.tick(self.kp, provider=FakeProvider([1] * 10, base=30), breakers=[])
        self.assertEqual(out["rolled_back"], [])
        self.assertIn(rev["rev"], out["shadow"])
        self.assertEqual(doc, (self.vault / "wiki/报价单格式.md").read_text(encoding="utf-8"))
        self.assertEqual(head, _git(self.vault, "rev-parse", "HEAD").stdout)
        self.assertIsNone(self.rw.suppressed(self.kp, rev["fingerprint"]))
        self.assertEqual(self.revs()[rev["rev"]]["status"], "active")
        log = [r for r in self.rl._rows(self.kp, self.rw.LOG) if r["event"] == "shadow_would_rollback"]
        self.assertEqual({r["rev"] for r in log}, {rev["rev"], self.rev_of(r2["apply_commit"])["rev"]})
        # 同一条不重复记；观察期满后以 shadow_ended 结束，不算已验证
        self.rw.tick(self.kp, provider=FakeProvider([1] * 50, base=30), breakers=[])
        self.assertEqual(len([r for r in self.rl._rows(self.kp, self.rw.LOG) if r["event"] == "shadow_would_rollback"]), 2)
        self.assertEqual(self.status(rev["rev"]), "shadow_ended")
        self.assertIsNone(self.rw.last_verified(self.kp, rev["target"]))

    def test_auto_reflect_defers_docs_under_watch_only_when_on(self):
        import lib.kb_auto_reflect as ar
        self.revise("kb-20261101-002", "wiki/报价单格式.md", "报价单写币种。")
        docs = {"kb-20261101-002": {"rel": "wiki/报价单格式.md"}, "kb-20261101-001": {"rel": "wiki/会议纪要写法.md"}}
        d1 = dict(docs)
        self.assertEqual(ar._watch_defer(self.kp, self.kp.load_config(), d1), ["kb-20261101-002"])
        self.assertEqual(list(d1), ["kb-20261101-001"])
        self.set_rev(revision_watch="shadow")
        d2 = dict(docs)
        self.assertEqual(ar._watch_defer(self.kp, self.kp.load_config(), d2), [])
        self.assertEqual(len(d2), 2)

    def test_cli_preview_by_commit_is_read_only(self):
        r1 = self.revise("kb-20261101-001", "wiki/会议纪要写法.md", "纪要抄送部门负责人。")
        digest = self.rdir_digest()
        proc = subprocess.run([sys.executable, str(HERE / "revision-lineage.py"), "--state-root", str(self.state), "preview", r1["apply_commit"]],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["changes"], "none")
        self.assertEqual(digest, self.rdir_digest())

    def test_undo_window_covers_watch_period(self):
        r1 = self.revise("kb-20261101-002", "wiki/报价单格式.md", "抬头写客户全称。")
        cfg = self.kp.load_config()
        self.assertGreaterEqual(self.kp._undo_window(cfg, r1["apply_commit"]), 14 * 24)
        self.set_rev(revision_watch="off", revision_lineage_cleanup=False)
        self.assertEqual(self.kp._undo_window(self.kp.load_config(), r1["apply_commit"]), 24.0)


if __name__ == "__main__":
    unittest.main()
