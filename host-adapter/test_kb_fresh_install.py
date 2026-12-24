"""新用户从零开始：空状态 → 初始化起步主库 → 提一条沉淀 → 检索命中 → 记信号 → 自动复盘（模型打桩）→ 撤销。

全程用临时状态目录与临时知识库目录，不碰本机任何真实配置或知识库；不调真实模型。
"""
import datetime as dt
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
sys.path.insert(0, str(HERE / "lib"))

from test_kb_auto_reflect import FakeLLM  # noqa: E402  复用同一个打桩模型

STARTER = HERE / "kb-starter"


def _git(root, *args):
    return subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(root), *args], capture_output=True, text=True)


class FreshInstallFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.state, self.kb = base / "state", base / "my-kb"
        self._env = {k: os.environ.get(k) for k in ("EVOLVING_PROFILE_STATE_ROOT", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
                                                     "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL")}
        os.environ["EVOLVING_PROFILE_STATE_ROOT"] = str(self.state)
        for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
            os.environ[k] = "t"
        for k in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
            os.environ[k] = "t@example.invalid"
        import lib.kb_roles as kr
        importlib.reload(kr).clear_cache()
        import lib.knowledge_plane as kp
        self.kp = importlib.reload(kp)
        import lib.kb_auto_reflect as ar
        self.ar = importlib.reload(ar)
        f = self.state / "config/runtime-settings.json"  # 两家虚构供应商（互审要求异家族），不会真的调用
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"providers": {"primary": {"name": "a", "base_url": "https://gw-a.example.invalid/v1", "model": "gpt-x", "api_key": "k"},
                                               "fallbacks": [{"name": "b", "base_url": "https://gw-b.example.invalid/v1", "model": "qwen-y", "api_key": "k"}]}}),
                     encoding="utf-8")

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _init(self, lang="zh"):
        cfg = self.kp.load_config()
        cfg["retrieval"]["vector_enabled"] = False
        cfg["retrieval"]["auto_refresh_seconds"] = 0
        self.kp._save_config(cfg)
        return self.kp.dispatch("init_starter", {"path": str(self.kb), "lang": lang, "host": "test"})

    # ---------------------------------------------------------------- 空状态
    def test_empty_state_is_explained_not_an_error(self):
        st = self.kp.dispatch("status")
        self.assertTrue(st["empty"])
        self.assertIn("ep kb-init", st["onboarding"]["init_command"])
        self.assertEqual(len(st["onboarding"]["steps"]), 3)
        self.assertIsNone(st["guide"])
        self.assertEqual(st["roles"]["missing"][0]["role"], "primary")
        self.assertEqual(self.kp.hook_probe("把这个沉淀进知识库")["text"], "")  # 没有库时不注入
        ov = self.kp.dispatch("overview")
        self.assertEqual((ov["ok"], ov["error"], ov["empty"]), (False, "no_mount_configured", True))
        self.assertIn("ep kb-init", ov["hint"])
        self.assertEqual(self.kp.dispatch("search", {"query": "测试"})["items"], [])
        self.assertEqual(self.kp.dispatch("graph")["nodes"], [])

    # ---------------------------------------------------------------- 整条飞轮
    def test_full_flywheel_from_zero(self):
        res = self._init()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["mount"], "my-kb")
        self.assertIn("meta/沉淀与提炼说明书.md", res["created"])
        self.assertTrue(res["config_changed"])
        self.assertGreaterEqual(res["golden_added"], 1)
        self.assertEqual(res["missing_roles"], [])
        st = self.kp.status()
        self.assertFalse(st["empty"])
        self.assertEqual((st["roles"]["guide"]["kb_id"], st["roles"]["guide"]["source"]), ("kb-meta-001", "frontmatter"))
        self.assertEqual(st["roles"]["anti_regression"]["path"], "meta/防退化通则.md")
        self.assertEqual(st["guide"]["kb_id"], "kb-meta-001")
        # 钩子：沉淀类请求指向起步说明书
        self.assertIn("kb-meta-001", self.kp.hook_probe("把这个经验沉淀进知识库", check_id="h1")["text"])
        # 回归题：起步样例能跑、全部命中
        g = self.kp.golden_run("test")
        self.assertEqual(g["cases"], res["golden_added"])
        self.assertEqual(g["hit_at_3"], 1.0)

        # 1) 读说明书 → 提一条沉淀：自动生效进 wiki/
        self.kp.read(kb_id="kb-meta-001", host="claude", check_id="c1")
        body = "# 周报写法\n\n周报只写结论与下周计划，数据放附表；每条结论配一句依据。适用于给上级的周报，不适用于项目日志。\n"
        refused = self.kp.propose("周报写法", body, host="claude", check_id="c1", sources=["会话：示例"])
        self.assertEqual(refused["error"], "intake_incomplete")  # 没留回执、没交原文核对：写入前就退回
        body += ("\n## 沉淀回执\n\n1. 周报我该写几条？\n2. 数据我该放哪？\n3. 日志我该怎么写？\n\n什么情况算过时：换了汇报对象。\n\n沉淀日期：2026-12-24\n")
        prop = self.kp.propose("周报写法", body, host="claude", check_id="c1", sources=["会话：示例"], source_check={
            "material": "", "limits": [], "none_reason": "示例是操作要求，没有限定词", "mine": [], "deadlines": []})
        self.assertTrue(prop["ok"], prop)
        self.assertNotIn("reminder", prop)  # 本轮已读说明书
        accepted = next(Path(self.kb).glob("wiki/*周报*.md"))
        self.assertIn("每条结论配一句依据", accepted.read_text(encoding="utf-8"))
        # 2) 检索命中
        hits = self.kp.search("周报只写结论与下周计划", record=False)["items"]
        self.assertEqual(hits[0]["path"], str(accepted.relative_to(self.kb)), hits[:2])

        # 3) 记几条信号（不同宿主、不同天）
        ids = []
        today = dt.datetime.now().astimezone()
        for i, host in enumerate(["claude", "codex", "claude", "codex", "claude"]):
            n = self.kp.meta_note(f"第 {i} 次：写入前没有先查现状，差点重复建了一篇相近的文档。", kind="correction", rules=["g-01"],
                                  host=host, occurred_at=(today - dt.timedelta(days=i % 3)).isoformat(timespec="seconds"))
            self.assertTrue(n.get("ok", True), n)
            ids.append(n["id"])
        self.assertGreaterEqual(self.kp.friction_compute(30)["count"], 5)

        # 4) 自动复盘（模型打桩）：按条收窄说明书 g-01，异家族互审通过后直接生效
        draft = {"patches": [{"target_kb_id": "kb-meta-001", "title": "收窄 g-01：写入前先查现状",
                              "ops": [{"op": "NARROW", "id": "g-01", "text": "When 准备沉淀任何内容 → Do 先 kb_search 查现状并读最相近的两篇，再过四问。"}],
                              "sources": [f"note:{i}" for i in ids], "rationale": "多次写入前没查现状。",
                              "explain": "这条规则原来没说清楚先查现状，几次都差点重复建文档，所以收窄成先查再判断。" * 3}], "skipped": []}
        run = self.ar.run(self.kp, force=True, llm=FakeLLM(draft))
        self.assertEqual(run["status"], "applied", run)
        commit = run["batches"][0]["commit"]
        guide = self.kb / "meta/沉淀与提炼说明书.md"
        self.assertIn("先 kb_search 查现状并读最相近的两篇", guide.read_text(encoding="utf-8"))
        self.assertEqual(self.kp.friction_compute(30)["count"], 0)
        fly = self.kp.flywheel(30)
        self.assertEqual({d["key"] for d in fly["meta_docs"]}, {"guide", "anti_regression"})
        mr = self.kp.meta_review(30)
        self.assertEqual(mr["missing_roles"], [])
        self.assertIn("防退化通则", mr["how_to_revise"])

        # 5) 撤销：规则回到起步原文
        undo = self.kp.review_undo(commit, host="test")
        self.assertTrue(undo["ok"], undo)
        self.assertNotIn("先 kb_search 查现状并读最相近的两篇", guide.read_text(encoding="utf-8"))
        self.assertEqual(guide.read_text(encoding="utf-8"), (STARTER / "zh/meta/沉淀与提炼说明书.md").read_text(encoding="utf-8"))

    # ---------------------------------------------------------------- 幂等与降级
    def test_init_is_idempotent_and_never_overwrites(self):
        self.kb.mkdir(parents=True)
        (self.kb / "AGENTS.md").write_text("# 我自己的入口\n", encoding="utf-8")
        res = self._init()
        self.assertTrue(res["ok"], res)
        self.assertIn("AGENTS.md", res["skipped"])
        self.assertEqual((self.kb / "AGENTS.md").read_text(encoding="utf-8"), "# 我自己的入口\n")
        again = self._init()
        self.assertTrue(again["ok"])
        self.assertEqual(again["created"], [])
        self.assertFalse(again["config_changed"])
        self.assertEqual(len(self.kp.load_config()["mounts"]), 1)

    def test_english_starter(self):
        res = self._init(lang="en")
        self.assertTrue(res["ok"], res)
        rl = self.kp.roles()
        self.assertEqual(rl["guide"]["path"], "meta/curation-guide.md")
        self.assertEqual(rl["anti_regression"]["path"], "meta/anti-regression-rules.md")

    def test_missing_roles_degrade_without_errors(self):
        self.kb.mkdir(parents=True)
        (self.kb / "wiki").mkdir()
        (self.kb / "wiki/随笔.md").write_text("---\nid: kb-20260101-001\ntype: concept\nstatus: draft\n---\n# 随笔\n\n正文。\n", encoding="utf-8")
        _git(self.kb, "init", "-q")
        cfg = self.kp.load_config()
        cfg["mounts"] = [{"id": "solo", "name": "solo", "path": str(self.kb), "role": "primary", "enabled": True,
                          "include": ["**/*.md"], "exclude": [], "readonly_dirs": [], "health_cmd": ""}]
        cfg["retrieval"]["vector_enabled"] = False
        self.kp._save_config(cfg)
        self.kp.index_build(vectors=False)
        st = self.kp.status()
        self.assertIsNone(st["guide"])
        self.assertEqual({m["role"] for m in st["roles"]["missing"]}, {"guide", "anti_regression"})
        self.assertIn("ep kb-init", st["roles"]["missing"][0]["fix"])
        self.assertIn("主库里还没有说明书", self.kp.hook_probe("把这个沉淀进知识库")["text"])
        mr = self.kp.meta_review(30)
        self.assertIsNone(mr["sediment"]["guide_read_before_propose"])
        self.assertIn("还没有防退化通则", mr["how_to_revise"])
        fly = self.kp.flywheel(30)
        self.assertEqual(fly["meta_docs"], [])
        self.assertEqual(self.kp.stale_refs()["checked_docs"], [])
        # 配置里写错角色：说明指向不存在，不抛异常
        cfg["roles"] = {"guide": {"mount": "solo", "kb_id": "kb-nope-001"}}
        self.kp._save_config(cfg)
        miss = self.kp.roles()["missing"]
        self.assertTrue(any("不存在" in m["why"] for m in miss))


if __name__ == "__main__":
    unittest.main()
