"""Knowledge plane: isolation, Chinese retrieval, review flow and host policy."""
import importlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def _git(root, *args):
    return subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(root), *args], capture_output=True, text=True, check=True)


class KnowledgePlaneTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.state = base / "state"
        self.vault = base / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        (self.vault / "inbox/rejected").mkdir(parents=True)
        (self.vault / ".obsidian").mkdir()
        (self.vault / ".obsidian/workspace.md").write_text("防退化 不应被检索", encoding="utf-8")
        (self.vault / "wiki/防退化通则.md").write_text(
            "---\nid: kb-20261213-001\ntype: rule\nstatus: active\nsources:\n  - raw/x.md\n---\n# 防退化通则\n\n经验库退化的四大陷阱与回归测试。\n",
            encoding="utf-8")
        (self.vault / "wiki/讲课方法.md").write_text(
            "---\nid: kb-20261213-002\ntype: method\nstatus: active\nsources: []\n---\n# 讲课方法\n\n先讲直观结论再讲因果链，引用 kb-20261213-001 与 kb-20261213-999。\n",
            encoding="utf-8")
        _git(self.vault, "init", "-q")
        _git(self.vault, "config", "user.email", "t@example.invalid")
        _git(self.vault, "config", "user.name", "t")
        _git(self.vault, "add", "-A")
        _git(self.vault, "commit", "-qm", "init")
        os.environ["EVOLVING_PROFILE_STATE_ROOT"] = str(self.state)
        import lib.knowledge_plane as kp
        self.kp = importlib.reload(kp)
        cfg = self.kp.load_config()
        cfg["mounts"] = [{"id": "tv", "name": "tv", "path": str(self.vault), "role": "primary", "enabled": True,
                          "include": ["**/*.md"], "exclude": [], "readonly_dirs": ["raw/"], "health_cmd": ""}]
        cfg["retrieval"]["vector_enabled"] = False
        cfg["write"]["auto_accept"] = False  # 老用例测的是手动审核流程；自动生效有专门用例
        self.assertTrue(self.kp.config_set(cfg)["ok"])
        self.kp.index_build(full=True, vectors=False)

    def tearDown(self):
        os.environ.pop("EVOLVING_PROFILE_STATE_ROOT", None)
        self.tmp.cleanup()

    def test_chinese_sentence_matches_without_spaces(self):
        res = self.kp.search("经验库为什么会退化", mode="lexical", host="test")
        self.assertEqual(res["items"][0]["path"], "wiki/防退化通则.md")
        self.assertEqual(res["items"][0]["plane"], "knowledge")
        self.assertTrue(res["items"][0]["commit"])

    def test_hidden_directories_are_never_indexed(self):
        res = self.kp.search("不应被检索", mode="lexical", host="test")
        self.assertFalse(any(".obsidian" in i["path"] for i in res["items"]))

    def test_read_by_kb_id_and_links(self):
        doc = self.kp.read(kb_id="kb-20261213-001")
        self.assertEqual(doc["path"], "wiki/防退化通则.md")
        links = self.kp.links()
        self.assertIn({"from": "tv:wiki/讲课方法.md", "kb_id": "kb-20261213-999"}, links["dangling_refs"])

    def test_propose_accept_and_undo_are_git_commits(self):
        res = self.kp.propose("新规则", "这是一条足够长的新规则正文。", host="claude")
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["path"].startswith("inbox/claude-"))
        acc = self.kp.review_accept(res["path"])
        self.assertTrue(acc["ok"], acc)
        self.assertTrue((self.vault / acc["target"]).exists())
        self.assertRegex(acc["kb_id"], r"^kb-\d{8}-\d{3}$")
        undo = self.kp.review_undo(acc["commit"])
        self.assertTrue(undo["ok"], undo)
        self.assertFalse((self.vault / acc["target"]).exists())

    def test_reject_requires_reason_and_moves_to_rejected(self):
        res = self.kp.propose("另一条", "这是另一条足够长的正文。", host="codex")
        self.assertEqual(self.kp.dispatch("review_reject", {"path": res["path"], "reason": ""})["error"], "reject_reason_required")
        rej = self.kp.review_reject(res["path"], "与现有规则重复")
        self.assertTrue(rej["ok"], rej)
        listed = self.kp.review_list()["rejected"]
        self.assertEqual(listed[0]["reason"], "与现有规则重复")

    def test_propose_refuses_secrets_and_unknown_hosts(self):
        self.assertIn("secret", self.kp.dispatch("propose", {"title": "x", "body": "key sk-" + "a" * 30, "host": "claude"})["error"])
        self.assertIn("host_not_allowed", self.kp.dispatch("propose", {"title": "x", "body": "正文足够长足够长", "host": "stranger"})["error"])

    def test_config_validation(self):
        bad = self.kp.config_set({"mounts": [{"id": "A B", "path": "", "role": "x"}]})
        self.assertFalse(bad["ok"])
        self.assertGreaterEqual(len(bad["errors"]), 3)

    def test_usage_weights_dedupes_chunks_and_excludes_console(self):
        self.kp.search("经验库退化 回归测试", mode="lexical", host="claude")
        self.kp.search("经验库退化 回归测试", mode="lexical", host="console")
        self.kp.read(kb_id="kb-20261213-001", host="codex")
        u = self.kp.usage(days=30)
        self.assertEqual(u["excluded_hosts"], ["console", "test"])
        top = u["items"][0]
        self.assertEqual(top["path"], "wiki/防退化通则.md")
        self.assertEqual((top["hits"], top["top1"], top["reads"]), (1, 1, 1))
        self.assertEqual(top["score"], 1 + 1 + 3)
        self.assertEqual(sum(top["weekly"]), top["score"])
        self.assertIn("wiki/讲课方法.md", [c["path"] for c in u["cold"]["tv"]])

    def test_prompt_activity_binds_by_check_id_and_keeps_window_separate(self):
        self.kp.search("讲课方法", mode="lexical", host="claude", check_id="chk-1")
        self.kp.search("讲课方法", mode="lexical", host="codex")
        act = self.kp.prompt_activity(check_id="chk-1", at="2000-01-01T00:00:00+00:00", minutes=10**8)
        self.assertEqual([r["host"] for r in act["bound"]], ["claude"])
        self.assertEqual([r["host"] for r in act["window"]], ["codex"])
        self.assertEqual(act["mounts"][0]["path"], str(self.vault))

    def test_search_picks_up_edits_without_manual_rebuild_and_throttles(self):
        self.kp.search("讲课方法", mode="lexical", host="claude")  # 第一次检索会做一次新鲜度检查
        f = self.vault / "wiki/讲课方法.md"
        f.write_text(f.read_text(encoding="utf-8") + "\n新增要点：苏格拉底式追问。\n", encoding="utf-8")
        conn = self.kp._db()
        self.kp._meta_set(conn, "auto_refresh_at", "0")  # 模拟已过 60 秒
        conn.commit(); conn.close()
        res = self.kp.search("苏格拉底式追问", mode="lexical", host="claude")
        self.assertEqual(res["index_refresh"]["status"], "refreshed")
        self.assertIn("wiki/讲课方法.md", [i["path"] for i in res["items"]])
        again = self.kp.search("苏格拉底式追问", mode="lexical", host="claude")
        self.assertNotIn("index_refresh", again)  # 60 秒内不重复检查

    def test_merge_proposal_revises_target_and_keeps_kb_id(self):
        res = self.kp.propose("讲课方法（修订）", "# 讲课方法\n\n先讲直观结论，再讲因果链；补充：每讲完一段让学生复述。\n",
                              host="claude", target_kb_id="kb-20261213-002", sources=["会话 2026-12-13"])
        self.assertTrue(res["ok"])
        item = [i for i in self.kp.review_list()["inbox"] if i["path"] == res["path"]][0]
        self.assertEqual((item["mode"], item["merge_into"]), ("merge", "wiki/讲课方法.md"))
        self.assertIn("让学生复述", item["diff"])
        acc = self.kp.review_accept(res["path"])
        self.assertTrue(acc["ok"], acc)
        text = (self.vault / "wiki/讲课方法.md").read_text(encoding="utf-8")
        fm, body = self.kp.parse_frontmatter(text)
        self.assertEqual(fm["id"], "kb-20261213-002")
        self.assertIn("会话 2026-12-13", fm["sources"])
        self.assertIn("让学生复述", body)
        self.assertFalse((self.vault / res["path"]).exists())

    def test_read_by_new_kb_id_without_manual_rebuild(self):
        (self.vault / "wiki/新规则.md").write_text("---\nid: kb-20261213-003\ntype: rule\nstatus: draft\nsources: []\n---\n# 新规则\n\n正文。\n", encoding="utf-8")
        res = self.kp.read(kb_id="kb-20261213-003", host="claude")
        self.assertEqual((res["status"], res["path"]), ("ok", "wiki/新规则.md"))

    def test_hook_probe_names_mount_and_routes_sediment_by_ownership(self):
        cfg = self.kp.load_config()
        cfg["mounts"][0]["triggers"] = ["讲课"]
        cfg["mounts"][0]["write_mode"] = "own_process"
        cfg["mounts"][0]["write_note"] = "按库内流程写回"
        self.assertTrue(self.kp.config_set(cfg)["ok"])
        quiet = self.kp.hook_probe("你好", check_id="c1")
        self.assertEqual(quiet["triggered"], [])
        self.assertIn("EP 知识库", quiet["text"])
        hit = self.kp.hook_probe("把这次讲课方法沉淀到知识库", check_id="c2")
        self.assertEqual(hit["triggered"], ["tv"])
        self.assertTrue(hit["sediment"])
        self.assertIn("wiki/讲课方法.md", hit["text"])
        self.assertIn("kb-meta-003", hit["text"])
        self.assertIn("按库内流程写回", hit["text"])

    def test_meta_review_flags_rejects_and_guide_compliance(self):
        res = self.kp.propose("一条规则", "内容足够长的一条规则正文。", host="claude", check_id="c9")
        self.kp.review_reject(res["path"], reason="与已有文档重复")
        r = self.kp.meta_review(days=30)
        self.assertEqual(r["sediment"]["rejected"], 1)
        self.assertIn("与已有文档重复", r["sediment"]["reject_reasons"])
        self.assertEqual(r["sediment"]["guide_read_before_propose"], 0.0)
        self.assertTrue(any("先读了说明书" in x for x in r["suggestions"]))
        self.assertTrue(self.kp.hook_probe("复盘一下知识库的元认知")["reflect"])

    def test_proposals_apply_automatically_even_if_never_tracked(self):
        # 宿主直接写进 inbox、从没进过 Git 的融合提案：自动生效，不再报 pathspec 错
        cfg = self.kp.load_config(); cfg["write"]["auto_accept"] = True
        self.assertTrue(self.kp.config_set(cfg)["ok"])
        f = self.vault / "inbox/agy-20261213-讲课方法补充.md"
        f.write_text("---\nid: kb-20261213-009\ntype: method\nstatus: draft\ntarget: kb-20261213-002\nsources:\n  - 会话\n---\n# 讲课方法\n\n先讲直观结论再讲因果链，引用 kb-20261213-001 与 kb-20261213-999。补充：讲完让学生复述。\n", encoding="utf-8")
        res = self.kp.inbox_autoapply()
        self.assertEqual([a["path"] for a in res["applied"]], ["inbox/agy-20261213-讲课方法补充.md"], res)
        self.assertIn("让学生复述", (self.vault / "wiki/讲课方法.md").read_text(encoding="utf-8"))
        self.assertFalse(f.exists())
        # kb_propose 直接生效；撤销后提案回到 inbox 并标为已撤回，不会被再次自动采纳
        p = self.kp.propose("新的方法", "一段足够长的新方法正文。", host="claude")
        self.assertTrue(p["applied"], p)
        undo = self.kp.review_undo(p["apply_commit"])
        self.assertTrue(undo["ok"], undo)
        again = self.kp.inbox_autoapply()
        self.assertEqual(again["applied"], [])
        self.assertTrue(self.kp._review_state()[p["path"]]["held"])
        # 撤销会留下一条回归题候选，但不会自动写进黄金题集
        cand = self.kp._read_jsonl(self.kp.REGRESSION_CANDIDATES_PATH, 10)
        self.assertEqual(cand[-1]["commit"], p["apply_commit"])
        self.assertTrue(cand[-1]["files"] and not any(f.startswith("inbox/") for f in cand[-1]["files"]))
        self.assertEqual(self.kp._golden(), [])
        self.assertEqual(len(self.kp.meta_review(30)["regression_candidates"]), 1)

    def test_merge_refuses_fragment_that_would_wipe_target(self):
        long_body = "# 讲课方法\n\n" + "原有内容。" * 200
        f = self.vault / "wiki/讲课方法.md"
        fm = f.read_text(encoding="utf-8").split("---\n")[1]
        f.write_text("---\n" + fm + "---\n" + long_body, encoding="utf-8")
        _git(self.vault, "add", "-A"); _git(self.vault, "commit", "-qm", "long")
        self.kp.index_build()
        p = self.kp.propose("补一句", "只有新增的一句话。", host="claude", target_kb_id="kb-20261213-002")
        with self.assertRaises(ValueError) as ctx:
            self.kp.review_accept(p["path"])
        self.assertIn("merge_body_too_short", str(ctx.exception))
        self.assertIn("原有内容", f.read_text(encoding="utf-8"))



    def test_search_tiers_drafts_and_archives_and_hides_superseded(self):
        (self.vault / "raw").mkdir()
        (self.vault / "raw/偏好快照.md").write_text("# 偏好快照\n\n灯塔协议 灯塔协议 灯塔协议 旧偏好。\n", encoding="utf-8")
        (self.vault / "wiki/灯塔草稿.md").write_text(
            "---\nid: kb-20261213-003\ntype: concept\nstatus: draft\nsources: []\n---\n# 灯塔草稿\n\n灯塔协议 灯塔协议 灯塔协议 设计稿。\n", encoding="utf-8")
        (self.vault / "wiki/灯塔旧版.md").write_text(
            "---\nid: kb-20261213-004\ntype: concept\nstatus: superseded\nsources: []\n---\n# 灯塔旧版\n\n灯塔协议 灯塔协议 灯塔协议 灯塔协议。\n", encoding="utf-8")
        (self.vault / "wiki/灯塔正式.md").write_text(
            "---\nid: kb-20261213-005\ntype: rule\nstatus: active\nsources: []\n---\n# 灯塔正式\n\n灯塔协议 现行规则。\n", encoding="utf-8")
        self.kp.index_build(vectors=False)
        res = self.kp.search("灯塔协议", mode="lexical", host="test", record=False)
        tiers = {i["path"]: i["tier"] for i in res["items"]}
        self.assertNotIn("wiki/灯塔旧版.md", tiers)
        self.assertEqual(tiers.get("raw/偏好快照.md"), "archive")
        self.assertEqual(tiers.get("wiki/灯塔草稿.md"), "draft")
        self.assertEqual(tiers.get("wiki/灯塔正式.md"), "active")
        order = [i["path"] for i in res["items"]]
        # 匹配程度相同时：草稿（×0.85）排在原始材料（×0.5）前面；降权而不是埋没
        self.assertLess(order.index("wiki/灯塔草稿.md"), order.index("raw/偏好快照.md"))
        full = self.kp.search("灯塔协议", mode="lexical", host="test", record=False, include_archived=True)
        self.assertIn("wiki/灯塔旧版.md", [i["path"] for i in full["items"]])

    def test_search_returns_one_chunk_per_doc_by_default(self):
        body = "\n\n".join(f"## 第{n}节\n\n" + "回声定位 " * 40 for n in range(6))
        (self.vault / "wiki/回声.md").write_text("---\nid: kb-20261213-006\ntype: concept\nstatus: active\nsources: []\n---\n# 回声\n\n" + body, encoding="utf-8")
        self.kp.index_build(vectors=False)
        res = self.kp.search("回声定位", mode="lexical", host="test", record=False)
        paths = [i["path"] for i in res["items"]]
        self.assertEqual(paths.count("wiki/回声.md"), 1)

    def test_hook_combo_trigger_needs_all_parts(self):
        cfg = self.kp.load_config()
        cfg["mounts"][0]["triggers"] = ["知识库+索引", "知识平面"]
        self.assertTrue(self.kp.config_set(cfg)["ok"])
        self.assertEqual(self.kp.hook_probe("帮我看看知识库", host="test")["triggered"], [])
        hit = self.kp.hook_probe("知识库的索引状态怎么样", host="test")["triggered"]
        self.assertEqual(hit, ["tv"])

    def test_golden_strict_needs_mount_and_full_path(self):
        self.kp.golden_save("经验库为什么会退化", [{"mount": "tv", "path": "wiki/防退化通则.md"}])
        self.kp.golden_save("讲课先讲什么", [{"mount": "other", "path": "wiki/讲课方法.md"}])
        out = self.kp.golden_run("test")
        ranks = {r["query"]: r["rank"] for r in out["results"]}
        self.assertEqual(ranks["经验库为什么会退化"], 1)
        self.assertIsNone(ranks["讲课先讲什么"])  # 同名路径但挂载库不同，不算命中
        self.assertEqual(out["strict_cases"], 2)

    def test_intent_routes_by_request_type_not_topic(self):
        self.assertEqual(self.kp.hook_probe("给我讲讲防退化")["intents"], [])  # 默认没有请求类型规则
        bad = {"intents": [{"id": "Explain!", "patterns": []}]}
        self.assertFalse(self.kp.config_set(bad)["ok"])
        rule = {"id": "explain", "name": "讲解知识", "patterns": ["讲讲", "是什么意思", "原理+为什么"], "exclude": ["讲课"],
                "read": [{"mount": "tv", "path": "wiki/讲课方法.md", "section": "讲课方法"}], "note": "按协议讲。"}
        self.assertTrue(self.kp.config_set({"intents": [rule]})["ok"])
        out = self.kp.hook_probe("给我讲讲这个是干什么的")
        self.assertEqual(out["intents"], ["explain"])
        self.assertIn("tv:wiki/讲课方法.md", out["text"])
        self.assertEqual(self.kp.hook_probe("帮我把讲讲课的讲稿改一下")["intents"], [])  # exclude 生效
        self.assertEqual(self.kp.hook_probe("这个原理是什么")["intents"], [])  # 组合词缺一半不触发
        self.assertEqual(self.kp.hook_probe("原理上为什么会这样")["intents"], ["explain"])

    def test_config_proposal_applies_itself_when_gate_is_off(self):
        # 默认不设人工闸门（2026-12-16）：配置类提案和普通知识一样自动生效，仍要写采纳前讲解，仍可撤销
        cfg = self.kp.load_config(); cfg["write"]["auto_accept"] = True
        self.assertTrue(self.kp.config_set(cfg)["ok"])
        self.assertFalse(self.kp._human_gate())
        changes = [{"op": "golden_upsert", "case": {"query": "讲课先讲什么", "expect": [{"mount": "tv", "path": "wiki/讲课方法.md"}]}}]
        with self.assertRaisesRegex(ValueError, "explain_required"):
            self.kp.propose("加一道题", "理由：补一道口语题。", host="claude", config_changes=changes)
        p = self.kp.propose("加一道题", "理由：补一道口语题。", host="claude", explain="采纳前讲解：" + "讲" * 90, config_changes=changes)
        self.assertTrue(p["applied"], p)
        self.assertEqual(len(self.kp._golden()), 1)
        self.assertEqual(self.kp.review_list()["inbox"], [])
        self.assertTrue(self.kp.review_undo(p["apply_commit"])["ok"])
        self.assertEqual(self.kp._golden(), [])

    def test_file_without_kb_id_is_revised_by_path_target(self):
        # 宪章这类文件没有 frontmatter、没有 kb_id：用 path:相对路径 作融合目标，生效后也不给它硬加 frontmatter
        charter = self.vault / "CHARTER.md"
        charter.write_text("# 宪章\n\n1. 第一条：外部项目只读。\n2. 第二条：改完跑体检。\n", encoding="utf-8")
        _git(self.vault, "add", "-A"); _git(self.vault, "commit", "-qm", "charter")
        cfg = self.kp.load_config(); cfg["write"]["auto_accept"] = True
        self.assertTrue(self.kp.config_set(cfg)["ok"])
        self.kp.index_build(vectors=False)
        with self.assertRaisesRegex(ValueError, "merge_target_not_found"):
            self.kp.propose("改宪章", "正文" * 30, host="claude", target_kb_id="path:没有这个文件.md")
        new = "# 宪章\n\n1. 第一条：外部项目只读。\n2. 第二条：改完跑体检。\n3. 第三条：讲解前先查库。\n"
        p = self.kp.propose("宪章加第三条", new, host="claude", target_kb_id="path:CHARTER.md", explain="讲解" * 50)
        self.assertTrue(p["applied"], p)
        self.assertEqual(charter.read_text(encoding="utf-8"), new)

    def test_config_proposal_reviewed_accepted_and_undone(self):
        cfg = self.kp.load_config(); cfg["write"]["auto_accept"] = True
        cfg["write"]["control_plane_gate"] = True  # 开着人工闸门的旧流程
        self.assertTrue(self.kp.config_set(cfg)["ok"])
        rule = {"id": "explain", "name": "讲解知识", "patterns": ["讲讲"], "read": [{"mount": "tv", "path": "wiki/讲课方法.md"}]}
        changes = [{"op": "intent_upsert", "intent": rule},
                   {"op": "golden_upsert", "case": {"query": "讲课先讲什么", "expect": [{"mount": "tv", "path": "wiki/讲课方法.md"}]}}]
        with self.assertRaisesRegex(ValueError, "explain_required"):
            self.kp.propose("加讲解规则", "理由：讲解类提问没读协议。", host="claude", config_changes=changes)
        with self.assertRaisesRegex(ValueError, "config_read_doc_missing"):
            self.kp.propose("坏规则", "理由足够长的说明。", host="claude", explain="讲" * 90,
                            config_changes=[{"op": "intent_upsert", "intent": {**rule, "read": [{"mount": "tv", "path": "wiki/无.md"}]}}])
        p = self.kp.propose("加讲解规则", "理由：讲解类提问没读协议。", host="claude", explain="采纳前讲解：" + "讲" * 90, config_changes=changes)
        self.assertFalse(p["applied"])  # 开着人工闸门时，配置类提案不自动生效
        self.assertEqual(self.kp.inbox_autoapply()["applied"], [])
        item = next(i for i in self.kp.review_list()["inbox"] if i["path"] == p["path"])
        d = item["detail"]
        self.assertEqual((item["mode"], d["kind"]), ("config", "config"))
        self.assertTrue(d["explain"].startswith("采纳前讲解"))
        self.assertIn("讲讲", d["config"][0]["effect"])
        self.assertEqual(len(d["config"]), 2)
        with self.assertRaisesRegex(ValueError, "needs_human"):
            self.kp.review_accept(p["path"], host="claude")
        acc = self.kp.review_accept(p["path"], host="console")
        self.assertTrue(acc["ok"], acc)
        self.assertEqual([i["id"] for i in self.kp.load_config()["intents"]], ["explain"])
        self.assertEqual(len(self.kp._golden()), 1)
        self.assertEqual(self.kp.hook_probe("给我讲讲")["intents"], ["explain"])
        archived = self.vault / "meta/提案档案" / (Path(p["path"]).stem + ".json")
        self.assertTrue(archived.exists())  # 讲解归档，供复盘
        recent = self.kp.review_list()["recent_actions"]
        self.assertTrue(recent[0]["explain"].startswith("采纳前讲解"))
        undo = self.kp.review_undo(acc["commit"])
        self.assertTrue(undo["ok"], undo)
        self.assertEqual(self.kp.load_config().get("intents"), [])
        self.assertEqual(self.kp._golden(), [])

    def test_patch_proposal_detail_lists_entries(self):
        (self.vault / "wiki/元规则.md").write_text(
            "---\nid: kb-20261213-050\ntype: rule\nstatus: active\nsources: []\n---\n# 元规则\n\n## 一、写\n- [g-01] 先读说明书再写。\n- [g-02] 不写密钥。\n",
            encoding="utf-8")
        self.kp.index_build(full=True, vectors=False)
        p = self.kp.propose("收窄 g-01", "依据：两次漏读说明书。", host="claude", target_kb_id="kb-20261213-050",
                            ops=[{"op": "NARROW", "id": "g-01", "text": "When 要写入 → Do 先 kb_read 说明书。"}], explain="讲解" * 50)
        item = next(i for i in self.kp.review_list()["inbox"] if i["path"] == p["path"])
        d = item["detail"]
        self.assertEqual(d["kind"], "patch")
        changed = {e["id"]: e for e in d["entries"]}
        self.assertEqual(changed["g-01"]["change"], "改写")
        self.assertIn("先读说明书再写", changed["g-01"]["before"])
        self.assertEqual(d["rationale"], "依据：两次漏读说明书。")

    def test_meta_note_feeds_reflect_until_cited_by_a_patch(self):
        with self.assertRaisesRegex(ValueError, "note_kind"):
            self.kp.meta_note("讲解没读协议导致术语墙", kind="bad", host="claude")
        n = self.kp.meta_note("讲黄金题集时没读讲解协议，讲成术语墙", kind="correction", rules=["g-38"], host="claude")
        self.assertTrue(n["ok"], n)
        self.kp.meta_note("配置类提案说明书没写", kind="gap", rules=["g-38"], host="claude")
        mr = self.kp.meta_review(30)
        self.assertEqual(mr["signals"]["open_by_rule"]["g-38"], 2.5)  # 纠正 2 分 + AI 自检的缺口 0.5 分
        self.assertIn("g-38", " ".join(mr["suggestions"]))
        self.assertIn("在纠正你", self.kp.hook_probe("你又是没用上协议，不对")["text"])
        # 有提案在 sources 里引用 note:<id> → 该信号视为已处理
        self.kp.propose("处理讲解缺口", "据 note 修订。", host="claude", sources=[f"note:{n['id']}"])
        mr2 = self.kp.meta_review(30)
        self.assertEqual(mr2["signals"]["notes_resolved"], 1)
        self.assertEqual(mr2["signals"]["open_by_rule"]["g-38"], 0.5)
        self.assertTrue(any(e["kind"] == "signal" for e in self.kp.flywheel(30).get("timeline", [])))
        # 修订已生效、目标文档的 sources 引用了 note:<id> → 同样算已处理
        g = self.kp.meta_note("配置类提案的讲解要求说明书还没写清楚", kind="gap", rules=["g-31"], host="claude")
        doc = self.vault / "wiki/讲课方法.md"
        doc.write_text(doc.read_text(encoding="utf-8").replace("sources: []", f"sources:\n  - note:{g['id']}"), encoding="utf-8")
        self.assertNotIn("g-31", self.kp.meta_review(30)["signals"]["open_by_rule"])

    def test_user_marker_is_recorded_verbatim_with_top_weight(self):
        self.assertIsNone(self.kp.capture_user_marker("说说元认知是什么", host="claude"))
        n = self.kp.capture_user_marker("元认知：讲黄金题集前又没读讲解协议", host="claude-desktop")
        self.assertTrue(n["ok"], n)
        rows = [json.loads(l) for l in (self.vault / self.kp.NOTES_LOG).read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1]["source"], "user_marker")
        self.assertEqual(rows[-1]["kind"], "correction")
        self.assertEqual(rows[-1]["host"], "claude")  # 宿主变体名归到允许名单里的基名
        self.assertIn("讲黄金题集前又没读讲解协议", rows[-1]["text"])
        praise = self.kp.capture_user_marker("元认知认可：这次先读调研再讲，很好", host="codex")
        self.assertTrue(praise["ok"], praise)
        self.assertEqual(self.kp.note_weight({"source": "user_marker", "kind": "praise"}), 2.0)
        self.assertEqual(self.kp.note_weight({"source": "agent", "kind": "praise"}), 0.0)
        self.assertEqual(self.kp.note_weight({"source": "agent", "kind": "gap"}), 0.5)
        with self.assertRaisesRegex(ValueError, "note_source"):
            self.kp.meta_note("一条来源不明的元认知信号记录", host="claude", source="robot")

    def test_post_edit_after_auto_apply_is_a_signal(self):
        doc = self.vault / "wiki/讲课方法.md"
        doc.write_text(doc.read_text(encoding="utf-8") + "".join(f"自动沉淀的第 {i} 行。\n" for i in range(10)), encoding="utf-8")
        _git(self.vault, "commit", "-qam", "kb(propose): claude 讲课方法补充")
        self.assertEqual(self.kp._post_edit_signals(self.vault, "2000-01-01T00:00:00+00:00"), [])  # 还没人改
        lines = doc.read_text(encoding="utf-8").splitlines()
        doc.write_text("\n".join(lines[:8]) + "\n人工重写的一段。\n", encoding="utf-8")
        _git(self.vault, "commit", "-qam", "docs: 手工改写")
        pe = self.kp._post_edit_signals(self.vault, "2000-01-01T00:00:00+00:00")
        self.assertEqual([p["file"] for p in pe], ["wiki/讲课方法.md"])
        self.assertGreaterEqual(pe[0]["ratio"], 0.3)
        self.assertIn("被改写", " ".join(self.kp.meta_review(30)["suggestions"]))

    def test_rule_ledger_labels_and_replay_cases(self):
        (self.vault / "meta").mkdir(exist_ok=True)
        (self.vault / "meta/说明书.md").write_text(
            "---\nid: kb-meta-003\ntype: method\nstatus: active\nsources: []\n---\n# 说明书\n\n- [g-01] 先查再写。\n- [g-38] 讲解前先读调研。\n\n## 历史\n\n- [g-99] 已停用。\n",
            encoding="utf-8")
        _git(self.vault, "add", "-A"); _git(self.vault, "commit", "-qm", "meta")
        self.kp.index_build(full=True, vectors=False)
        led = self.kp.rule_ledger(90)
        self.assertEqual(sorted(r["rule"] for r in led["items"]), ["g-01", "g-38"])  # 历史区不算现行条目
        self.assertEqual(led["counts"]["unlabeled"], 2)
        with self.assertRaisesRegex(ValueError, "rule_not_found"):
            self.kp.ledger_label("g-99", "model_workaround", host="claude")
        with self.assertRaisesRegex(ValueError, "rule_kind"):
            self.kp.ledger_label("g-38", "patch", host="claude")
        self.assertTrue(self.kp.ledger_label("g-38", "model_workaround", origin_model="claude-opus-5-5", host="claude")["ok"])
        self.kp.meta_note("讲黄金题集前又没读讲解协议，讲成术语墙", kind="correction", rules=["g-38"], host="claude")
        self.kp.meta_note("用户认可先读调研再讲解的做法", kind="praise", rules=["g-38"], host="claude")
        g38 = next(r for r in self.kp.rule_ledger(90)["items"] if r["rule"] == "g-38")
        self.assertEqual((g38["kind"], g38["origin_model"], g38["harmful"], g38["helpful"]), ("model_workaround", "claude-opus-5-5", 2.0, 1))
        mr = self.kp.meta_review(30)
        self.assertEqual(mr["ledger"]["workarounds"], ["g-38"])
        self.assertEqual(len(mr["replay"]["corrections_without_case"]), 1)
        with self.assertRaisesRegex(ValueError, "check"):
            self.kp.replay_case_add("给我讲讲黄金题集", {"type": "regex", "value": "x"}, host="claude")
        note_id = mr["replay"]["corrections_without_case"][0]
        case = self.kp.replay_case_add("给我讲讲黄金题集", {"type": "judge", "value": "回答前是否读了评测调研？"},
                                       rules=["g-38"], note_id=note_id, host="claude")
        self.assertTrue(case["ok"], case)
        mr2 = self.kp.meta_review(30)
        self.assertEqual(mr2["replay"]["cases"], 1)
        self.assertEqual(mr2["replay"]["corrections_without_case"], [])
        self.assertEqual(next(r for r in self.kp.rule_ledger(90)["items"] if r["rule"] == "g-38")["replay_cases"], 1)

    def test_review_pending_counts_only_what_needs_a_human(self):
        cfg = self.kp.load_config(); cfg["write"]["auto_accept"] = True
        cfg["write"]["control_plane_gate"] = True; self.kp._save_config(cfg)  # 待审计数只在开着人工闸门时才有意义
        self.assertEqual(self.kp.review_pending()["count"], 0)
        self.kp.propose("普通知识", "一段普通的知识正文，用于验证自动生效后不计入待审。", host="claude")
        self.assertEqual(self.kp.review_pending()["count"], 0)  # 普通提案自动生效
        ch = [{"op": "golden_upsert", "case": {"query": "待审计数测试", "expect": [{"mount": "tv", "path": "wiki/讲课方法.md"}]}}]
        self.kp.propose("配置待审", "测试", host="claude", config_changes=ch, explain="讲解" * 50)
        pend = self.kp.review_pending()
        self.assertEqual(pend["count"], 1)
        self.assertEqual(pend["items"][0]["kind"], "config")
        self.assertNotIn("等用户审核", self.kp.hook_probe("随便问一句")["text"])  # 提醒只在控制台角标

    def test_golden_holdout_hidden_and_flips_tracked(self):
        self.kp.golden_save("经验库为什么会退化", [{"mount": "tv", "path": "wiki/防退化通则.md"}], stratum="colloquial")
        self.kp.golden_save("讲课先讲什么", [{"mount": "tv", "path": "wiki/讲课方法.md"}], split="holdout")
        with self.assertRaises(ValueError):
            self.kp.golden_save("坏划分", [], split="test")
        first = self.kp.golden_run("t1")
        self.assertEqual([r["query"] for r in first["results"]], ["经验库为什么会退化"])  # 留出题不给逐题明细
        self.assertEqual(first["holdout"]["cases"], 1)
        self.assertEqual(first["hit_at_3_count"], "1/1")
        self.assertEqual(len(first["hit_at_3_ci95"]), 2)
        self.assertEqual(first["strata"], {"colloquial": {"cases": 1, "hit_at_3": 1.0}})
        # 把期望改成不存在的文档 → 下一次运行记为“由对变错”
        self.kp.golden_save("经验库为什么会退化", [{"mount": "tv", "path": "wiki/不存在.md"}], stratum="colloquial")
        second = self.kp.golden_run("t2")
        self.assertEqual(second["flips"], {"fixed": 0, "broken": 1})
        self.assertIn("由对变错", " ".join(self.kp.meta_review(30)["suggestions"]))


