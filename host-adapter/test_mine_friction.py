"""mine-friction.py：保守判定、三类事件、稳定编号、写入不重复。"""
import importlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "lib"))


def _load():
    spec = importlib.util.spec_from_file_location("mine_friction", HERE / "mine-friction.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mf = _load()


def _rollout(path: Path, host: str, sid: str, rows: list, cwd: str = "/tmp/x", **meta):
    """rows: [(role, iso_ts, text)]"""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [{"timestamp": rows[0][1], "type": "session_meta", "payload": {"id": sid, "cwd": cwd, "originator": host, "source": host, **meta}}]
    for role, ts, text in rows:
        kind = "input_text" if role == "user" else "output_text"
        lines.append({"timestamp": ts, "type": "response_item",
                      "payload": {"type": "message", "role": role, "content": [{"type": kind, "text": text}]}})
    path.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines), encoding="utf-8")
    return path


def _plain(path):
    return Path(path).open("rb")


class CorrectionRuleTest(unittest.TestCase):
    def test_explicit_corrections_are_quoted_verbatim(self):
        for text, pattern in [
            ("你给我讲解样例题库这个事儿本身的窍门用EP知识库了吗", "kb_asked"),
            ("我觉得不应该有这种需要我在终端输入命令才会生效的。它可以都走审核与撤销。", "should_not"),
            ("我说的AI库只是培训资料里的，你别扩大了搞错了", "wrong"),
            ("你根本就没用上啊？你为什么没有用到呢？", "missed"),
            ("然后，你那个MD文件写得也有问题，这种流程我看不懂。", "redo"),
        ]:
            hit = mf.find_correction(text)
            self.assertIsNotNone(hit, text)
            self.assertEqual(hit["pattern"], pattern, text)
            self.assertIn(hit["quote"], text)  # 逐字摘出，不改写

    def test_not_corrections(self):
        for text in [
            "不应该让他强行读吗？",                       # 反问
            "都重做了吗？",                               # 询问进度
            "行，那你改写一下这3章的内容",                 # 采纳建议
            "是不是这个意思？",                           # 确认理解
            "我刚才说错了，应该是第三章",                   # 用户自己改口
            "豆包说的不对，它把日期搞错了",                 # 批评第三方
            "他那篇文档写错了好几处",                       # 批评第三方
            "不要再加图了，改成表格吧",                     # 临时改需求
            "他原话是“你这个不对”，我没同意",               # 引号里的转述
            "如果不对的话你告诉我",                         # 假设
        ]:
            self.assertIsNone(mf.find_correction(text), text)

    def test_pasted_logs_and_injected_blocks_are_not_the_users_words(self):
        raw = ("帮我看下这个报错\n```\nTraceback (most recent call last):\n  File \"a.py\", line 3\nValueError: 不对 错了\n```\n"
               "<system-reminder>你忘了 不应该</system-reminder>\n2026-12-13 10:00:01 ERROR 又没连上")
        words, pasted = mf.own_words(raw)
        self.assertTrue(pasted)
        self.assertEqual(words, "帮我看下这个报错")
        self.assertIsNone(mf.find_correction(words))

    def test_paste_only_message_is_the_users_turn(self):
        words, _ = mf.own_words('<pasted_content id="5828">\n你这个说得太简单了\n</pasted_content id="5828">')
        self.assertEqual(words, "你这个说得太简单了")

    def test_relevance_needs_the_library_named_by_the_user(self):
        self.assertTrue(mf.kb_related("你怎么没查知识库", "跟我说说样例题库"))
        self.assertFalse(mf.kb_related("这个说明书写得不对", "帮我写方案"))                     # 弱词，不在库目录里
        self.assertTrue(mf.kb_related("这次沉淀得不对", "", "/kb/示例库/wiki", ("/kb/示例库",)))
        self.assertFalse(mf.kb_related("你这知识库怎么还没更新啊", "现在 Foo-9 都出了"))            # 指模型自己的知识
        self.assertFalse(mf.kb_related("不对", "给学生搭一个知识库要多少钱"))                     # 给客户做的产品


class MiningTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _mine(self, roots):
        return mf.mine(mf.iter_sessions(roots, opener=_plain), births={"g-04": "2026-12-13"})

    def test_three_event_classes_and_skips(self):
        c = self.base / "claude"
        _rollout(c / "rollout-2026-12-13T20-00-00-aaaaaaaa-0000-0000-0000-000000000001.jsonl", "claude", "s1", [
            ("user", "2026-12-14T04:00:00Z", "样例页面保存好了，你跟我说说这个样例题库是做什么用的"),
            ("assistant", "2026-12-14T04:01:00Z", "抱歉我之前说错了。样例题库是一组固定考题。"),   # AI 自己道歉不是证据
            ("user", "2026-12-14T04:05:00Z", "你给我讲解样例题库这个事儿本身的窍门用EP知识库了吗"),
            ("assistant", "2026-12-14T04:06:00Z", "没有，我现在去读。"),
            ("user", "2026-12-14T04:20:00Z", "知识库里关于检索评测的文档有哪些要点"),
            ("assistant", "2026-12-14T04:21:00Z", "有三点。"),
            ("user", "2026-12-14T04:23:00Z", "知识库里检索评测那篇文档的要点有哪些"),              # 换说法重问
            ("assistant", "2026-12-14T04:24:00Z", "要点如下。"),
        ])
        _rollout(c / "rollout-2026-12-13T21-00-00-aaaaaaaa-0000-0000-0000-000000000002.jsonl", "claude", "s2", [
            ("user", "2026-12-14T05:00:00Z", "只回复 OK"), ("assistant", "2026-12-14T05:00:01Z", "OK"),
            ("user", "2026-12-14T05:01:00Z", "你怎么没查知识库")])                                 # 探针会话：整段跳过
        _rollout(c / "rollout-2026-12-13T22-00-00-aaaaaaaa-0000-0000-0000-000000000003.jsonl", "claude", "s3", [
            ("user", "2026-12-14T06:00:00Z", "帮我写个方案"), ("assistant", "2026-12-14T06:01:00Z", "写好了"),
            ("user", "2026-12-14T06:02:00Z", "不对，重写")])                                       # 与知识库无关：跳过
        a = self.base / "antigravity"
        _rollout(a / "rollout-2026-12-13T20-30-00-bbbbbbbb-0000-0000-0000-000000000001.jsonl", "antigravity", "s4", [
            ("user", "2026-12-14T04:30:00Z", "知识库里关于检索评测的文档有哪些要点，给我列一下"),  # 04:24 claude 答完后 6 分钟
            ("assistant", "2026-12-14T04:31:00Z", "如下。")])
        _rollout(a / "rollout-2026-12-13T19-00-00-bbbbbbbb-0000-0000-0000-000000000002.jsonl", "antigravity", "s5", [
            ("user", "2026-12-14T03:59:30Z", "样例页面保存好了，你跟我说说这个样例题库是做什么用的，知识库里怎么说"),
            ("assistant", "2026-12-14T04:10:00Z", "……")])                                          # 并行发问（对方还没答完）：不算
        events, scan = self._mine({"claude": [c], "antigravity": [a]})
        by_class = {}
        for e in events:
            by_class.setdefault(e["class"], []).append(e)
        self.assertEqual(scan["skipped"], {"probe_prompt": 1})
        self.assertEqual(len(by_class["correction"]), 1)
        corr = by_class["correction"][0]
        self.assertEqual(corr["quote"], "你给我讲解样例题库这个事儿本身的窍门用EP知识库了吗")
        self.assertEqual((corr["host"], corr["session"], corr["at"][:10]), ("claude", "s1", "2026-12-13"))  # 按本机时区的日期
        self.assertTrue(corr["ai_apologized_before"])
        self.assertEqual(len(by_class["rephrase"]), 1)
        self.assertGreaterEqual(by_class["rephrase"][0]["similarity"], mf.SIMILAR_JACCARD)
        self.assertEqual(len(by_class["cross_host"]), 1)
        x = by_class["cross_host"][0]
        self.assertEqual((x["host"], x["then_host"]), ("claude", "antigravity"))
        # 稳定编号：再跑一遍，编号完全一致
        again, _ = self._mine({"claude": [c], "antigravity": [a]})
        self.assertEqual([e["id"] for e in events], [e["id"] for e in again])

    def test_diagnosis_looks_only_at_request_and_answer(self):
        births = {"g-04": "2026-12-13", "g-07": "2026-12-13", "g-12": "2026-12-13"}
        mf.set_rule_hints([(["g-04", "g-07", "g-12"], mf.TOPIC_HINTS[0])])  # 条目线索由各库自己的说明书派生，这里用虚构编号
        d = mf.diagnose("查一下知识库里有没有讲 RAG 的", "RAG 是检索增强生成。", "2026-12-14", births)
        self.assertEqual(d["diagnosis"], "not_followed")
        self.assertIn("g-04", d["rules"])
        d = mf.diagnose("查一下知识库里有没有讲 RAG 的", "RAG 是检索增强生成。", "2026-12-01", births)
        self.assertEqual(d["diagnosis"], "rule_missing")          # 当时条目还没入库
        d = mf.diagnose("查一下知识库里有没有讲 RAG 的", "我用 kb_search 查了，命中两篇。", "2026-12-14", births)
        self.assertEqual(d["diagnosis"], "rule_wrong")            # 照做了仍不对：留给人核对
        self.assertEqual(mf.diagnose("继续", "好的。", "2026-12-14", births)["diagnosis"], "not_rule")
        self.assertEqual(mf.diagnose("帮我订明天去天津的车票", "订好了。", "2026-12-14", births)["diagnosis"], "rule_missing")


class WriteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.vault = base / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        (self.vault / "wiki/a.md").write_text("---\nid: kb-20261213-001\ntype: rule\nstatus: active\nsources: []\n---\n# a\n", encoding="utf-8")
        for args in (["init", "-q"], ["config", "user.email", "t@example.invalid"], ["config", "user.name", "t"], ["add", "-A"],
                     ["commit", "-qm", "init"]):
            subprocess.run(["git", "-C", str(self.vault), *args], check=True, capture_output=True)
        os.environ["EVOLVING_PROFILE_STATE_ROOT"] = str(base / "state")
        import lib.knowledge_plane as kp
        self.kp = importlib.reload(kp)
        cfg = self.kp.load_config()
        cfg["mounts"] = [{"id": "tv", "name": "tv", "path": str(self.vault), "role": "primary", "enabled": True,
                          "include": ["**/*.md"], "exclude": [], "readonly_dirs": ["raw/"], "health_cmd": ""}]
        self.assertTrue(self.kp.config_set(cfg)["ok"])

    def tearDown(self):
        os.environ.pop("EVOLVING_PROFILE_STATE_ROOT", None)
        self.tmp.cleanup()

    def _event(self, eid, host, at, cls="correction", quote="你怎么没查知识库就直接讲了"):
        return {"id": eid, "class": cls, "host": host, "session": "s-" + eid, "at": at, "quote": quote, "rules": [], "diagnosis": "rule_missing"}

    def _notes(self):
        return mf.read_jsonl(self.vault / self.kp.NOTES_LOG)

    def test_write_is_idempotent_and_only_confirmed(self):
        events = [self._event("f-0000000001", "claude", "2026-12-13T20:26:00-08:00"),
                  self._event("f-0000000002", "antigravity", "2026-12-14T08:12:00-08:00", quote="这次沉淀到知识库的内容你根本没用上"),
                  self._event("f-0000000003", "claude", "2026-12-15T09:00:00-08:00", quote="知识库那条规则写得不对"),
                  self._event("f-0000000004", "codex", "2026-12-15T10:00:00-08:00", cls="cross_host", quote="知识库里怎么说的")]
        events[3]["then_host"] = "claude"
        verdicts = {
            "f-0000000001": {"event": "f-0000000001", "verdict": "confirm", "rules": ["g-32"], "diagnosis": "rule_missing",
                             "text": "讲解类请求没有先读知识库里的讲解方法"},
            "f-0000000002": {"event": "f-0000000002", "verdict": "confirm", "rules": ["g-32"], "diagnosis": "rule_missing"},
            "f-0000000003": {"event": "f-0000000003", "verdict": "reject", "reason": "批评第三方"},
            "f-0000000004": {"event": "f-0000000004", "verdict": "hold", "reason": "归不到条目"},
            "f-00000000ff": {"event": "f-00000000ff", "verdict": "confirm"},  # 候选里没有这个事件
        }
        first = mf.write_confirmed(events, verdicts, self.kp, existing=[])
        self.assertEqual(len(first["written"]), 2, first)
        self.assertEqual([f["event"] for f in first["failed"]], ["f-00000000ff"])
        notes = self._notes()
        self.assertEqual(len(notes), 2)
        n = next(x for x in notes if x["event"] == "f-0000000001")
        self.assertEqual((n["kind"], n["source"], n["host"], n["diagnosis"]), ("correction", "agent", "claude", "rule_missing"))
        self.assertEqual(n["occurred_at"], "2026-12-13T20:26:00-08:00")
        self.assertIn("你怎么没查知识库就直接讲了", n["evidence"])    # 用户原话
        self.assertIn("s-f-0000000001", n["evidence"])                  # 会话出处
        # 裁决可以把原话摘得更完整，但不是逐字出自用户那句话的会被拒绝
        e5 = {**self._event("f-0000000005", "claude", "2026-12-12T09:00:00-08:00", quote="你没查知识库"),
              "user_text": "这个讲法不行。 你没查知识库 就直接讲了，术语一堆。"}
        bad = mf.write_confirmed([e5], {e5["id"]: {"event": e5["id"], "verdict": "confirm", "quote": "你根本没查知识库"}}, self.kp, existing=[])
        self.assertIn("verdict_quote_not_verbatim", bad["failed"][0]["error"])
        self.assertEqual(mf.build_note(e5, {"quote": "你没查知识库 就直接讲了，术语一堆。"})["evidence"].count("就直接讲了"), 1)
        second = mf.write_confirmed(events, verdicts, self.kp, existing=self._notes())
        self.assertEqual(len(second["written"]), 0)
        self.assertEqual(len(second["skipped_existing"]), 2)
        self.assertEqual(len(self._notes()), 2)
        # 没带现有信号表也不会重复：meta_note 自己按事件编号去重
        third = mf.write_confirmed(events, verdicts, self.kp, existing=[])
        self.assertEqual((len(third["written"]), len(third["skipped_existing"])), (0, 2))
        self.assertEqual(len(self._notes()), 2)

    def test_stats_fold_into_evidence_units_by_occurrence_day(self):
        events = [self._event("f-0000000001", "claude", "2026-12-13T20:26:00-08:00"),
                  self._event("f-0000000002", "claude", "2026-12-13T22:00:00-08:00", quote="知识库又没用上"),   # 同宿主同一天：不重复计
                  self._event("f-0000000003", "antigravity", "2026-12-14T08:12:00-08:00", quote="知识库里提炼的风格你没用上"),
                  self._event("f-0000000004", "codex", "2026-12-15T10:00:00-08:00", quote="知识库的说明书你没读")]
        verdicts = {e["id"]: {"event": e["id"], "verdict": "confirm", "rules": ["g-32"], "diagnosis": "rule_missing"} for e in events[:3]}
        verdicts["f-0000000004"] = {"event": "f-0000000004", "verdict": "reject"}
        st = mf.stats(events, verdicts, [], self.kp)
        r = st["rules"]["g-32"]
        self.assertEqual((r["units"], r["days"], r["hosts"], r["score"]), (2, 2, 2, 4.0))
        self.assertTrue(r["add_ready"])
        self.assertEqual((st["confirmed"], st["rejected"], st["precision_on_reviewed"]), (3, 1, 0.75))
        # 多数是“没照做”时，分数够也不算够新增门槛
        for v in list(verdicts.values())[:3]:
            v["diagnosis"] = "not_followed"
        r = mf.stats(events, verdicts, [], self.kp)["rules"]["g-32"]
        self.assertTrue(r["compliance_majority"])
        self.assertFalse(r["add_ready"])
        self.assertTrue(r["narrow_ready"])
        # 写入后再算，结果一样（已写入的不重复计）
        mf.write_confirmed(events, verdicts, self.kp, existing=[])
        r2 = mf.stats(events, verdicts, self._notes(), self.kp)["rules"]["g-32"]
        self.assertEqual((r2["units"], r2["score"]), (2, 4.0))

    def test_event_already_noted_before_cold_start_is_recognised(self):
        old = self.kp.meta_note("讲解样例题库时既没读评测调研也没读讲解协议，凭记忆讲成术语墙", kind="correction", rules=["g-38"], host="claude",
                                evidence="用户原话要点：给我讲解这个事儿本身的技巧用 EP 知识库了吗")
        today = self._notes()[0]["at"][:10]
        e = self._event("f-0000000009", "claude", today + "T10:00:00-08:00", quote="你给我讲解样例题库这个事儿本身的窍门用EP知识库了吗")
        self.assertEqual(mf.already_noted(e, self._notes()), old["id"])
        res = mf.write_confirmed([e], {e["id"]: {"event": e["id"], "verdict": "confirm"}}, self.kp, existing=self._notes())
        self.assertEqual(len(res["skipped_existing"]), 1)
        self.assertEqual(len(self._notes()), 1)
        other = self._event("f-000000000a", "codex", today + "T10:00:00-08:00", quote="你给我讲解样例题库这个事儿本身的窍门用EP知识库了吗")
        self.assertEqual(mf.already_noted(other, self._notes()), "")   # 另一个宿主上的同一句话是独立证据


