"""知识库治理层（lib/kb_governance.py，PRD 工作流 I）：路由与合并账本、提案自查、依赖与漂移、零结果分流、
使用信号、复核节奏、矛盾扫描、质量度量。全部用虚构的临时库。"""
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

LONG_A = ("经验库做回归测试时，每次改动规则之后都要把黄金题重跑一遍，命中率不能下降，下降就回退这次改动，"
          "并且把回退原因写进台账，方便之后复盘判断是规则写错还是题目写错。")


def _git(root, *args, date=None):
    env = {**os.environ}
    if date:
        env.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
    return subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(root), *args], capture_output=True, text=True, check=True, env=env)


def _doc(kb_id, title, body, status="active", extra=""):
    return f"---\nid: {kb_id}\ntype: concept\nstatus: {status}\nsources: []\n{extra}---\n# {title}\n\n{body}\n"


class GovernanceBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.state, self.vault = base / "state", base / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        (self.vault / "inbox/rejected").mkdir(parents=True)
        (self.vault / "wiki/回归测试.md").write_text(_doc("kb-20261201-001", "回归测试", LONG_A), encoding="utf-8")
        (self.vault / "wiki/讲课方法.md").write_text(_doc("kb-20261201-002", "讲课方法", "先讲直观结论再讲因果链，最后给判断标尺，不要一上来堆术语。" * 3), encoding="utf-8")
        _git(self.vault, "init", "-q")
        _git(self.vault, "config", "user.email", "t@example.invalid")
        _git(self.vault, "config", "user.name", "t")
        _git(self.vault, "add", "-A")
        _git(self.vault, "commit", "-qm", "init", date="2026-11-01T10:00:00+0000")
        os.environ["EVOLVING_PROFILE_STATE_ROOT"] = str(self.state)
        import lib.knowledge_plane as kp
        self.kp = importlib.reload(kp)
        import lib.kb_governance as gov
        self.gov = importlib.reload(gov)
        cfg = self.kp.load_config()
        cfg["mounts"] = [{"id": "tv", "name": "tv", "path": str(self.vault), "role": "primary", "enabled": True,
                          "include": ["**/*.md"], "exclude": [], "readonly_dirs": ["raw/"], "health_cmd": ""}]
        cfg["retrieval"]["vector_enabled"] = False
        self.assertTrue(self.kp.config_set(cfg)["ok"])
        self.kp.index_build(full=True, vectors=False)

    def tearDown(self):
        os.environ.pop("EVOLVING_PROFILE_STATE_ROOT", None)
        self.tmp.cleanup()

    def switch(self, **kw):
        cfg = self.kp.load_config()
        cfg["governance"] = {**(cfg.get("governance") or {}), **kw}
        self.assertTrue(self.kp.config_set(cfg)["ok"])

    def commit_file(self, rel, text, date):
        (self.vault / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.vault / rel).write_text(text, encoding="utf-8")
        _git(self.vault, "add", "-A")
        _git(self.vault, "commit", "-qm", f"edit {rel}", date=date)


