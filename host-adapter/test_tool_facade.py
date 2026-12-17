"""T3 四入口：逐工具等价性（30 个旧工具各构造一次调用，新入口用对应参数得到同一批 id）、统一结构、参数校验。"""
import base64
import json
import unittest

from lib import tool_facade as f
from lib.tool_facade_surface import LEGACY_MAP

MEM = "11111111-2222-3333-4444-555555555555"
RID = "99999999-8888-7777-6666-555555555555"
SIGNALS = {"plan": {"recommended_route": "recall", "memory_policy": {"history_allowed": True}, "focus_terms": []},
           "process": {}, "coverage": None}


def fake_result(tool, args):
    """每个旧工具一份形状真实、内容虚构的结果。"""
    if tool in ("user_recall", "user_research", "read_research"):
        return {"research_id": RID, "next_offset": 2 if tool != "read_research" else None,
                "memories": [{"id": MEM, "text": "虚构候选一", "confidence": "high", "mentioned_at": "2026-11-02"},
                             {"id": "22222222-2222-3333-4444-555555555555", "text": "虚构候选二", "relevance_level": "weak",
                              "superseded_by": "x", "source_authority": "user_statement"}]}
    if tool == "find_sources":
        return {"items": [{"chunk_id": "c1", "document_id": "d1", "span_start": 0, "span_end": 4, "text": "原话"},
                          {"chunk_id": "c2", "anchor_memory_id": MEM, "span_start": 3, "span_end": 6, "text": "原话二"}],
                "next_cursor": "80"}
    if tool == "ep_exhaustive_search":
        return {"work_ledger": {"returned": 1, "total_matched": 3, "next_offset": 1,
                                "items": [{"session_id": "s-1", "user_request": "做了某事", "started_at": "2026-11-03"}]},
                "memory_units": {"returned": 1, "total_matched": 1, "items": [{"id": MEM, "text": "单元", "fact_type": "world"}]},
                "summaries": {"returned": 0, "items": []}, "artifacts": {"returned": 0, "items": []}}
    if tool in ("user_preference", "read_preference", "refresh_runtime_guidance"):
        return {"included": [{"id": "codex-60d:abc", "text": "虚构偏好", "revision": "sha256:1"}],
                "stable_profile": [{"id": "starter:1", "text": "稳定参考"}], "deferred": [{"id": "later:1"}]}
    if tool in ("agent_recall", "agent_research"):
        return {"records": [{"process_memory_id": "pm_1", "text": "虚构过程", "relevance_level": "strong"}],
                "next_offset": None, "total_count": 1, "workspace_id": "w"}
    if tool == "search_scenario_summary":
        return {"items": [{"scenario_id": "session:abc", "navigation_title": "某次会话", "relevance_level": "medium"}]}
    if tool == "kb_search":
        return {"items": [{"kb_id": "kb-x-001", "mount": "main", "path": "wiki/a.md", "title": "规则", "snippet": "片段"},
                          {"mount": "m2", "path": "b.md", "title": "无编号"}], "confidence": {"low": False}}
    if tool in ("catalog_search", "catalog_list"):
        return {"items": [{"topic_id": "domain:t1", "title": "主题", "abstract": "摘要"}], "coverage_totals": {"returned": 1}}
    if tool == "personal_record_search":
        return {"records": [{"record_id": "r1", "field": "plate", "value": "虚构", "record_type": "vehicle"}]}
    if tool == "rag_search":
        return {"items": [{"id": "rag:/x.md:0", "text": "外部片段", "relevance_level": "strong"}]}
    if tool == "read_source":
        return {"memory": {"id": args["memory_id"], "type": "world"}, "source": {"text": "原文", "next_offset": None}}
    if tool == "read_agent_process_memory":
        return {"status": "observed", "record": {"process_memory_id": args["process_memory_id"], "text": "过程正文"}}
    if tool == "read_scenario_summary":
        return {"status": "found", "scenario_id": args.get("scenario_id"), "summary": "纪要"}
    if tool == "read_preference_unit":
        return {"status": "found", "unit": {"id": args["id"], "text": "单元正文", "revision": args.get("revision")}}
    if tool == "catalog_read":
        return {"status": "found", "topic": {"title": "主题", "overview": "概览"}}
    if tool == "kb_read":
        return {"text": "全文", "title": "文档", "kb_id": args.get("kb_id")}
    if tool in ("kb_status", "kb_reflect", "kb_ledger", "read_memory_instructions", "memory_check", "scenario_gate"):
        return {"ok": True, "tool": tool}
    if tool in ("kb_propose", "kb_note"):
        return {"ok": True, "kb_id": "kb-new"}
    return {"status": "found"}


