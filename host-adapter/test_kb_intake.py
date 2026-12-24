"""沉淀入库前的程序检查、考题保护、纠正去重、好坏样例（全部虚构数据）。"""
import json
import unittest

import test_knowledge_plane as base
from lib import kb_intake as ki

RECEIPT = "\n\n## 沉淀回执\n\n1. 我该先备什么茶？\n2. 水温我该怎么定？\n3. 客人来早了我怎么办？\n\n什么情况算过时：换了茶具。\n\n沉淀日期：2026-12-24\n"
MATERIAL = "掌柜说，绿茶可能更适合下午喝。\n有些客人不喝浓茶。\n下周可能就要提交茶单了。\n"
BODY = "绿茶可能更适合下午。\n\n部分客人不喝浓茶。\n\n先备两种茶（整理时的建议）。" + RECEIPT


def check(**kw):
    return {"material": "", "limits": [{"quote": "绿茶可能更适合下午喝", "kept": "绿茶可能更适合下午"}],
            "mine": ["先备两种茶"], "deadlines": [], **kw}


class PureChecks(unittest.TestCase):
    def test_good_check_passes(self):
        self.assertEqual(ki.check_problems(BODY, check(), MATERIAL), [])
        self.assertEqual(ki.receipt_problems(BODY), [])

    def test_strengthened_claim_is_caught_even_with_reported_wording(self):
        body = "掌柜认为绿茶最适合下午。"
        out = ki.check_problems(body, check(mine=[], limits=[{"quote": "绿茶可能更适合下午喝", "kept": "掌柜认为绿茶最适合下午"}]), MATERIAL)
        self.assertTrue(any("说满了" in x for x in out), out)

    def test_invented_quote_unmarked_opinion_and_missing_sentence(self):
        out = ki.check_problems("绿茶可能更适合下午。要先涨价。" + "，" * 80, check(
            limits=[{"quote": "红茶可能更好", "kept": "绿茶可能更适合下午"}], mine=["要先涨价", "没写进去的话"]), MATERIAL)
        text = "；".join(out)
        for want in ("原文里找不到这句", "要标明", "成稿里找不到自己加的"):
            self.assertIn(want, text)

    def test_empty_limits_need_reason_and_bad_shapes_do_not_crash(self):
        self.assertTrue(any("none_reason" in x for x in ki.check_problems(BODY, check(limits=[]), None)))
        self.assertEqual(ki.check_problems(BODY, check(limits=[], none_reason="原文是操作步骤"), None), [])
        extra = check()["limits"] + [{"quote": "掌柜在场", "kept": "没这句"}]
        self.assertEqual(ki.check_problems(BODY, check(limits=extra), MATERIAL), [])  # 多列一条不带限定的，不退回
        self.assertTrue(ki.check_problems(BODY, check(limits=extra[1:]), MATERIAL))  # 只列这种等于没列
        for bad in (None, {}, {"limits": "x"}, {"limits": ["x"], "mine": None, "deadlines": 3}, {"_bad_json": True}):
            self.assertTrue(ki.check_problems(BODY, bad, None))
            ki.tell_user(bad, MATERIAL)

    def test_deadline_is_found_when_not_listed(self):
        self.assertTrue(any("提交茶单" in x for x in ki.tell_user(check(), MATERIAL)))
        self.assertEqual(ki.tell_user(check(deadlines=["下周可能就要提交茶单了"]), MATERIAL), ["下周可能就要提交茶单了"])

    def test_block_in_body_is_stripped(self):
        body, got = ki.split_check("正文\n\n```沉淀核对\n" + json.dumps(check(), ensure_ascii=False) + "\n```\n", None)
        self.assertEqual(body, "正文")
        self.assertEqual(got["mine"], ["先备两种茶"])
        self.assertTrue(ki.split_check("正文\n```沉淀核对\n{坏\n```", None)[1]["_bad_json"])

    def test_pick_examples_mixes_types_and_flags_repeats(self):
        rows = [{"id": str(i), "material_type": "录音", "mistake": "丢限定", "source": f"m{i % 2}", "bad": "b", "good": "g", "why": "w"} for i in range(6)]
        rows.append({"id": "z", "material_type": "论文", "mistake": "漏期限", "source": "m9", "bad": "b", "good": "g", "why": "w"})
        rows.insert(0, {**rows[0], "id": "old", "mistake": "范围放大"})
        self.assertEqual([r["id"] for r in ki.pick_examples(rows, limit=3)], ["z", "5", "old"])  # 每种毛病先各出一条
        self.assertEqual(ki.pick_examples(rows, "录音")[0]["id"], "5")
        self.assertEqual(len(ki.pick_examples(rows)), 8)
        self.assertEqual(ki.repeated_mistakes(rows), [{"mistake": "丢限定", "materials": 2}])


