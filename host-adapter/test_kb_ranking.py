"""知识库检索排序：整篇级信号、草稿与外部库同权、原始材料让位、副本合并、改动说明不当别名、可回退到旧参数。"""
import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

# 这组值等于升级前的排序行为；线上要回退时把它写进配置的 retrieval 即可
LEGACY = {"lexical_weight": 0.55, "vector_weight": 0.45, "title_weight": 0, "doc_vector_weight": 0, "draft_weight": 0.85,
          "hide_globs": [], "distilled_first": 0, "copy_overlap": 0}


def fm(status="", sources=(), title="", body=""):
    head = "---\ntype: concept\n" + (f"status: {status}\n" if status else "") + "sources:" + ("\n" + "\n".join(f"  - {s}" for s in sources) if sources else " []")
    return f"{head}\n---\n# {title}\n\n{body}\n"


class KbRankingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.main, self.ext = base / "main", base / "ext"
        for d in (self.main / "wiki", self.main / "raw", self.main / "inbox/rejected", self.ext):
            d.mkdir(parents=True)
        self._old_root = os.environ.get("EVOLVING_PROFILE_STATE_ROOT")
        os.environ["EVOLVING_PROFILE_STATE_ROOT"] = str(base / "state")
        import lib.knowledge_plane as kp
        self.kp = importlib.reload(kp)
        self.kp._head_commit = lambda *a: ""
        # 垫底文档：标准化需要一批不相关的文档才有意义
        for n in range(12):
            (self.ext / f"垫底{n}.md").write_text(f"# 无关主题{n}\n\n" + f"潮汐 贝壳 沙滩 第{n}号 " * 5, encoding="utf-8")

    def tearDown(self):
        if self._old_root is None:
            os.environ.pop("EVOLVING_PROFILE_STATE_ROOT", None)
        else:
            os.environ["EVOLVING_PROFILE_STATE_ROOT"] = self._old_root
        self.tmp.cleanup()

    def setup_index(self, **retrieval):
        cfg = self.kp.load_config()
        cfg["mounts"] = [
            {"id": "main", "name": "main", "path": str(self.main), "role": "primary", "enabled": True, "include": ["**/*.md"], "exclude": []},
            {"id": "ext", "name": "ext", "path": str(self.ext), "role": "reference", "enabled": True, "include": ["**/*.md"], "exclude": []}]
        cfg["retrieval"].update({"vector_enabled": False, **retrieval})
        self.assertTrue(self.kp.config_set(cfg)["ok"])
        self.kp.index_build(vectors=False)

    def find(self, q, **kw):
        return self.kp.search(q, record=False, host="test", **{"limit": 10, **kw})["items"]

    def paths(self, q, **kw):
        return [i["path"] for i in self.find(q, **kw)]

    def test_accepted_draft_is_not_ranked_below_unlabelled_external_doc(self):
        body = "灯塔协议 的握手步骤。"
        (self.main / "wiki/甲.md").write_text(fm("draft", title="灯塔协议要点", body=body + "灯塔协议"), encoding="utf-8")
        (self.ext / "乙.md").write_text("# 灯塔协议报告\n\n" + body + "别的内容", encoding="utf-8")
        self.setup_index()
        items = self.find("灯塔协议握手")
        self.assertEqual(items[0]["path"], "wiki/甲.md")
        self.assertEqual(items[0]["tier"], "draft")  # 不降权，但草稿标注照旧

    def test_pending_proposal_ranks_below_accepted_and_rejected_is_hidden(self):
        for rel in ("wiki/正式.md", "inbox/新提案.md", "inbox/rejected/被拒.md"):
            (self.main / rel).write_text(fm("draft", title="灯塔协议", body="灯塔协议 的握手步骤。"), encoding="utf-8")
        self.setup_index(copy_overlap=0)
        got = self.paths("灯塔协议握手")
        self.assertLess(got.index("wiki/正式.md"), got.index("inbox/新提案.md"))
        self.assertNotIn("inbox/rejected/被拒.md", got)
        self.assertIn("inbox/rejected/被拒.md", self.paths("灯塔协议握手", include_archived=True))

    def test_title_match_beats_passing_mention(self):
        (self.main / "wiki/专讲.md").write_text(fm("active", title="灯塔协议握手", body="先发起再确认，两步完成，细节见下。" * 6), encoding="utf-8")
        (self.ext / "顺带.md").write_text("# 杂记\n\n灯塔协议握手 灯塔协议握手 顺带提到。", encoding="utf-8")
        self.setup_index(title_weight=0)
        self.assertEqual(self.paths("灯塔协议握手")[0], "顺带.md")
        self.kp.config_set({"retrieval": {"title_weight": 3.0}})
        self.assertEqual(self.paths("灯塔协议握手")[0], "wiki/专讲.md")

    def test_distilled_article_goes_before_its_raw_source(self):
        (self.main / "raw/报告.md").write_text("# 灯塔协议握手调研\n\n" + "灯塔协议握手 " * 12, encoding="utf-8")
        (self.main / "wiki/整理.md").write_text(fm("draft", ["报告原文：raw/报告.md（已归档）"], "协议怎么握手", "灯塔协议 先发起再确认。"), encoding="utf-8")
        (self.ext / "弱相关.md").write_text("# 海边见闻\n\n" + "路过一座灯塔。" + "潮汐 贝壳 沙滩 " * 30, encoding="utf-8")  # 分数零点由它垫着
        self.setup_index(archive_weight=1.0, distilled_first=0)
        self.assertEqual(self.paths("灯塔协议握手")[:2], ["raw/报告.md", "wiki/整理.md"])
        self.kp.config_set({"retrieval": {"distilled_first": 0.1}})
        self.assertEqual(self.paths("灯塔协议握手")[:2], ["wiki/整理.md", "raw/报告.md"])
        # 相关度差太多时不硬提；明确要看归档材料时也不调换
        self.kp.config_set({"retrieval": {"distilled_first": 0.999}})
        self.assertEqual(self.paths("灯塔协议握手")[0], "raw/报告.md")
        self.kp.config_set({"retrieval": {"distilled_first": 0.1}})
        self.assertEqual(self.paths("灯塔协议握手", include_archived=True)[0], "raw/报告.md")

    def test_copies_share_one_slot_and_stay_listed(self):
        para = "灯塔协议握手分三步：先由值班员发出信号，再由船长核对编号，最后双方在日志上签字并且互相复述一遍，任何一步缺失都要从头再来；夜间与大雾天气另加一次口头确认，并把时间写到分钟。"
        for n in (1, 2, 3):
            (self.ext / f"合集{n}.md").write_text(f"# 合集{n}\n\n{para}", encoding="utf-8")
        (self.main / "wiki/另一篇.md").write_text(fm("active", title="灯塔", body="灯塔协议的历史沿革。"), encoding="utf-8")
        self.setup_index()
        items = self.find("灯塔协议握手分三步")
        decks = [i for i in items if i["path"].startswith("合集")]
        self.assertEqual(len(decks), 1)
        self.assertEqual(len(decks[0]["also_in"]), 2)
        self.assertEqual({decks[0]["path"], *(x.split(":", 1)[1] for x in decks[0]["also_in"])}, {"合集1.md", "合集2.md", "合集3.md"})
        self.assertEqual(items[1]["path"], "wiki/另一篇.md")
        self.kp.config_set({"retrieval": {"copy_overlap": 0}})
        again = self.find("灯塔协议握手分三步")
        self.assertEqual(sum(i["path"].startswith("合集") for i in again), 3)
        self.assertFalse(any("also_in" in i for i in again))

    def test_same_relative_path_in_two_mounts_both_returned(self):
        (self.main / "README.md").write_text("# 灯塔协议\n\n主库里的说明。", encoding="utf-8")
        (self.ext / "README.md").write_text("# 灯塔协议\n\n外部库里另写的一份介绍。", encoding="utf-8")
        self.setup_index()
        got = {(i["mount"], i["path"]) for i in self.find("灯塔协议")}
        self.assertLessEqual({("main", "README.md"), ("ext", "README.md")}, got)

    def test_change_note_title_is_not_an_alias(self):
        kp = self.kp
        self.assertTrue(kp.is_change_note("某某篇：单源边界里补上 raw 里的报告原文"))
        self.assertFalse(kp.is_change_note("方法论文档怎么自我修订而不越改越差"))
        note, name = "某某篇：注明报告原文已归档在 raw/", "灯塔怎么握手"
        from lib import kb_governance as gov
        self.setup_index()
        self.assertFalse(gov._alias_add(kp, "main", "a.md", note, "mg-1"))
        self.assertTrue(gov._alias_add(kp, "main", "a.md", name, "mg-2"))

    def test_doc_vector_prefers_whole_document_on_topic(self):
        import numpy as np
        mat = np.asarray([[1, 0], [0, 1], [0, 1], [0.9, 0.1], [0.9, 0.1]], dtype="float32")
        sims = self.kp._doc_vector_sims(np, mat, [7, 7, 7, 9, 9], np.asarray([1, 0], dtype="float32"))
        self.assertGreater(sims[9], sims[7])  # 7 号有一块完全命中，但整篇不是讲这个
        self.assertAlmostEqual(sims[9], 0.9 / (0.82 ** 0.5), places=4)

    def test_vector_path_and_legacy_settings_still_work(self):
        import numpy as np
        vocab = ["灯塔", "协议", "潮汐", "贝壳"]
        self.kp._encode = lambda texts, cfg, kind: [np.asarray([t.count(w) + 0.01 for w in vocab], dtype="float32")
                                                    / np.linalg.norm([t.count(w) + 0.01 for w in vocab]) for t in texts]
        (self.main / "wiki/甲.md").write_text(fm("draft", title="灯塔协议", body="灯塔协议的步骤。"), encoding="utf-8")
        for extra in ({}, LEGACY, {"fusion": "rrf"}):
            self.setup_index(vector_enabled=True, **extra)
            self.kp.index_build(full=True, vectors=True)
            res = self.kp.search("灯塔协议", record=False, host="test")
            self.assertEqual(res["retrieval"]["vector"], "ok", extra)
            self.assertEqual(res["items"][0]["path"], "wiki/甲.md", extra)
            self.assertLessEqual({"kb_id", "mount", "path", "title", "tier", "heading", "text", "tokens", "scores", "matched_terms"}, set(res["items"][0]))


if __name__ == "__main__":
    unittest.main()