class FailureSignalTest(unittest.TestCase):
    """2026-12-16：失败信号（换说法重查、疑似纠正候选）、库外题、回归过期提示。"""
    setUp = KnowledgePlaneTest.setUp
    tearDown = KnowledgePlaneTest.tearDown

    def test_repair_requery_needs_no_read_in_between(self):
        self.kp.search("经验库退化的陷阱有哪些", host="claude")
        self.kp.search("经验库退化的陷阱怎么防", host="claude")
        rd = self.kp.meta_review(30)["reading"]
        self.assertEqual(len(rd["repair_requeries"]), 1)
        self.assertEqual(rd["repair_requeries"][0]["first"], "经验库退化的陷阱有哪些")
        # 中间读过文档再追问，属于正常探索，不算
        self.kp.read(path="wiki/防退化通则.md", host="codex")
        self.kp.search("讲课先讲直观结论吗", host="codex")
        self.kp.read(path="wiki/讲课方法.md", host="codex")
        self.kp.search("讲课先讲直观结论还是因果链", host="codex")
        self.assertEqual(len(self.kp.meta_review(30)["reading"]["repair_requeries"]), 1)

    def test_no_answer_case_is_scored_apart(self):
        self.kp.golden_save("经验库为什么会退化", [{"mount": "tv", "path": "wiki/防退化通则.md"}])
        self.kp.golden_save("红烧肉怎么做", no_answer=True)
        with self.assertRaisesRegex(ValueError, "golden_case_needs_expect"):
            self.kp.golden_save("没写期望的库内题")
        run = self.kp.golden_run("t")
        self.assertEqual(run["hit_at_3_count"], "1/1")  # 库外题不进命中率
        self.assertEqual((run["no_answer"]["cases"], run["no_answer"]["blocked"]), (1, 0))  # 测试里没开向量，报不出低置信
        self.assertIn("库外题只拦住 0/1", " ".join(self.kp.meta_review(30)["suggestions"]))

    def test_correction_candidate_is_listed_until_noted(self):
        self.kp.hook_probe("不对，这个跟知识库没关系", check_id="c0", host="claude")  # 最近没用过知识库：不记
        self.assertEqual(self.kp.meta_review(30)["correction_candidates"], [])
        self.kp.search("经验库退化的陷阱", host="claude")
        self.kp.hook_probe("你没有读说明书吧，又是凭记忆讲的", check_id="c1", host="claude-desktop")
        cands = self.kp.meta_review(30)["correction_candidates"]
        self.assertEqual([c["check_id"] for c in cands], ["c1"])
        self.assertEqual(self.kp.meta_review(30)["signals"]["open_by_rule"], {})  # 候选不计分
        self.kp.meta_note("讲解前没读说明书，凭记忆讲", kind="correction", rules=["g-38"], host="claude", check_id="c1")
        self.assertEqual(self.kp.meta_review(30)["correction_candidates"], [])

    def test_alias_override_makes_colloquial_query_hit_without_touching_file(self):
        before = (self.vault / "wiki/讲课方法.md").read_bytes()
        q = "学生上课走神听不进去"
        self.assertNotIn("wiki/讲课方法.md", [i["path"] for i in self.kp.search(q, record=False)["items"][:1]])
        with self.assertRaisesRegex(ValueError, "alias_doc_missing"):
            self.kp._config_plan([{"op": "alias_set", "mount": "tv", "path": "wiki/不存在.md", "aliases": ["x"]}])
        with self.assertRaisesRegex(ValueError, "alias_too_many_or_long"):
            self.kp._config_plan([{"op": "alias_set", "mount": "tv", "path": "wiki/讲课方法.md", "aliases": ["长" * 41]}])
        plan = self.kp._config_plan([{"op": "alias_set", "mount": "tv", "path": "wiki/讲课方法.md", "aliases": ["学生走神听不进去"]}])
        self.assertTrue(plan["touch_config"] and plan["touch_index"])
        cfg = self.kp.load_config(); cfg["aliases"] = plan["stored"]["aliases"]
        self.assertTrue(self.kp.config_set(cfg)["ok"])
        rep = self.kp.index_build(vectors=False)
        self.assertEqual((rep["mounts"]["tv"]["updated"], rep["mounts"]["tv"]["unchanged"]), (1, 1))  # 只重建带别名的那篇
        self.assertEqual(self.kp.search(q, record=False)["items"][0]["path"], "wiki/讲课方法.md")
        self.assertEqual((self.vault / "wiki/讲课方法.md").read_bytes(), before)  # 原文件一个字节不动

    def test_propose_reminds_when_guide_not_read(self):
        r = self.kp.propose("新方法甲", "正文内容足够长的一段说明文字。", host="claude", check_id="p1")
        self.assertTrue(r["ok"], r)
        self.assertIn("没有读《沉淀与提炼说明书》", r["reminder"])
        self.assertIn("kb_note", r["self_check"])
        self.kp.audit("read", "kb_read", host="claude-desktop", kb_id="kb-meta-003", check_id="p2")
        r2 = self.kp.propose("新方法乙", "另一段足够长的正文说明文字。", host="claude", check_id="p3")
        self.assertNotIn("reminder", r2)  # 同一宿主 6 小时内读过
        self.assertIn("next_step", self.kp.search("经验库退化", record=False))

    def test_external_status_is_derived_and_overridable_without_touching_files(self):
        card = self.vault / "wiki/外部卡片.md"
        card.write_text("---\nid: X1\n时效性: 易过期（讲前核对）\n---\n# 云服务备案流程\n\n备案流程与云服务部署步骤。\n", encoding="utf-8")
        before = card.read_bytes()
        cfg = self.kp.load_config()
        cfg["mounts"][0]["fm_map"] = {"volatility": {"field": "时效性", "rules": [["易过期", "high"], ["稳定", "low"]]}}
        self.assertTrue(self.kp.config_set(cfg)["ok"])
        self.kp.index_build(vectors=False)
        top = self.kp.search("云服务备案流程", record=False)["items"][0]
        self.assertEqual((top["path"], top["tier"], top["volatility"]), ("wiki/外部卡片.md", "unknown", "high"))
        self.assertIn("先核对", top["freshness_note"])
        with self.assertRaisesRegex(ValueError, "override_bad_value"):
            self.kp._config_plan([{"op": "override_set", "mount": "tv", "path": "wiki/外部卡片.md", "status": "verified"}])
        with self.assertRaisesRegex(ValueError, "override_doc_missing"):
            self.kp._config_plan([{"op": "override_set", "mount": "tv", "path": "wiki/没有.md", "status": "draft"}])
        plan = self.kp._config_plan([{"op": "override_set", "mount": "tv", "path": "wiki/外部卡片.md", "status": "draft", "note": "单场实录，未经算例验证"}])
        cfg = self.kp.load_config(); cfg["overrides"] = plan["stored"]["overrides"]
        self.assertTrue(self.kp.config_set(cfg)["ok"])
        top = self.kp.search("云服务备案流程", record=False)["items"][0]  # 覆写即时生效，不用重建索引
        self.assertEqual((top["tier"], top["status"], top["override_note"]), ("draft", "draft", "单场实录，未经算例验证"))
        cfg = self.kp.load_config(); cfg["overrides"] = [{"mount": "tv", "path": "wiki/外部*.md", "status": "superseded"}]
        self.assertTrue(self.kp.config_set(cfg)["ok"])
        self.assertNotIn("wiki/外部卡片.md", [i["path"] for i in self.kp.search("云服务备案流程", record=False)["items"]])
        self.assertEqual(card.read_bytes(), before)

    def test_draft_read_by_two_hosts_becomes_promotion_candidate(self):
        (self.vault / "wiki/草稿.md").write_text("---\nid: kb-20261213-050\ntype: concept\nstatus: draft\nsources: []\n---\n# 草稿\n\n一份还没定稿的调研。\n", encoding="utf-8")
        self.kp.index_build(vectors=False)
        self.kp.read(path="wiki/草稿.md", host="claude")
        self.assertEqual(self.kp.meta_review(30)["promotion_candidates"], [])  # 只读过一次
        self.kp.read(path="wiki/草稿.md", host="codex")
        self.kp.read(path="wiki/防退化通则.md", host="claude"); self.kp.read(path="wiki/防退化通则.md", host="codex")  # 正式文档不列
        mr = self.kp.meta_review(30)
        self.assertEqual([c["kb_id"] for c in mr["promotion_candidates"]], ["kb-20261213-050"])
        self.assertIn("不等于内容已核实", " ".join(mr["suggestions"]))
        self.kp.meta_note("这篇草稿的结论与实际冲突", kind="conflict", rules=["kb-20261213-050"], host="claude")
        self.assertEqual(self.kp.meta_review(30)["promotion_candidates"], [])  # 有未处理的冲突信号就不列

    def test_changes_after_last_golden_run_are_flagged(self):
        self.kp.golden_save("经验库为什么会退化", [{"mount": "tv", "path": "wiki/防退化通则.md"}])
        self.kp.golden_run("t")
        self.assertEqual(self.kp.meta_review(30)["reading"]["golden_stale_changes"], 0)
        time.sleep(1.1)  # 审计时间戳精确到秒
        self.kp.audit("write", "accept", host="claude", path="inbox/x.md")
        mr = self.kp.meta_review(30)
        self.assertEqual(mr["reading"]["golden_stale_changes"], 1)
        self.assertIn("没有回归", " ".join(mr["suggestions"]))