class FakeBackend(dict):
    def __init__(self):
        super().__init__()
        self.calls = []
        for name in list(LEGACY_MAP) + ["chunk_read", "personal_record_read", "route_receipt"]:
            self[name] = self._make(name)

    def _make(self, name):
        def call(args):
            self.calls.append((name, dict(args)))
            return json.loads(json.dumps(fake_result(name, args)))
        return call

    def called(self, name):
        return [a for n, a in self.calls if n == name]


def ids_of(value, via):
    """该通道返回的 id（含跨通道合并后记在 also_via 里的、移进 history[] 的已被取代旧值）。"""
    rows = list(value["items"]) + list(value.get("history") or [])
    return [i["id"] for i in rows if i["via"] == via or via in (i.get("also_via") or [])]


# (旧工具, 旧调用参数, 新入口, 新入口参数)：旧工具能做的查询，新入口用对应参数一样能做
EQUIVALENCE = [
    ("user_recall", {"query": "q", "as_of": "2026-11-01", "include_superseded": True},
     "ep_find", {"query": "q", "kinds": ["fact"], "mode": "point", "as_of": "2026-11-01", "include_superseded": True}),
    ("user_research", {"query": "q", "facets": ["a", "b"]}, "ep_find", {"query": "q", "kinds": ["fact"], "exhaustive": True, "facets": ["a", "b"]}),
    ("ep_exhaustive_search", {"start_date": "2026-11-01", "end_date": "2026-11-30", "group_by": "session"},
     "ep_find", {"kinds": ["fact"], "mode": "inventory", "time_range": "2026-11-01..2026-11-30", "options": {"fact": {"group_by": "session"}}}),
    ("find_sources", {"terms": ["原话"], "role": "user"}, "ep_find", {"terms": ["原话"], "kinds": ["fact"], "options": {"fact": {"role": "user"}}}),
    ("user_preference", {"task": {"objective": "q", "current_user_message": "q"}}, "ep_find", {"query": "q", "kinds": ["preference"]}),
    ("agent_recall", {"query": "q"}, "ep_find", {"query": "q", "kinds": ["process"]}),
    ("agent_research", {"query": "q", "facets": ["a"]}, "ep_find", {"query": "q", "kinds": ["process"], "exhaustive": True, "facets": ["a"]}),
    ("search_scenario_summary", {"query": "q", "context_type": "session"}, "ep_find",
     {"query": "q", "kinds": ["scenario"], "scope": {"context_type": "session"}}),
    ("catalog_search", {"query": "q"}, "ep_find", {"query": "q", "kinds": ["catalog"]}),
    ("catalog_list", {}, "ep_find", {"kinds": ["catalog"]}),
    ("kb_search", {"query": "q", "mounts": ["main"]}, "ep_find", {"query": "q", "kinds": ["kb"], "scope": {"mounts": ["main"]}}),
    ("personal_record_search", {"query": "q"}, "ep_find", {"query": "q", "kinds": ["record"]}),
    ("rag_search", {"query": "q"}, "ep_find", {"query": "q", "kinds": ["rag"]}),
    ("read_source", {"memory_id": MEM, "scope": "document"}, "ep_read", {"id": MEM, "section": "document"}),
    ("read_research", {"research_id": RID, "offset": 8}, "ep_read", {"id": "research:" + RID, "cursor": 8}),
    ("read_agent_process_memory", {"process_memory_id": "pm_1"}, "ep_read", {"id": "pm_1"}),
    ("read_scenario_summary", {"scenario_type": "session", "scenario_id": "session:abc", "tier": "full"},
     "ep_read", {"id": "session:abc", "section": "full"}),
    ("read_preference_unit", {"id": "codex-60d:abc", "revision": "r2"}, "ep_read", {"id": "pref:codex-60d:abc", "section": "r2"}),
    ("read_preference", {}, "ep_read", {"id": "pref:all"}),
    ("catalog_read", {"topic_id": "domain:t1"}, "ep_read", {"id": "topic:domain:t1"}),
    ("kb_read", {"kb_id": "kb-x-001", "section": "规则"}, "ep_read", {"id": "kb-x-001", "section": "规则"}),
    ("refresh_runtime_guidance", {"runtime_event": {"failure": "timeout"}}, "ep_status",
     {"topic": "runtime", "runtime_event": {"failure": "timeout"}, "task": "恢复"}),
    ("kb_status", {}, "ep_status", {"topic": "kb"}),
    ("kb_reflect", {"days": 7}, "ep_status", {"topic": "kb_reflect", "options": {"days": 7}}),
    ("read_memory_instructions", {}, "ep_status", {"topic": "instructions"}),
    ("memory_check", {"full_prompt": "q"}, "ep_status", {"topic": "route", "query": "q"}),
    ("scenario_gate", {"prompt": "q", "current_context_sufficient": False}, "ep_status",
     {"topic": "scenario_gate", "options": {"prompt": "q", "current_context_sufficient": False}}),
    ("kb_propose", {"title": "t", "body": "b"}, "ep_write", {"target": "kb_propose", "payload": {"title": "t", "body": "b"}}),
    ("kb_note", {"text": "t", "kind": "gap"}, "ep_write", {"target": "kb_note", "payload": {"text": "t", "kind": "gap"}}),
    ("kb_ledger", {"action": "label", "rule": "r"}, "ep_write", {"target": "kb_ledger", "payload": {"action": "label", "rule": "r"}}),
] + [(tool, {"x": 1, "y": "虚构"}, "ep_write", {"target": kind, "payload": {"x": 1, "y": "虚构"}})
     for kind, tool in f.PROCESS_WRITE_TARGETS.items()]