class DedupeTest(GovernanceBase):
    def test_off_by_default_keeps_old_behavior(self):
        res = self.kp.propose("重复提案", LONG_A, host="claude")
        self.assertTrue(res["ok"], res)
        self.assertNotIn("route", res)

    def test_pure_duplicate_is_auto_rejected_with_pointer(self):
        self.switch(dedupe_enabled=True)
        res = self.kp.propose("重复提案", LONG_A, host="claude")
        self.assertFalse(res["ok"])
        self.assertTrue(res["auto_rejected"])
        self.assertEqual(res["duplicate_of"], "tv:wiki/回归测试.md")
        self.assertIn("回归测试.md", res["reason"])
        self.assertFalse(list((self.vault / "inbox").glob("claude-*.md")))
        logged = self.kp._read_jsonl(self.kp.KP_ROOT / "proposal-checks.jsonl")
        self.assertEqual(logged[-1]["duplicate_of"], "tv:wiki/回归测试.md")
        self.assertTrue(any(r.get("action") == "propose_auto_rejected" for r in self.kp._read_jsonl(self.kp.AUDIT_PATH)))

    def test_new_content_and_short_text_pass(self):
        self.switch(dedupe_enabled=True)
        self.assertTrue(self.kp.propose("全新内容", "完全不同的话题：咖啡豆的烘焙曲线与产地风味对照，浅烘更酸，深烘更苦，需要记录水温与时间。", host="claude")["ok"])
        self.assertTrue(self.kp.propose("短", "很短", host="claude")["ok"])

    def test_empty_revision_of_target_is_rejected_but_real_revision_passes(self):
        self.switch(dedupe_enabled=True)
        same = self.kp.propose("改一下", LONG_A, host="claude", target_kb_id="kb-20261201-001")
        self.assertFalse(same["ok"])
        real = self.kp.propose("改一下", LONG_A + "补充：下降超过两个百分点时还要通知另一个宿主一起复核。", host="claude", target_kb_id="kb-20261201-001")
        self.assertTrue(real["ok"], real)


def _big_body(n=40):
    """虚构的大文档：每句都不同，避免模板句互相覆盖。"""
    topics = ["咖啡烘焙", "茶叶发酵", "面团醒发", "酸奶培养", "泡菜腌制", "葡萄酒陈酿", "奶酪熟成", "酱油晒制"]
    return "\n".join(f"## 小节{i}\n{topics[i % 8]}第{i}批记录：温度{20 + i}度、湿度{40 + i}%、时长{3 + i}小时，结论是{chr(0x4e00 + i * 7)}{chr(0x4e00 + i * 13)}类型。" for i in range(n))