class RulePatchTest(unittest.TestCase):
    """按条补丁（kb-20261213-007）：确定性合并、核心区锁定、拒绝整篇重写。"""
    DOC = """# 说明书

<!-- core:begin -->
## 二、四问
- [g-01] 可复用吗？
- [g-02] 稳定吗？
<!-- core:end -->

## 七、飞轮
- [g-03] When 沉淀任务结束 → Do 写一句元认知自检。
  - 子条目：不要当场改说明书。
- [g-04] When 用户说复盘 → Do 调用 kb_reflect。
1. [g-05] 编号列表里的条目。
"""

    def setUp(self):
        from lib import knowledge_plane as kp
        self.kp = kp

    def test_ids_and_blocks(self):
        self.assertEqual(self.kp.rule_ids(self.DOC), ["g-01", "g-02", "g-03", "g-04", "g-05"])
        blocks = self.kp._entry_blocks(self.DOC.splitlines())
        a, b, _ = blocks["g-03"]
        self.assertEqual(b - a, 2)  # 子条目跟着父条目走

    def test_add_after_and_section(self):
        out, notes = self.kp.apply_rule_patch(self.DOC, [
            {"op": "ADD", "after": "g-03", "text": "When 新情况 → Do 新动作。"},
            {"op": "ADD", "section": "七、飞轮", "text": "When 末尾 → Do 追加。"}], today="2026-12-14")
        self.assertEqual(notes, ["ADD g-06", "ADD g-07"])
        lines = out.splitlines()
        self.assertTrue(lines[lines.index("  - 子条目：不要当场改说明书。") + 1].startswith("- [g-06] When 新情况"))
        self.assertTrue(lines[-1].startswith("- [g-07]"))

    def test_narrow_merge_deprecate_keep_history(self):
        out, _ = self.kp.apply_rule_patch(self.DOC, [
            {"op": "NARROW", "id": "g-04", "text": "When 用户明确说复盘 → Do 调用 kb_reflect。"},
            {"op": "MERGE", "ids": ["g-03", "g-05"], "text": "When 合并 → Do 合并后的条目。"},
            {"op": "DEPRECATE", "id": "g-04", "reason": "测试停用"}], today="2026-12-14")
        self.assertNotIn("[g-05] 编号列表", out.split("## 历史")[0])
        self.assertIn("- [g-03] When 合并", out)
        hist = out.split(self.kp.HISTORY_HEADING)[1]
        for frag in ("g-04] （2026-12-14 收窄前原文）When 用户说复盘", "合并进 g-03 前原文", "g-04] （2026-12-14 停用：测试停用）"):
            self.assertIn(frag, hist)

    def test_second_narrow_edits_live_entry_not_history(self):
        # 回归（2026-12-16 g-38）：条目第二次被收窄时，历史区里同编号的旧原文不能被当成现行条目
        once, _ = self.kp.apply_rule_patch(self.DOC, [{"op": "NARROW", "id": "g-04", "text": "When 第一次收窄 → Do 甲。"}], today="2026-12-13")
        twice, _ = self.kp.apply_rule_patch(once, [{"op": "NARROW", "id": "g-04", "text": "When 第二次收窄 → Do 乙。"}], today="2026-12-16")
        live, hist = twice.split(self.kp.HISTORY_HEADING)
        self.assertIn("- [g-04] When 第二次收窄", live)
        self.assertNotIn("第一次收窄", live)
        self.assertNotIn("第二次收窄", hist)
        self.assertIn("g-04] （2026-12-13 收窄前原文）When 用户说复盘", hist)
        self.assertIn("g-04] （2026-12-16 收窄前原文）When 第一次收窄", hist)
        # 已停用、只剩历史记录的条目不能再被修订
        gone, _ = self.kp.apply_rule_patch(self.DOC, [{"op": "DEPRECATE", "id": "g-04", "reason": "测试停用"}])
        with self.assertRaisesRegex(ValueError, "patch_unknown_id"):
            self.kp.apply_rule_patch(gone, [{"op": "NARROW", "id": "g-04", "text": "When 改已停用的 → Do 不行。"}])

    def test_core_entries_patchable_when_gate_is_off(self):
        out, notes = self.kp.apply_rule_patch(self.DOC, [{"op": "NARROW", "id": "g-01", "text": "换个项目还用得上吗？"}],
                                              today="2026-12-16", core_locked=False)
        self.assertEqual(notes, ["NARROW g-01"])
        live, hist = out.split(self.kp.HISTORY_HEADING)
        self.assertIn("- [g-01] 换个项目还用得上吗？", live)
        self.assertIn("<!-- core:begin -->", live)  # 核心区标记保留
        self.assertIn("g-01] （2026-12-16 收窄前原文）可复用吗？", hist)

    def test_core_locked_and_limits(self):
        with self.assertRaisesRegex(ValueError, "patch_core_locked"):
            self.kp.apply_rule_patch(self.DOC, [{"op": "NARROW", "id": "g-01", "text": "改核心条目试试看"}])
        with self.assertRaisesRegex(ValueError, "patch_core_locked"):
            self.kp.apply_rule_patch(self.DOC, [{"op": "ADD", "section": "二、四问", "text": "往核心区加条目"}])
        with self.assertRaisesRegex(ValueError, "patch_too_many_ops"):
            self.kp.apply_rule_patch(self.DOC, [{"op": "DEPRECATE", "id": "g-03", "reason": "x" * 5}] * 4)
        with self.assertRaisesRegex(ValueError, "patch_unknown_id"):
            self.kp.apply_rule_patch(self.DOC, [{"op": "DEPRECATE", "id": "g-99", "reason": "不存在的"}])
        with self.assertRaisesRegex(ValueError, "patch_text_has_id"):
            self.kp.apply_rule_patch(self.DOC, [{"op": "ADD", "after": "g-03", "text": "[g-50] 自带编号"}])
        with self.assertRaisesRegex(ValueError, "patch_target_not_numbered"):
            self.kp.apply_rule_patch("# 无编号\n- 普通条目\n", [{"op": "ADD", "section": "无编号", "text": "随便加一条"}])

    def test_failed_patch_is_atomic(self):
        # 第二条非法时整批失败，正文不变（调用方拿不到半成品）
        with self.assertRaises(ValueError):
            self.kp.apply_rule_patch(self.DOC, [{"op": "ADD", "after": "g-03", "text": "合法的一条"},
                                                {"op": "NARROW", "id": "g-02", "text": "动核心区"}])


class PolicyTest(unittest.TestCase):
    def test_kb_tools_allowed_for_governed_hosts(self):
        from lib.host_integration import policy
        os.environ.pop("EVOLVING_PROFILE_ACCESS_MODE", None)
        names = policy.allowed_tool_names({}, {})
        self.assertTrue({"kb_search", "kb_read", "kb_status", "kb_propose"} <= names)
        os.environ["EVOLVING_PROFILE_ACCESS_MODE"] = "read-only"
        try:  # 只读保护的是记忆平面，知识库提案不受影响
            self.assertIn("kb_propose", policy.allowed_tool_names({}, {}))
            self.assertIn("kb_reflect", policy.allowed_tool_names({}, {}))
        finally:
            os.environ.pop("EVOLVING_PROFILE_ACCESS_MODE", None)



if __name__ == "__main__":
    unittest.main()