class EquivalenceTests(unittest.TestCase):
    def test_table_covers_all_legacy_tools(self):
        self.assertEqual(sorted(t for t, *_ in EQUIVALENCE), sorted(LEGACY_MAP))
        self.assertEqual(len(LEGACY_MAP), 43)  # 30 个读/知识库工具 + 第二轮并入 ep_write 的 13 个写入/记录工具
        for tool, _, entry, _ in EQUIVALENCE:
            self.assertEqual(LEGACY_MAP[tool][0], entry, tool)

    def test_each_legacy_query_is_reachable_through_its_entry(self):
        for tool, legacy_args, entry, entry_args in EQUIVALENCE:
            with self.subTest(tool=tool):
                backend = FakeBackend()
                value = f.dispatch(entry, {**entry_args, "check_id": "chk-1"}, backend, signals=SIGNALS,
                                   research_exists=lambda rid: False)
                calls = backend.called(tool)
                self.assertTrue(calls, f"{entry} did not reach {tool}: {backend.calls}")
                got = calls[0]
                for key, expected in legacy_args.items():
                    if key == "task":
                        self.assertEqual(got["task"]["objective"], expected["objective"])
                        continue
                    self.assertEqual(got.get(key), expected, f"{tool}.{key}")
                legacy_rows = f.normalize(tool, fake_result(tool, got))
                if entry == "ep_find":
                    # 第二轮：已被取代的记录默认不返回（显式 include_superseded 时在 history[] 里）
                    if not entry_args.get("include_superseded"):
                        legacy_rows = [r for r in legacy_rows if not f._is_superseded(r)]
                    self.assertEqual(sorted(ids_of(value, tool)), sorted(i["id"] for i in legacy_rows))
                self.assertIn(value["outcome"], ("hit", "partial", "none"))
                self.assertEqual(value["check_id"], "chk-1")
                for key in ("items", "coverage", "next"):
                    self.assertIn(key, value)

    def test_read_items_carry_the_legacy_text(self):
        backend = FakeBackend()
        value = f.ep_read({"id": MEM}, backend, research_exists=lambda rid: False)
        self.assertEqual(value["items"][0]["text"], "原文")
        self.assertEqual(value["outcome"], "hit")
        value = f.ep_read({"id": "research:" + RID}, backend)
        self.assertEqual([i["id"] for i in value["items"]], [i["id"] for i in f.normalize("read_research", fake_result("read_research", {}))])

    def test_bare_uuid_that_is_a_research_id_pages_the_research(self):
        backend = FakeBackend()
        f.ep_read({"id": RID, "cursor": "4"}, backend, research_exists=lambda rid: rid == RID)
        self.assertEqual(backend.called("read_research"), [{"research_id": RID, "offset": 4}])

    def test_unknown_colon_id_tries_preference_then_catalog(self):
        backend = FakeBackend()
        backend["read_preference_unit"] = lambda args: {"status": "not_found"}
        value = f.ep_read({"id": "foo:bar"}, backend)
        self.assertEqual(backend.called("catalog_read"), [{"topic_id": "foo:bar"}])
        self.assertEqual(value["items"][0]["via"], "catalog_read")

    def test_literal_span_without_anchor_reads_its_chunk(self):
        backend = FakeBackend()
        value = f.ep_find({"terms": ["原话"], "kinds": ["fact"]}, backend, signals=SIGNALS)
        self.assertIn("chunk:c1", ids_of(value, "find_sources"))
        f.ep_read({"id": "chunk:c1"}, backend)
        self.assertEqual(backend.called("chunk_read")[0]["chunk_id"], "c1")