class DedupeAddedFragmentTest(GovernanceBase):
    """融合分支按"新增片段"判定：大文档追加几百字不能被误判成空修订；真重复仍被驳回并指出重复于哪篇哪节。"""

    def setUp(self):
        super().setUp()
        self.big = "# 大文档\n\n" + _big_body()  # 与 _doc() 写出的正文一致（含标题行）
        (self.vault / "wiki/大文档.md").write_text(f"---\nid: kb-20261201-010\ntype: concept\nstatus: active\nsources: []\n---\n{self.big}\n", encoding="utf-8")
        (self.vault / "wiki/另一篇.md").write_text(_doc("kb-20261201-011", "另一篇", "## 对照\n烘焙炉的预热必须在豆子入锅前十五分钟完成，否则第一锅温度曲线失真。\n预热完成后要用探针复测炉膛四角温差。"), encoding="utf-8")
        self.kp.index_build(full=True, vectors=False)
        self.switch(dedupe_enabled=True)
        self.docs = self.gov.load_docs(self.kp)

    def check(self, body, target="kb-20261201-010"):
        return self.gov.dedupe_check(self.kp, "t", body, target_kb_id=target, docs=self.docs)

    def test_large_document_with_appended_text_is_not_empty_revision(self):
        appended = "\n".join(f"追加第{i}条：全新的虚构发现，涉及{chr(0x5000 + i * 11)}{chr(0x5100 + i * 5)}装置在第{i}轮试验中的读数与偏差说明。" for i in range(8))
        self.assertIsNone(self.check(self.big + "\n" + appended))

    def test_single_new_sentence_in_big_document_passes(self):
        self.assertIsNone(self.check(self.big + "\n补充：新引入的虚构鳞茎干燥工序必须单独记录湿度曲线。"))

    def test_deletion_only_revision_passes(self):
        self.assertIsNone(self.check("\n".join(self.big.splitlines()[:-6])))

    def test_partial_duplicate_with_one_new_sentence_passes(self):
        body = self.big + "\n预热完成后要用探针复测炉膛四角温差。\n另外新增一条完全没出现过的虚构结论：腌缸封口蜡需要每周检查一次。"
        self.assertIsNone(self.check(body))

    def test_ten_true_duplicates_are_rejected(self):
        lines = self.big.splitlines()
        dup_other = "预热完成后要用探针复测炉膛四角温差。\n烘焙炉的预热必须在豆子入锅前十五分钟完成，否则第一锅温度曲线失真。"
        cases = {
            "merge-identical": self.big,
            "merge-whitespace-only": self.big.replace("\n", "\n\n"),
            "merge-punct-only": self.big.replace("，", ", ").replace("：", ": "),
            "merge-reordered": "\n".join(reversed(lines)),
            "merge-added-line-already-in-doc": self.big + "\n" + lines[3],
            "merge-added-from-other-doc": self.big + "\n" + dup_other,
            "merge-added-from-other-doc-edited": self.big + "\n" + dup_other.replace("必须", "务必"),
            "merge-added-repeated-twice": self.big + "\n" + lines[5] + "\n" + lines[9],
        }
        for name, body in cases.items():
            with self.subTest(name):
                v = self.check(body)
                self.assertIsNotNone(v, name)
                self.assertTrue(v["reason"])
        # 新文档整段照抄（含轻微改字）与抄一个片段
        for name, body in {"new-copy": self.big, "new-copy-edited": self.big.replace("度", "℃", 3)}.items():
            with self.subTest(name):
                v = self.gov.dedupe_check(self.kp, "t", body, docs=self.docs)
                self.assertIsNotNone(v, name)
                self.assertEqual(v["duplicate_of"], "tv:wiki/大文档.md")

    def test_rejection_points_at_document_and_section(self):
        v = self.check(self.big + "\n预热完成后要用探针复测炉膛四角温差。\n烘焙炉的预热必须在豆子入锅前十五分钟完成，否则第一锅温度曲线失真。")
        self.assertEqual(v["duplicate_of"], "tv:wiki/另一篇.md")
        self.assertEqual(v["matches"][0]["section"], "对照")
        self.assertIn("另一篇.md", v["reason"])
        self.assertIn("对照", v["reason"])

    def test_propose_integration_uses_new_logic(self):
        dup = self.kp.propose("空改", self.big, host="claude", target_kb_id="kb-20261201-010")
        self.assertFalse(dup["ok"])
        self.assertTrue(dup["auto_rejected"])
        ok = self.kp.propose("追加", self.big + "\n追加一条完全没出现过的虚构规则：晾晒架每月翻转一次以免变形。", host="claude", target_kb_id="kb-20261201-010")
        self.assertTrue(ok["ok"], ok)

    def test_citation_only_additions_are_not_duplicates(self):
        line = "\n- 报告原文见 [[raw/2026-12-20_某份调研原文]]，结论以原文为准。"
        first = self.kp.propose("补出处一", self.big + line, host="claude", target_kb_id="kb-20261201-010")
        self.assertTrue(first["ok"], first)
        again = self.kp.propose("只补来源", self.big + line, host="claude", target_kb_id="kb-20261201-010", sources=["https://example.com/a"])
        self.assertTrue(again["ok"], again)
        same = self.kp.propose("来源也没变", self.big + line, host="claude", target_kb_id="kb-20261201-010", sources=["https://example.com/a"])
        self.assertFalse(same["ok"])