class Gate(unittest.TestCase):
    def setUp(self):
        base.KnowledgePlaneTest.setUp(self)
        cfg = self.kp.load_config()
        cfg["write"].update(intake_gate=True, auto_accept=True)
        self.assertTrue(self.kp.config_set(cfg)["ok"])
        base.write_guide(self.vault)
        base._git(self.vault, "add", "-A"); base._git(self.vault, "commit", "-qm", "guide")
        self.kp.index_build(vectors=False)
        self.mat = self.state / "材料.txt"
        self.mat.write_text(MATERIAL, encoding="utf-8")

    tearDown = base.KnowledgePlaneTest.tearDown

    def read_guide(self):
        return self.kp.read(kb_id="kb-meta-801", host="claude", check_id="c1")

    def test_refuses_before_writing_then_accepts_same_content(self):
        head = base._git(self.vault, "rev-parse", "HEAD").stdout
        r = self.kp.propose("备茶", "绿茶最适合下午。", host="claude")
        self.assertEqual((r["ok"], r["error"]), (False, "intake_incomplete"))
        self.assertTrue(any("没有读" in x for x in r["missing"]) and any("沉淀回执" in x for x in r["missing"]))
        self.assertEqual(base._git(self.vault, "rev-parse", "HEAD").stdout, head)  # 什么都没写
        self.read_guide()
        ok = self.kp.propose("备茶", BODY, host="claude", source_check=check(material=str(self.mat)))
        self.assertTrue(ok["applied"], ok)
        self.assertTrue(any("提交茶单" in x for x in ok["tell_user"]))  # 核对里漏列的期限，程序补上

    def test_block_fallback_is_not_stored(self):
        self.read_guide()
        body = BODY + "\n```沉淀核对\n" + json.dumps(check(), ensure_ascii=False) + "\n```\n"
        ok = self.kp.propose("备茶", body, host="claude")
        self.assertTrue(ok["applied"], ok)
        self.assertNotIn("沉淀核对", (self.vault / ok["target"]).read_text(encoding="utf-8"))

    def test_small_merge_only_needs_guide(self):
        self.read_guide()
        old = self.kp.parse_frontmatter((self.vault / "wiki/讲课方法.md").read_text(encoding="utf-8"))[1]
        self.assertTrue(self.kp.propose("补一句", old.strip() + "\n要短。", host="claude", target_kb_id="kb-20261213-002")["applied"])
        big = self.kp.propose("大改", old + "全新的一段内容，讲怎么安排练习与答疑，并且比原文长得多。" * 3, host="claude", target_kb_id="kb-20261213-002")
        self.assertEqual(big["error"], "intake_incomplete")

    def test_agent_cannot_touch_existing_questions(self):
        doc = [{"mount": "tv", "path": "wiki/讲课方法.md"}]
        self.kp.golden_save("讲课先讲什么", doc)
        self.kp.golden_save("旧题", [{"mount": "tv", "path": "wiki/已改名.md"}])
        rows = {g["query"]: g for g in self.kp._golden()}
        send = lambda ch, host="claude": self.kp.propose("改题", "理由足够长", host=host, explain="讲" * 90, config_changes=[ch])  # noqa: E731
        other = [{"mount": "tv", "path": "wiki/防退化通则.md"}]
        for ch in ({"op": "golden_remove", "id": rows["讲课先讲什么"]["id"]},
                   {"op": "golden_upsert", "case": {"query": "讲课先讲什么", "expect": other}},
                   {"op": "golden_upsert", "case": {"query": "讲课先讲什么", "no_answer": True}},
                   {"op": "golden_upsert", "case": {"query": "新留出题", "expect": doc, "split": "holdout"}}):
            with self.assertRaisesRegex(ValueError, "golden_protected"):
                send(ch)
        self.assertEqual(self.kp._golden(), list(rows.values()))
        self.assertTrue(send({"op": "golden_upsert", "case": {"query": "旧题", "expect": doc}})["applied"])  # 文档改名：可以改期望
        self.assertTrue(send({"op": "golden_upsert", "case": {"query": "新公开题", "expect": doc}})["applied"])
        self.assertEqual(len(self.kp._config_plan([{"op": "golden_remove", "id": rows["旧题"]["id"]}])["items"]), 1)  # 人工入口不受限

    def test_file_dropped_into_inbox_is_guarded_too(self):
        self.kp.golden_save("讲课先讲什么", [{"mount": "tv", "path": "wiki/讲课方法.md"}])
        gid = self.kp._golden()[0]["id"]
        (self.vault / "inbox/claude-绕过.md").write_text(
            "---\nid: kb-inbox-1\ntype: concept\nstatus: draft\nsources: []\nkind: config\n---\n# 绕过\n\n```json\n"
            + json.dumps({"changes": [{"op": "golden_remove", "id": gid}]}) + "\n```\n", encoding="utf-8")
        res = self.kp.inbox_autoapply(host="auto")
        self.assertIn("golden_protected", res["blocked"][0]["reason"])
        self.assertEqual(len(self.kp._golden()), 1)

    def test_added_easy_question_does_not_look_like_progress(self):
        self.kp.golden_save("没有这回事的题", [{"mount": "tv", "path": "wiki/不存在.md"}])
        self.kp.golden_run("一")
        self.kp.golden_save("经验库为什么会退化", [{"mount": "tv", "path": "wiki/防退化通则.md"}])
        r = self.kp.golden_run("二")
        self.assertEqual(r["hit_at_1"], 0.5)
        self.assertEqual((r["same_cases"]["cases"], r["same_cases"]["hit_at_1_was"], r["same_cases"]["hit_at_1_now"]), (1, 0, 0))

    def test_same_correction_counts_once(self):
        for i in range(3):
            self.kp._capture_correction_candidate("不对，茶要先温杯", "claude", f"c{i}", True)
        self.assertEqual(len(self.kp._read_jsonl(self.kp.CORRECTION_CANDIDATES_PATH)), 1)
        old = [{"text": "不对 A"}, {"text": "不对  A"}, {"text": None}, {"text": None}]  # 存量重复：读的时候去重
        self.assertEqual([r["times"] for r in self.kp._unique_corrections(old)], [2, 1, 1])

    def test_links_section_does_not_outrank_the_real_article(self):
        head = "---\nid: kb-20261213-09{n}\ntype: concept\nstatus: draft\nsources: []\n---\n# {t}\n\n"
        (self.vault / "wiki/泡茶水温.md").write_text(head.format(n=1, t="泡茶水温") + "绿茶用八十度的水。\n", encoding="utf-8")
        f = self.vault / "wiki/茶具收纳.md"
        f.write_text(head.format(n=2, t="茶具收纳") + "杯子倒扣晾干。\n\n## 关系\n\n- 上级：[[泡茶水温]]，讲青瓷釉色水温\n", encoding="utf-8")
        self.kp.index_build(vectors=False)
        hits = [i["path"] for i in self.kp.search("青瓷釉色", mode="lexical", host="test")["items"]]
        self.assertNotIn("wiki/茶具收纳.md", hits)  # 只在“关系”里提到，不算讲这件事
        self.assertIn("青瓷釉色", self.kp.read(path="wiki/茶具收纳.md", host="claude")["body"])
        for title in ("按新标准复查：茶具收纳", "茶具收纳：补现场三处", "更正日期"):
            self.assertTrue(self.kp.is_change_note(title), title)
        self.assertFalse(self.kp.is_change_note("茶杯怎么收"))

    def test_history_is_left_out_unless_asked(self):
        f = next((self.vault / "meta").glob("*.md"))
        f.write_text(base.GUIDE_DOC + "\n## 历史（已停用或合并的条目）\n\n- [g-01] （收窄前原文）旧说法。\n", encoding="utf-8")
        r = self.read_guide()
        self.assertIn("先查现状", r["body"])
        self.assertNotIn("旧说法", r["body"])
        self.assertIn("section", r["history"])
        self.assertIn("旧说法", self.kp.read(kb_id="kb-meta-801", section="历史", host="claude")["body"])
        self.assertIn("旧说法", f.read_text(encoding="utf-8"))  # 文件不动
        plain = self.vault / "wiki/普通.md"
        plain.write_text("---\nid: kb-1\ntype: concept\nstatus: draft\nsources: []\n---\n# 普通\n\n## 历史\n\n这段要看得到。\n", encoding="utf-8")
        self.assertIn("这段要看得到", self.kp.read(path="wiki/普通.md", host="claude")["body"])  # 没有编号条目的文档不受影响

    def test_examples_travel_with_the_guide(self):
        self.assertNotIn("examples", self.read_guide())
        row = {"bad": "绿茶最适合下午", "good": "绿茶可能更适合下午", "why": "丢了可能", "source": "虚构录音", "material_type": "录音", "mistake": "丢限定"}
        self.assertTrue(self.kp.sediment_example_add(**row, host="claude")["ok"])
        self.assertEqual(self.kp.sediment_example_add(**row, host="claude")["error"], "example_exists")
        self.assertEqual(self.read_guide()["examples"]["items"][0]["mistake"], "丢限定")
        self.assertNotIn("examples", self.kp.read(path="wiki/讲课方法.md", host="claude"))
        with self.assertRaisesRegex(ValueError, "example"):
            self.kp.sediment_example_add(**{**row, "good": row["bad"]}, host="claude")


if __name__ == "__main__":
    unittest.main()