class EnvelopeTests(unittest.TestCase):
    def test_items_carry_number_kind_confidence_tier_time_lifecycle_preview_and_readable_id(self):
        value = f.ep_find({"query": "q", "kinds": ["fact"], "mode": "point", "include_superseded": True}, FakeBackend(), signals=SIGNALS)
        first, second = value["items"][0], value["history"][0]
        self.assertEqual((first["n"], first["kind"], first["confidence"], first["time"], first["preview"]),
                         (1, "fact", "high", "2026-11-02", "虚构候选一"))
        self.assertEqual(second["confidence"], "low")
        self.assertEqual(second["source_tier"], "user_statement")
        self.assertEqual(second["lifecycle"], ["superseded"])
        self.assertEqual((second["status"], second["superseded_by"]), ("superseded", "x"))
        self.assertEqual(value["outcome"], "hit")
        self.assertEqual(value["next"][0]["action"], "ep_find")
        pages = json.loads(base64.urlsafe_b64decode(value["next"][0]["cursor"] + "==="))["pages"]
        self.assertEqual(pages[0], {"tool": "read_research", "kind": "fact", "args": {"research_id": RID, "offset": 2}})
        self.assertTrue(value["coverage"]["truncated"])

    def test_cursor_resumes_the_next_pages(self):
        backend = FakeBackend()
        first = f.ep_find({"query": "q", "kinds": ["fact"], "mode": "point"}, backend, signals=SIGNALS)
        resumed = f.ep_find({"cursor": first["next"][0]["cursor"]}, backend)
        self.assertEqual(backend.called("read_research"), [{"research_id": RID, "offset": 2}])
        self.assertTrue(resumed["resumed"])

    def test_default_route_merges_kinds_and_runs_in_parallel(self):
        backend = FakeBackend()
        value = f.ep_find({"query": "写文档时数字有啥讲究"}, backend, signals=SIGNALS)
        self.assertEqual(value["route"]["kinds"], ["fact", "preference"])
        self.assertEqual({i["kind"] for i in value["items"]}, {"fact", "preference"})
        self.assertFalse(value["route"]["fallback_used"])

    def test_fallback_runs_when_primary_has_no_confident_candidate(self):
        backend = FakeBackend()
        backend["user_recall"] = lambda args: {"memories": []}
        signals = {**SIGNALS, "plan": {**SIGNALS["plan"], "focus_terms": ["培训大纲"]}}
        value = f.ep_find({"query": "培训大纲"}, backend, signals=signals)
        self.assertTrue(value["route"]["fallback_used"])
        self.assertTrue(backend.called("search_scenario_summary"))
        self.assertEqual(backend.called("find_sources")[0]["terms"], ["培训大纲"])
        self.assertTrue(all(i.get("fallback") for i in value["items"]))

    def test_explicit_kinds_disable_fallback(self):
        backend = FakeBackend()
        backend["user_recall"] = lambda args: {"memories": []}
        value = f.ep_find({"query": "q", "kinds": ["fact"]}, backend, signals=SIGNALS)
        self.assertEqual(value["outcome"], "none")
        self.assertFalse(backend.called("search_scenario_summary"))

    def test_one_failed_source_is_partial_not_a_crash(self):
        backend = FakeBackend()
        def boom(args):
            raise RuntimeError("provider down")
        backend["user_preference"] = boom
        value = f.ep_find({"query": "数字有啥讲究"}, backend, signals=SIGNALS)
        self.assertEqual(value["outcome"], "partial")
        self.assertEqual(value["coverage"]["failed"], ["user_preference"])
        self.assertEqual(value["next"][-1]["topic"], "runtime")

    def test_is_error_result_is_recorded_as_failure(self):
        backend = FakeBackend()
        backend["user_preference"] = lambda args: {"_is_error": True, "coverage": "unavailable"}
        value = f.ep_find({"query": "q", "kinds": ["preference"]}, backend, signals=SIGNALS)
        self.assertEqual(value["coverage"]["failed"], ["user_preference"])

    def test_status_write_shapes(self):
        value = f.ep_status({"topic": "contract"}, FakeBackend(), contract_text="契约")
        self.assertEqual((value["outcome"], value["contract"]), ("hit", "契约"))
        value = f.ep_write({"target": "note", "payload": {"text": "t"}}, FakeBackend())
        self.assertEqual((value["outcome"], value["items"][0]["status"]), ("hit", "written"))
        backend = FakeBackend()
        backend["kb_note"] = lambda args: {"ok": False, "error": "rejected_by_gate"}
        self.assertEqual(f.ep_write({"target": "kb_note", "payload": {"text": "t"}}, backend)["outcome"], "none")