if __name__ == "__main__":
    unittest.main()


class AgentEnvelopeTest(unittest.TestCase):
    """子代理交回报告的信封不是用户发言（整条只有信封的回合不算；信封外的用户原话照常保留）。"""

    def setUp(self):
        import friction_rules
        self.fr = friction_rules

    def test_envelope_only_turn_is_automated(self):
        turn = '<agent-message from="a1b2c3">\n[Subagent hand-back] 不对，你没有读说明书，重来。\n</agent-message>'
        self.assertTrue(self.fr.is_automated_turn(turn))
        self.assertEqual(self.fr.own_words(turn)[0], "")

    def test_envelope_with_system_reminder_still_automated(self):
        turn = '<system-reminder>x</system-reminder>\n<agent-message from="z">不对，重来</agent-message>\n'
        self.assertTrue(self.fr.is_automated_turn(turn))

    def test_user_words_outside_envelope_kept(self):
        turn = '<agent-message from="z">报告：已完成。</agent-message>\n不对，你没有按说明书来'
        self.assertFalse(self.fr.is_automated_turn(turn))
        words, _ = self.fr.own_words(turn)
        self.assertIn("不对", words)
        self.assertNotIn("报告", words)

    def test_plain_user_turn_not_automated(self):
        self.assertFalse(self.fr.is_automated_turn("不对，你没有读说明书"))
