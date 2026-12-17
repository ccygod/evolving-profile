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
    return [i["id"] for i in value["items"] if i["via"] == via]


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
]


class EquivalenceTests(unittest.TestCase):
    def test_table_covers_all_thirty_legacy_tools(self):
        self.assertEqual(sorted(t for t, *_ in EQUIVALENCE), sorted(LEGACY_MAP))
        self.assertEqual(len(LEGACY_MAP), 30)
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
                legacy_ids = [i["id"] for i in f.normalize(tool, fake_result(tool, got))]
                if entry == "ep_find":
                    self.assertEqual(ids_of(value, tool), legacy_ids)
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
        value = f.ep_find({"query": "q", "kinds": ["fact"], "mode": "point"}, FakeBackend(), signals=SIGNALS)
        first, second = value["items"][:2]
        self.assertEqual((first["n"], first["kind"], first["confidence"], first["time"], first["preview"]),
                         (1, "fact", "high", "2026-11-02", "虚构候选一"))
        self.assertEqual(second["confidence"], "low")
        self.assertEqual(second["source_tier"], "user_statement")
        self.assertEqual(second["lifecycle"], ["superseded"])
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