class ArgumentTests(unittest.TestCase):
    def test_task_string_is_accepted(self):
        backend = FakeBackend()
        f.ep_find({"query": "q", "kinds": ["preference"], "task": "当前任务"}, backend, signals=SIGNALS)
        self.assertEqual(backend.called("user_preference")[0]["task"], {"objective": "当前任务", "current_user_message": "当前任务"})

    def test_contract_errors_name_the_field_and_give_an_example(self):
        cases = [({"query": 3}, "query"), ({"query": "q", "kinds": ["x"]}, "kinds"), ({"query": "q", "limit": 0}, "limit"),
                 ({"query": "q", "unknown": 1}, "unknown"), ({}, "query"), ({"query": "q", "task": 5}, "task"),
                 ({"query": "q", "cursor": "@@@"}, "cursor"), ({"query": "q", "time_range": "bad"}, "time_range")]
        for args, field in cases:
            with self.subTest(args=args), self.assertRaises(f.FacadeArgumentError) as ctx:
                f.ep_find(args, FakeBackend(), signals=SIGNALS)
            self.assertIn(field, str(ctx.exception))
            self.assertIn("must be", str(ctx.exception))
        with self.assertRaises(f.FacadeArgumentError):
            f.ep_read({"ids": []}, FakeBackend())
        with self.assertRaises(f.FacadeArgumentError):
            f.ep_status({"topic": "runtime"}, FakeBackend())
        with self.assertRaises(f.FacadeArgumentError):
            f.ep_write({"target": "wiki", "payload": {"a": 1}}, FakeBackend())

    def test_argument_summary_never_keeps_values(self):
        summary = f.summarize_arguments({"query": "私人内容", "limit": 5, "kinds": ["fact"], "exhaustive": True})
        self.assertEqual(summary["query"], {"type": "str", "len": 4})
        self.assertEqual(summary["limit"], {"type": "int", "value": 5})
        self.assertNotIn("私人内容", json.dumps(summary, ensure_ascii=False))

    def test_returned_count_for_tools_that_used_to_log_zero(self):
        self.assertEqual(f.returned_count(fake_result("ep_exhaustive_search", {}), "ep_exhaustive_search"), 2)
        self.assertEqual(f.returned_count({"text": "x"}, "kb_read"), 1)
        self.assertEqual(f.returned_count({"items": [1, 2]}, "ep_find"), 2)