class RouteTest(GovernanceBase):
    def test_off_by_default_no_ledger(self):
        res = self.kp.propose("新文档", "咖啡豆的烘焙曲线与产地风味对照，浅烘更酸，深烘更苦，需要记录水温与时间长度。", host="claude")
        self.assertTrue(res["applied"], res)
        self.assertFalse((self.kp.KP_ROOT / "merge-ledger.jsonl").exists())
        with self.assertRaises(ValueError):
            self.kp.propose("取代", "完全不同的新内容，用来取代旧文档，写足够多的字让它过长度检查。", host="claude", supersedes="kb-20261201-001")

    def test_four_branches(self):
        self.switch(route_enabled=True)
        route = lambda **kw: self.gov.route_proposal(self.kp, kw.get("title", "t"), kw["body"], kw.get("target"), kw.get("sup"))  # noqa: E731
        self.assertEqual(route(body="咖啡豆的烘焙曲线与产地风味对照，浅烘更酸，深烘更苦")["decision"], "new")
        self.assertEqual(route(body=LONG_A + "再补一句关于台账的话。", title="回归测试做法")["decision"], "parallel")
        self.assertEqual(route(body="x", target="kb-20261201-001")["decision"], "merge")
        self.assertEqual(route(body="x", sup="kb-20261201-001")["decision"], "supersede")
        with self.assertRaises(ValueError):
            route(body="x", sup="kb-9999")
        with self.assertRaises(ValueError):
            route(body="x", sup="kb-20261201-001", target="kb-20261201-002")

    def test_supersede_marks_old_adds_alias_and_undoes_in_one_step(self):
        self.switch(route_enabled=True)
        res = self.kp.propose("回归测试新规范", "新规范：回归测试改为每周自动跑一次，命中率下降超过两个百分点就告警并暂停合并，替代以前每次改动手动重跑的做法。",
                              host="claude", supersedes="kb-20261201-001")
        self.assertTrue(res["applied"], res)
        self.assertEqual(res["route"]["decision"], "supersede")
        old = (self.vault / "wiki/回归测试.md").read_text(encoding="utf-8")
        self.assertIn("status: superseded", old)
        self.assertIn(f"superseded_by: {self.kp.read(path=res['target'])['kb_id']}", old)
        led = self.gov.merge_ledger(self.kp)
        self.assertEqual(led["counts"]["supersede"], 1)
        entry = led["items"][-1]
        self.assertEqual(len(entry["commits"]), 2)
        self.assertEqual(entry["aliases"][0]["alias"], "回归测试")
        self.assertIn("回归测试", next(a for a in self.kp.load_config()["aliases"])["aliases"])
        undo = self.kp.dispatch("governance", {"what": "merge_undo", "id": entry["id"]})
        self.assertTrue(undo["ok"], undo)
        self.assertIn("status: active", (self.vault / "wiki/回归测试.md").read_text(encoding="utf-8"))
        self.assertFalse((self.vault / res["target"]).exists())
        self.assertEqual(self.kp.load_config()["aliases"], [])
        self.assertTrue(self.gov.merge_ledger(self.kp)["items"][-1]["undone"])
        with self.assertRaises(ValueError):
            self.gov.merge_undo(self.kp, entry["id"])
        # 撤销之后提案文件回到 inbox 但被标为已撤销，不会被再次自动生效
        self.assertEqual(self.kp.inbox_autoapply()["applied"], [])

    def test_merge_adds_title_alias_and_undoes(self):
        self.switch(route_enabled=True)
        body = LONG_A + "补充：下降超过两个百分点时还要通知另一个宿主一起复核。"
        res = self.kp.propose("黄金题回归流程", body, host="claude", target_kb_id="kb-20261201-001")
        self.assertTrue(res["applied"], res)
        entry = self.gov.merge_ledger(self.kp)["items"][-1]
        self.assertEqual(entry["decision"], "merge")
        self.assertEqual(entry["aliases"][0]["alias"], "黄金题回归流程")
        self.assertTrue(self.gov.merge_undo(self.kp, entry["id"])["ok"])
        self.assertNotIn("另一个宿主", (self.vault / "wiki/回归测试.md").read_text(encoding="utf-8"))

    def test_parallel_records_related_link(self):
        self.switch(route_enabled=True)
        res = self.kp.propose("回归测试做法补记", LONG_A + "另外还要记录每次重跑耗时。", host="claude")
        self.assertEqual(res["route"]["decision"], "parallel")
        new = (self.vault / res["target"]).read_text(encoding="utf-8")
        self.assertIn("kb-20261201-001", new)
        self.assertIn("related:", new)


class CheckersTest(GovernanceBase):
    def test_dependency_cascade_and_ack(self):
        self.commit_file("wiki/下游.md", _doc("kb-20261201-010", "下游", "依赖上游的说法。", extra="depends:\n  - kb-20261201-011\n"), "2026-11-02T10:00:00+0000")
        self.commit_file("wiki/上游.md", _doc("kb-20261201-011", "上游", "上游的说法。", extra="depends: kb-20261201-012\n"), "2026-11-02T10:00:00+0000")
        self.commit_file("wiki/根.md", _doc("kb-20261201-012", "根", "根的说法。"), "2026-11-02T10:00:00+0000")
        self.assertEqual(self.gov.dependency_review(self.kp)["pending"], [])
        self.commit_file("wiki/根.md", _doc("kb-20261201-012", "根", "根的说法改了。"), "2026-11-05T10:00:00+0000")
        pend = {p["path"]: p for p in self.gov.dependency_review(self.kp)["pending"]}
        self.assertEqual(set(pend), {"tv:wiki/上游.md", "tv:wiki/下游.md"})
        self.assertTrue(pend["tv:wiki/上游.md"]["direct"])
        self.assertFalse(pend["tv:wiki/下游.md"]["direct"])
        self.gov.review_ack(self.kp, "tv", "wiki/上游.md")
        self.assertEqual([p["path"] for p in self.gov.dependency_review(self.kp)["pending"]], ["tv:wiki/下游.md"])

    def test_dependency_declared_in_config_for_readonly_docs(self):
        cfg = self.kp.load_config()
        cfg["dependencies"] = [{"mount": "tv", "path": "wiki/讲课方法.md", "depends": ["kb-20261201-001"]}]
        self.kp._save_config(cfg)
        self.commit_file("wiki/回归测试.md", _doc("kb-20261201-001", "回归测试", LONG_A + "改了。"), "2026-11-09T10:00:00+0000")
        self.assertEqual([p["path"] for p in self.gov.dependency_review(self.kp)["pending"]], ["tv:wiki/讲课方法.md"])

    def test_drift_reports_present_tense_use_of_retired_doc(self):
        self.commit_file("wiki/旧规范.md", _doc("kb-20261201-020", "旧规范", "旧的做法。", status="superseded", extra="superseded_by: kb-20261201-001\n"), "2026-11-02T10:00:00+0000")
        self.commit_file("wiki/现行.md", _doc("kb-20261201-021", "现行",
                         "做题时按 kb-20261201-020 的流程执行。\n历史上 kb-20261201-020 曾经被用过，已被取代。\n## kb-20261201-020\n"), "2026-11-03T10:00:00+0000")
        items = self.gov.drift_check(self.kp)["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["path"], "tv:wiki/现行.md")
        self.assertEqual(items[0]["line_no"], 9)
        self.assertIn("流程执行", items[0]["text"])
        self.assertIn("kb-20261201-001", items[0]["line"])

    def test_checkers_do_not_modify_the_vault(self):
        before = _git(self.vault, "status", "--porcelain").stdout
        head = _git(self.vault, "rev-parse", "HEAD").stdout
        self.gov.full_report(self.kp)
        self.assertEqual(_git(self.vault, "status", "--porcelain").stdout, before)
        self.assertEqual(_git(self.vault, "rev-parse", "HEAD").stdout, head)

    def test_cadence_orders_by_overdue_ratio_and_reads_only_break_ties(self):
        self.commit_file("wiki/易变.md", _doc("kb-20261201-030", "易变", "易变内容。", extra="volatility: high\n"), "2026-11-01T10:00:00+0000")
        self.commit_file("wiki/稳定.md", _doc("kb-20261201-031", "稳定", "稳定内容。", extra="volatility: timeless\n"), "2026-11-01T10:00:00+0000")
        import calendar
        now = calendar.timegm((2026, 11, 20, 0, 0, 0))
        top = self.gov.review_cadence(self.kp, top=20, now=now)["top"]
        self.assertEqual(top[0]["path"], "tv:wiki/易变.md")
        self.assertEqual(top[0]["level"], "high")
        self.assertTrue(next(t for t in top if t["path"] == "tv:wiki/稳定.md")["overdue_ratio"] < 0.1)


class SignalsTest(GovernanceBase):
    def rows(self, specs):
        out = []
        for i, (kind, extra) in enumerate(specs):
            out.append({"at": f"{self.kp._now()[:11]}{10 + i:02d}:00:00+00:00", "kind": kind, **extra})
        return out

    def test_zero_triage_three_buckets(self):
        rows = self.rows([
            ("search", {"action": "kb_search", "host": "claude", "query": "口语问法A", "zero": True, "returned": 0}),
            ("read", {"action": "kb_read", "host": "claude", "mount": "tv", "path": "wiki/回归测试.md"}),
            ("search", {"action": "kb_search", "host": "codex", "query": "库里没有的话题", "zero": True, "returned": 0}),
            ("search", {"action": "kb_search", "host": "antigravity", "query": "离题的问法", "zero": False, "low_conf": True, "vec_top": 0.2, "returned": 3, "top": ["tv:wiki/x.md"]}),
            ("search", {"action": "kb_search", "host": "test", "query": "测试宿主不算", "zero": True, "returned": 0}),
        ])
        for r in rows:
            r["at"] = self.kp._now()  # 同一天内，顺序由列表决定
        # 时间需严格递增：用毫秒差之外的秒数构造
        import datetime as dt
        base = dt.datetime.now().astimezone() - dt.timedelta(minutes=30)
        for i, r in enumerate(rows):
            r["at"] = (base + dt.timedelta(seconds=i * 10)).isoformat(timespec="seconds")
        z = self.gov.zero_triage(self.kp, 7, rows=rows)
        self.assertEqual(z["counts"], {"missing_alias": 1, "missing_content": 1, "soft_zero": 1})
        self.assertEqual(z["missing_alias"][0]["suggest_alias"], {"mount": "tv", "path": "wiki/回归测试.md", "alias": "口语问法A"})
        self.assertEqual(z["missing_content"][0]["suggest_entry"]["title"], "库里没有的话题")
        self.assertEqual(z["soft_zero"][0]["vec_top"], 0.2)

    def test_requery_rescue_counts_as_missing_alias(self):
        import datetime as dt
        base = dt.datetime.now().astimezone() - dt.timedelta(minutes=10)
        mk = lambda i, **kw: {"at": (base + dt.timedelta(seconds=i * 20)).isoformat(timespec="seconds"), "kind": "search", "action": "kb_search", "host": "claude", **kw}  # noqa: E731
        rows = [mk(0, query="聊久了忘事怎么办", zero=True, returned=0),
                mk(1, query="聊久了 模型忘事 上下文", zero=False, returned=2, top=["tv:wiki/回归测试.md"])]
        z = self.gov.zero_triage(self.kp, 7, rows=rows)
        self.assertEqual(z["counts"]["missing_alias"], 1)
        self.assertEqual(z["missing_alias"][0]["how"], "requery")

    def test_doc_signals_reads_and_corrections(self):
        res = self.kp.propose("新文档", "咖啡豆的烘焙曲线与产地风味对照，浅烘更酸，深烘更苦，需要记录水温与时间长度。", host="claude")
        kb_id = self.kp.read(path=res["target"])["kb_id"]
        self.kp.read(kb_id=kb_id, host="codex")
        self.kp.read(kb_id=kb_id, host="claude")
        notes = [{"kind": "correction", "rules": [kb_id]}, {"kind": "praise", "rules": [kb_id]}]
        sig = self.gov.doc_signals(self.kp, 30, notes=notes)
        item = next(i for i in sig["items"] if i["kb_id"] == kb_id)
        self.assertEqual(item["reads"], 2)
        self.assertEqual(sorted(item["hosts"]), ["claude", "codex"])
        self.assertEqual(item["corrections"], 1)
        self.assertEqual(sig["totals"]["corrected"], 1)
        # 复盘和台账里能看到
        self.assertIsNotNone(self.kp.rule_ledger()["doc_usage"])
        self.assertIsNotNone(self.kp.meta_review(7)["doc_usage"])
        self.assertIn("counts", self.kp.meta_review(7)["zero_triage"])

    def test_signals_switch_off_hides_from_reflection(self):
        self.switch(signals_enabled=False, reports_enabled=False)
        self.assertIsNone(self.kp.meta_review(7)["doc_usage"])
        self.assertIsNone(self.kp.meta_review(7)["zero_triage"])

    def test_status_carries_governance_switches_without_scanning(self):
        g = self.kp.status()["governance"]
        self.assertTrue(g["available"])
        self.assertFalse(g["switches"]["route_enabled"])
        self.assertTrue(g["switches"]["reports_enabled"])

    def test_method_quality_has_five_metrics(self):
        mq = self.gov.method_quality(self.kp, 90)
        for k in ("delta_with_vs_without", "cross_project_reuse", "no_collateral_damage", "rule_density", "traceability"):
            self.assertIn(k, mq)
            self.assertIn("basis", mq[k])
        self.assertIsNone(mq["delta_with_vs_without"]["value"])  # 没有配对回放数据时不编数


class ContradictionTest(GovernanceBase):
    def setUp(self):
        super().setUp()
        for i in range(3):
            (self.vault / f"wiki/重叠{i}.md").write_text(_doc(f"kb-20261201-04{i}", f"重叠{i}", LONG_A + f"变体{i}。"), encoding="utf-8")
        _git(self.vault, "add", "-A")
        _git(self.vault, "commit", "-qm", "more")

    def test_dry_run_lists_pairs_and_never_calls_judge(self):
        called = []
        out = self.gov.contradiction_scan(self.kp, "full", judge=lambda p: called.append(p) or {})
        self.assertTrue(out["dry_run"])
        self.assertEqual(called, [])
        self.assertGreaterEqual(out["candidates"], 3)

    def test_run_records_conflicts_respects_cap_and_stops_on_error(self):
        self.switch(contradiction_max_calls=2)
        verdicts = [{"conflict": True, "claim_a": "每次重跑", "claim_b": "每周重跑", "reason": "频率不同"}, {"conflict": False}]
        out = self.gov.contradiction_scan(self.kp, "full", judge=lambda p: verdicts.pop(0), dry_run=False)
        self.assertEqual(out["calls"], 2)
        self.assertEqual(len(out["conflicts"]), 1)
        self.assertGreaterEqual(out["deferred"], 1)
        self.assertEqual(len(self.kp._read_jsonl(self.kp.KP_ROOT / "contradictions.jsonl")), 1)

        def boom(prompt):
            raise RuntimeError("budget_paused")
        err = self.gov.contradiction_scan(self.kp, "full", judge=boom, dry_run=False)
        self.assertEqual(err["calls"], 0)
        self.assertIn("budget_paused", err["error"])

    def test_incremental_only_pairs_with_target_doc(self):
        out = self.gov.contradiction_scan(self.kp, "incremental", doc_key="tv:wiki/重叠0.md")
        self.assertTrue(out["pairs"])
        self.assertTrue(all("tv:wiki/重叠0.md" in (p["a"], p["b"]) for p in out["pairs"]))

    def test_incremental_hook_is_off_by_default_and_default_judge_needs_config(self):
        self.assertIsNone(self.gov.incremental_hook(self.kp, "wiki/重叠0.md", "tv"))
        judge = self.gov.default_judge(self.kp, self.kp.load_config())
        with self.assertRaises(ValueError):
            judge("p")

    def test_model_goes_through_budget_entry_only(self):
        src = (HERE / "lib/kb_governance.py").read_text(encoding="utf-8")
        self.assertIn("priority=\"background\"", src)
        self.assertNotIn("urlopen(", src)


if __name__ == "__main__":
    unittest.main()