if __name__ == "__main__":
    unittest.main()


class SecondRoundTests(unittest.TestCase):
    """第二轮：取代链与时点、跨通道去重、宿主紧凑行、通道时限、活动日志子记录、写工具并入 ep_write。"""

    UNIT_OLD = "33333333-2222-3333-4444-555555555555"

    def test_history_question_fetches_old_values_into_history_with_pointer(self):
        backend = FakeBackend()
        value = f.ep_find({"query": "预算之前是多少", "kinds": ["fact"], "mode": "point"}, backend, signals=SIGNALS)
        self.assertIs(backend.called("user_recall")[0]["include_superseded"], True)
        self.assertNotIn("22222222-2222-3333-4444-555555555555", [i["id"] for i in value["items"]])
        old = value["history"][0]
        self.assertEqual((old["status"], old["superseded_by"]), ("superseded", "x"))
        self.assertIn("现行值见 x", old["note"])
        self.assertTrue(value["route"]["history"])

    def test_superseded_rows_are_hidden_by_default_and_counted(self):
        value = f.ep_find({"query": "预算是多少", "kinds": ["fact"], "mode": "point"}, FakeBackend(), signals=SIGNALS)
        self.assertNotIn("history", value)
        self.assertEqual(value["coverage"]["lifecycle"]["hidden_superseded"], 1)
        self.assertNotIn("include_superseded", FakeBackend().called("user_recall"))

    def _inventory_backend(self, lookup):
        backend = FakeBackend()
        backend["ep_exhaustive_search"] = lambda args: {"memory_units": {"returned": 2, "items": [
            {"id": MEM, "text": "现行单元", "fact_type": "world"}, {"id": self.UNIT_OLD, "text": "旧单元", "fact_type": "world"}]}}
        if lookup is not None:
            backend["memory_lifecycle"] = lookup
        return backend

    def test_inventory_units_follow_the_supersession_chain(self):
        backend = self._inventory_backend(lambda args: {self.UNIT_OLD: {"superseded_by": MEM, "superseded_at": "2026-11-05"}})
        value = f.ep_find({"kinds": ["fact"], "mode": "inventory", "time_range": "2026-11-01..2026-11-30"}, backend, signals=SIGNALS)
        self.assertEqual([i["id"] for i in value["items"]], [MEM])
        self.assertEqual(value["coverage"]["lifecycle"]["hidden_superseded"], 1)
        value = f.ep_find({"kinds": ["fact"], "mode": "inventory", "time_range": "2026-11-01..2026-11-30",
                           "include_superseded": True}, backend, signals=SIGNALS)
        self.assertEqual(value["history"][0]["id"], self.UNIT_OLD)
        self.assertIn("2026-11-05", value["history"][0]["note"])

    def test_inventory_units_without_lookup_are_flagged_unchecked(self):
        value = f.ep_find({"kinds": ["fact"], "mode": "inventory", "time_range": "2026-11-01..2026-11-30"},
                          self._inventory_backend(None), signals=SIGNALS)
        self.assertEqual(len(value["items"]), 2)
        self.assertTrue(all(i.get("lifecycle_unchecked") for i in value["items"]))

    def test_as_of_post_filters_channels_that_cannot_read_a_point_in_time(self):
        backend = FakeBackend()
        backend["search_scenario_summary"] = lambda args: {"items": [
            {"scenario_id": "session:early", "summary": "早", "updated_at": "2026-10-01T10:00:00+08:00", "relevance_level": "strong"},
            {"scenario_id": "session:late", "summary": "晚", "updated_at": "2026-12-01T10:00:00+08:00", "relevance_level": "strong"},
            {"scenario_id": "session:untimed", "summary": "无时间", "relevance_level": "strong"}]}
        value = f.ep_find({"query": "q", "kinds": ["fact", "scenario"], "as_of": "2026-11-01"}, backend, signals=SIGNALS)
        self.assertEqual(backend.called("user_recall")[0]["as_of"], "2026-11-01")
        ids = [i["id"] for i in value["items"]]
        self.assertIn("session:early", ids)
        self.assertIn("session:untimed", ids)
        self.assertNotIn("session:late", ids)
        self.assertEqual(value["coverage"]["lifecycle"]["after_as_of"], 1)
        self.assertEqual(value["coverage"]["as_of"], "2026-11-01")

    def test_summaries_are_labelled_and_do_not_outrank_first_hand_records(self):
        backend = FakeBackend()
        backend["user_recall"] = lambda args: {"memories": [{"id": MEM, "text": "一手", "confidence": "high"}]}
        backend["search_scenario_summary"] = lambda args: {"items": [{"scenario_id": "session:s", "summary": "纪要", "relevance_level": "strong"}]}
        value = f.ep_find({"query": "q", "kinds": ["scenario", "fact"]}, backend, signals=SIGNALS)
        self.assertEqual([i["id"] for i in value["items"]], [MEM, "session:s"])
        self.assertEqual(value["items"][1]["source_class"], "summary")
        shown = f.compact_for_host(value)
        self.assertIn("summary", shown["source_classes"])

    def test_same_source_from_two_channels_is_returned_once(self):
        backend = FakeBackend()
        backend["user_recall"] = lambda args: {"memories": [{"id": MEM, "text": "同一条", "confidence": "high", "document_id": "d1"}]}
        backend["ep_exhaustive_search"] = lambda args: {"memory_units": {"items": [{"id": MEM, "text": "同一条", "fact_type": "world"}]}}
        backend["memory_lifecycle"] = lambda args: {}
        value = f.ep_find({"query": "q", "kinds": ["fact"], "mode": "point"}, backend, signals=SIGNALS)
        plan = {"kinds": ["fact"], "fact_modes": ["point", "inventory"], "time_window": {"start": "2026-11-01", "end": "2026-11-30"}}
        runs = f._run_parallel(backend, f.plan_calls(plan, f._parse_find({"query": "q"})))
        merged = f._assemble("ep_find", runs, preview_chars=1200, check_id=None, ctx={"lifecycle": True, "dedupe": True}, backend=backend)
        self.assertEqual([i["id"] for i in merged["items"]], [MEM])
        self.assertEqual(merged["items"][0]["via"], "user_recall")
        self.assertEqual(merged["items"][0]["also_via"], ["ep_exhaustive_search"])
        self.assertEqual(merged["coverage"]["deduped"], 1)
        self.assertEqual(len(value["items"]), 1)

    def test_compact_for_host_hoists_common_fields_and_round_trips(self):
        backend = FakeBackend()
        backend["user_recall"] = lambda args: {"memories": [
            {"id": f"{i:08d}-2222-3333-4444-555555555555", "text": f"候选{i}", "confidence": "low", "document_id": "dd",
             "chunk_id": f"c{i}", "mentioned_at": "2026-11-02T10:00:00+08:00", "source_memory_ids": ["s"]} for i in range(5)]}
        value = f.ep_find({"query": "q", "kinds": ["fact"], "mode": "point"}, backend, signals=SIGNALS, verbose=True)
        shown = f.compact_for_host(value, query="q")
        text = json.dumps(shown, ensure_ascii=False)
        for gone in ("_channels", "backend_results", "chunk_id", "source_memory_ids", "reasons"):
            self.assertNotIn(gone, text)
        self.assertEqual(shown["row_defaults"]["via"], "user_recall")
        self.assertEqual(shown["row_defaults"]["confidence"], "low")
        self.assertEqual(shown["documents"], {"d1": "dd"})
        back = f.expand_rows(shown)
        self.assertEqual([r["id"] for r in back], [r["id"] for r in value["items"]])
        self.assertTrue(all(r["via"] == "user_recall" and r["kind"] == "fact" and r["document_id"] == "dd" for r in back))
        self.assertEqual(back[0]["time"], "2026-11-02")
        self.assertLess(len(text), len(json.dumps({k: v for k, v in value.items() if k not in ("_channels", "backend_results")}, ensure_ascii=False)))

    def test_switches_off_restore_first_round_shapes(self):
        env = {f.LIFECYCLE_ENV: "0", f.COMPACT_ENV: "0"}
        value = f.ep_find({"query": "q", "kinds": ["fact"], "mode": "point"}, FakeBackend(), signals=SIGNALS, env=env)
        self.assertEqual(len(value["items"]), 2)  # 被取代的旧值照第一轮留在 items 里
        self.assertNotIn("history", value)
        shown = f.compact_for_host(value, env=env)
        self.assertNotIn("row_defaults", shown)
        self.assertNotIn("_channels", shown)

    def test_slow_aux_channel_times_out_without_holding_the_answer(self):
        import time as _t
        backend = FakeBackend()
        def slow(args):
            _t.sleep(0.6)
            return {"records": [{"process_memory_id": "pm_slow", "text": "慢"}]}
        backend["agent_recall"] = slow
        started = _t.perf_counter()
        value = f.ep_find({"query": "q", "kinds": ["fact", "process"]}, backend, signals=SIGNALS,
                          env={f.TIMEOUT_ENV: "primary=0,aux=0.1"})
        self.assertLess(_t.perf_counter() - started, 0.5)
        self.assertEqual(value["outcome"], "partial")
        self.assertEqual(value["coverage"]["timed_out"], ["agent_recall"])
        self.assertEqual(value["coverage"]["incomplete"][0]["reason"], "timeout")
        self.assertFalse(value["coverage"]["complete"])
        self.assertEqual(value["next"][-1]["kinds"], ["process"])
        self.assertTrue(any(i["via"] == "user_recall" for i in value["items"]))

    def test_timeout_setting_parses_pairs_json_and_bad_values(self):
        self.assertEqual(f.channel_timeouts({}), f.DEFAULT_TIMEOUTS)
        self.assertEqual(f.channel_timeouts({f.TIMEOUT_ENV: "aux=2,process=1.5"})["process"], 1.5)
        self.assertEqual(f.channel_timeouts({f.TIMEOUT_ENV: '{"primary": 9}'})["primary"], 9.0)
        self.assertEqual(f.channel_timeouts({f.TIMEOUT_ENV: "aux=abc"}), f.DEFAULT_TIMEOUTS)

    def test_channel_log_has_one_row_per_channel_without_argument_text(self):
        value = f.ep_find({"query": "很私密的问题原文", "kinds": ["fact", "preference"]}, FakeBackend(), signals=SIGNALS)
        rows = value["_channels"]
        self.assertEqual([r["channel_tool"] for r in rows], ["user_recall", "user_preference"])
        for row in rows:
            self.assertIn("latency_ms", row)
            self.assertFalse(row["timed_out"])
            self.assertNotIn("很私密", json.dumps(row, ensure_ascii=False))
        self.assertEqual(rows[0]["returned_count"], 2)
        self.assertEqual(rows[0]["argument_summary"]["query"], {"type": "str", "len": 8})

    def test_process_write_kinds_route_to_the_legacy_tool_verbatim(self):
        backend = FakeBackend()
        value = f.ep_write({"target": "task_state", "payload": {"session_id": "s", "goal": "虚构"}, "check_id": "c"}, backend)
        self.assertEqual(backend.called("update_task_state"), [{"session_id": "s", "goal": "虚构"}])
        self.assertEqual((value["outcome"], value["items"][0]["kind"]), ("hit", "process"))
        f.ep_write({"kind": "record_agent_trajectory", "payload": {"a": 1}}, backend)
        self.assertEqual(backend.called("record_agent_trajectory"), [{"a": 1}])

    def test_process_write_respects_the_existing_permission(self):
        backend = FakeBackend()
        allowed = {"kb_note"}
        with self.assertRaises(f.FacadePermissionError):
            f.ep_write({"target": "process_draft", "payload": {"a": 1}}, backend, authorize=lambda t: t in allowed)
        self.assertFalse(backend.called("record_agent_process_draft"))
        self.assertEqual(f.ep_write({"target": "kb_note", "payload": {"text": "t"}}, backend,
                                    authorize=lambda t: t in allowed)["outcome"], "hit")
