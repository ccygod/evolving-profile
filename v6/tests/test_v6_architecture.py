"""Unit and integration tests for EP v6 architecture pillars."""
from __future__ import annotations

import re
import io
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from v6.bootstrap import render_v6_daemon_plist, render_v6_router_plist, verify_code_data_separation
from v6.daemon import ScheduledJob, SchedulerDaemon, build_production_jobs, create_daemon_control_server
from v6.entity_graph import compute_entity_idf_weight
from v6.event_projector import classify_event_for_memory, project_bi_temporal_state
from v6.model_router import ModelRouter, ProviderEndpoint, create_router_server, load_router_from_data_root
from v6.pg_autotune import compute_pg_tuning
from v6.reranker import rerank_memories


def test_model_router_failover_circuit_breaker_and_recovery(tmp_path):
    now = [1000.0]
    calls = []

    def fake_opener(req, timeout=10):
        body = json.loads(req.data.decode("utf-8"))
        calls.append((req.full_url, body["model"]))
        if "primary.invalid" in req.full_url:
            if now[0] < 1400.0:
                raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)
            return io.BytesIO(json.dumps({"choices": [{"message": {"content": "primary_ok"}}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}}).encode())
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": "fallback_ok"}}], "usage": {"prompt_tokens": 12, "completion_tokens": 6}}).encode())

    router = ModelRouter(
        {
            "default": [
                ProviderEndpoint("primary", "https://primary.invalid/v1", "k1", "m-primary", failure_threshold=2, cooldown_seconds=300),
                ProviderEndpoint("fallback", "https://fallback.invalid/v1", "k2", "m-fallback"),
            ]
        },
        telemetry_path=tmp_path / "telemetry.jsonl",
        opener=fake_opener,
        clock=lambda: now[0],
    )

    # First 2 calls fail on primary -> failover to fallback -> primary breaker opens
    res1, p1 = router.chat_completions({"messages": [{"role": "user", "content": "hi"}]})
    assert p1 == "fallback" and res1["choices"][0]["message"]["content"] == "fallback_ok"
    res2, p2 = router.chat_completions({"messages": [{"role": "user", "content": "hi2"}]})
    assert p2 == "fallback"
    assert router.snapshot()["breakers"]["primary"]["state"] == "open"

    # Third call skips primary completely while breaker is open
    before_calls = len(calls)
    res3, p3 = router.chat_completions({"messages": [{"role": "user", "content": "hi3"}]})
    assert p3 == "fallback"
    assert len(calls) == before_calls + 1  # only fallback called

    # After cooldown expires, primary half-opens and recovers
    now[0] = 1401.0
    res4, p4 = router.chat_completions({"messages": [{"role": "user", "content": "hi4"}]})
    assert p4 == "primary" and res4["choices"][0]["message"]["content"] == "primary_ok"
    assert router.snapshot()["breakers"]["primary"]["state"] == "closed"
    assert (tmp_path / "telemetry.jsonl").is_file()


def test_model_router_http_server_roundtrip(tmp_path):
    def fake_opener(req, timeout=10):
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": "routed"}}], "usage": {"prompt_tokens": 3, "completion_tokens": 2}}).encode())

    router = ModelRouter(
        {"default": [ProviderEndpoint("p1", "https://p1.invalid/v1", "k", "m1")]},
        opener=fake_opener,
    )
    server = create_router_server(router, port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/chat/completions",
            data=json.dumps({"messages": [{"role": "user", "content": "ping"}]}).encode(),
            headers={"Content-Type": "application/json", "X-EP-Scope": "default"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read())
        assert data["choices"][0]["message"]["content"] == "routed"
        assert data["_ep_router"]["provider"] == "p1"
    finally:
        server.shutdown()
        server.server_close()


def test_scheduler_daemon_backoff_and_control_server(tmp_path):
    now = [2000.0]
    daemon = SchedulerDaemon(tmp_path / "scheduler.sqlite3", clock=lambda: now[0])
    state = {"count": 0, "should_fail": True}

    def flaky():
        state["count"] += 1
        if state["should_fail"]:
            raise RuntimeError("boom")
        return {"status": "ok", "runs": state["count"]}

    daemon.register(ScheduledJob("sync", interval_seconds=60, handler=flaky))
    out1 = daemon.tick()
    assert out1[0]["status"] == "error" and out1[0]["backoff_seconds"] == 120

    # Still within backoff window -> not due
    now[0] = 2050.0
    assert daemon.tick() == []

    # Past backoff -> succeeds and resets failures
    now[0] = 2125.0
    state["should_fail"] = False
    out2 = daemon.tick()
    assert out2[0]["status"] == "ok" and out2[0]["summary"]["runs"] == 2

    # Control server health & manual trigger
    server = create_daemon_control_server(daemon, port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
            health = json.loads(resp.read())
        assert health["status"] == "healthy" and health["jobs"][0]["consecutive_failures"] == 0
        req = urllib.request.Request(f"http://127.0.0.1:{port}/trigger/sync", method="POST")
        with urllib.request.urlopen(req, timeout=5) as resp:
            trig = json.loads(resp.read())
        assert trig["status"] == "ok" and trig["summary"]["runs"] == 3
    finally:
        server.shutdown()
        server.server_close()


def test_event_projector_semantic_gate_and_bi_temporal_state():
    events = [
        {"host": "codex", "session_id": "s1", "project_key": "ep", "event_type": "user_message", "role": "user",
         "occurred_at": "2026-11-18T01:00:00Z", "body": "以后所有备份必须先校验哈希"},
        {"host": "codex", "session_id": "s1", "project_key": "ep", "event_type": "assistant_message", "role": "assistant",
         "occurred_at": "2026-11-18T01:00:05Z", "body": "已完成备份到 /tmp/x"},
        {"host": "antigravity", "session_id": "s2", "project_key": "ep", "event_type": "user_message", "role": "user",
         "occurred_at": "2026-11-18T02:00:00Z", "body": "好的"},
    ]
    assert classify_event_for_memory(events[0]).plane == "memory_high_priority"
    assert classify_event_for_memory(events[1]).plane == "work_ledger_only"
    assert classify_event_for_memory(events[2]).plane == "work_ledger_only"

    projected = project_bi_temporal_state(events)
    assert projected["ep"]["hosts"] == ["antigravity", "codex"]
    assert projected["ep"]["session_count"] == 2
    assert projected["ep"]["memory_candidates"] == 1
    assert projected["ep"]["valid_from"] == "2026-11-18T01:00:00Z"
    assert projected["ep"]["last_active_at"] == "2026-11-18T02:00:00Z"


def test_bootstrap_code_data_separation_and_plist(tmp_path):
    code = Path(__file__).resolve().parents[2]
    data = tmp_path / "ep-data"
    data.mkdir()
    check = verify_code_data_separation(code, data)
    assert check["ok"] is True and check["issues"] == []
    # Nested data inside code must fail
    bad = verify_code_data_separation(code, code / "nested-data")
    assert bad["ok"] is False and "data_root_nested_inside_code_root" in bad["issues"]
    plist = render_v6_daemon_plist(python_bin="/usr/bin/python3", code_root=code, data_root=data)
    assert "com.evolving-profile.v6-daemon" in plist and str(code) in plist and str(data) in plist
    rplist = render_v6_router_plist(python_bin="/usr/bin/python3", code_root=code, data_root=data)
    assert "com.evolving-profile.v6-model-router" in rplist


def test_load_router_from_data_root_and_production_jobs(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "profiles").mkdir()
    (tmp_path / "config" / "runtime-settings.json").write_text(
        json.dumps({
            "providers": {
                "primary": {"base_url": "https://p.invalid/v1", "api_key": "k1", "model": "m-primary"},
                "fallbacks": [{"base_url": "https://f.invalid/v1", "api_key": "k2", "model": "m-fallback"}],
            }
        }),
        encoding="utf-8",
    )
    (tmp_path / "profiles" / "evolving-profile-api.env").write_text(
        "EVOLVING_PROFILE_API_LLM_BASE_URL=https://api.invalid/v1\n"
        "EVOLVING_PROFILE_API_LLM_API_KEY=k3\n"
        "EVOLVING_PROFILE_API_LLM_MODEL=m-api\n"
        "EVOLVING_PROFILE_API_REFLECT_LLM_MODEL=m-reflect\n",
        encoding="utf-8",
    )
    router = load_router_from_data_root(tmp_path)
    snap = router.snapshot()
    assert snap["scopes"]["default"] == ["settings_primary", "settings_fallback_1"]
    assert snap["scopes"]["retain"] == ["api_primary"]
    assert snap["scopes"]["reflect"] == ["reflect_primary", "api_primary"]

    jobs = build_production_jobs(tmp_path, bank_id="test-bank")
    assert {j.name for j in jobs} == {
        "retention-worker", "context-worker", "antigravity-rollout", "ledger-rollout", "error-fix-backfill", "guidance-worker",
        "topic-catalog", "topic-semantics", "context-links", "events-sync", "incremental-sync", "entity-graph",
        "entity-state", "artifact-index", "ontology-hygiene", "sqlite-hygiene", "pg-analyze", "ledger-bank-bridge",
        "events-retention", "memory-tiering", "transcript-fidelity", "host-capture-check", "outcome-signals", "injection-probe", "health-watch-alive", "random-audit", "preference-promote",
        "utility-nightly", "mechanism-review",
        "sample-gates", "judge-checkup", "process-journal-compact", "scenario-hub-audit", "process-memory-audit", "injection-delivery", "restore-drill",
    }
    nightly = next(j for j in jobs if j.name == "utility-nightly")
    assert nightly.lane == "utility" and nightly.interval_seconds <= 900
    # Without a bank there is nothing to tier, so the job is not scheduled.
    import os as _os
    saved = _os.environ.pop("EVOLVING_PROFILE_BANK_ID", None)
    try:
        assert "memory-tiering" not in {j.name for j in build_production_jobs(tmp_path, bank_id="")}
    finally:
        if saved is not None:
            _os.environ["EVOLVING_PROFILE_BANK_ID"] = saved


def test_model_router_parallel_race_and_round_robin():
    import time as _time

    def race_opener(req, timeout=10):
        if "slow.invalid" in req.full_url:
            _time.sleep(0.15)
            return io.BytesIO(json.dumps({"choices": [{"message": {"content": "slow"}}]}).encode())
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": "fast"}}]}).encode())

    router = ModelRouter(
        {
            "default": [
                ProviderEndpoint("slow", "https://slow.invalid/v1", "k1", "m1"),
                ProviderEndpoint("fast", "https://fast.invalid/v1", "k2", "m2"),
            ],
            "batch": [
                ProviderEndpoint("pA", "https://a.invalid/v1", "k1", "mA"),
                ProviderEndpoint("pB", "https://b.invalid/v1", "k2", "mB"),
            ],
        },
        scope_modes={"default": "parallel_race", "batch": "round_robin"},
        opener=race_opener,
    )
    res, winner = router.chat_completions({"messages": [{"role": "user", "content": "race"}]})
    assert winner == "fast" and res["choices"][0]["message"]["content"] == "fast"

    # Round-robin alternates across healthy providers
    _, w1 = router.chat_completions({"messages": []}, scope="batch")
    _, w2 = router.chat_completions({"messages": []}, scope="batch")
    assert {w1, w2} == {"pA", "pB"}


def test_bi_temporal_reranker():
    items = [
        {"id": "1", "score": 0.9, "text": "Assistant statement (not user-confirmed): old report",
         "project_key": "p1", "occurred_at": "2026-08-01T00:00:00Z"},
        {"id": "2", "score": 0.85, "text": "用户明确决定：默认使用 EP 6.1", "metadata": {"source_role": "user"},
         "project_key": "p1", "occurred_at": "2026-11-18T00:00:00Z"},
        {"id": "3", "score": 0.95, "text": "旧配置", "superseded_by": "2",
         "project_key": "p2", "occurred_at": "2026-11-18T00:00:00Z"},
    ]
    ranked = rerank_memories(items, project_states={"p1": {"status": "active"}, "p2": {"status": "archived"}})
    assert ranked[0]["id"] == "2"
    assert ranked[-1]["id"] in {"1", "3"}
    reasons = {r["id"]: r["rerank_reasons"] for r in ranked}
    assert "source_role_user" in reasons["2"]
    assert "source_role_assistant" in reasons["1"]  # legacy prefix still marks an assistant claim


def test_pg_autotune_adapts_across_hardware_tiers():
    low = compute_pg_tuning(4 * 1024 ** 3, cpu_count=4)
    mid = compute_pg_tuning(16 * 1024 ** 3, cpu_count=10)
    high = compute_pg_tuning(64 * 1024 ** 3, cpu_count=24)
    assert low["shared_buffers"] == "512MB" and low["work_mem"] == "8MB" and low["max_wal_size"] == "1024MB"
    assert mid["shared_buffers"] == "2048MB" and mid["work_mem"] == "32MB" and mid["maintenance_work_mem"] == "512MB" and mid["max_wal_size"] == "2048MB"
    assert high["shared_buffers"] == "4096MB" and high["work_mem"] == "64MB" and high["max_parallel_workers_per_gather"] == "4" and high["max_wal_size"] == "4096MB"
    for tier in (low, mid, high):
        assert tier["jit"] == "off"
        assert tier["autovacuum_vacuum_scale_factor"] == "0.05"
        assert tier["idle_in_transaction_session_timeout"] == "60s"
        assert tier["shared_preload_libraries"] == "pg_stat_statements"


def test_entity_idf_weight_filters_stop_entities():
    assert compute_entity_idf_weight(1, 10000) is None          # singleton -> no edge
    assert compute_entity_idf_weight(2000, 10000) is None       # >8% stop-entity -> filtered
    rare = compute_entity_idf_weight(5, 10000)
    common = compute_entity_idf_weight(400, 10000)
    assert rare is not None and common is not None and rare > common


def test_ontology_hygiene_classification_and_dedupe(tmp_path):
    import sqlite3
    from v6.ontology_hygiene import (
        classify_preference_enforcement,
        classify_preference_scope,
        dedupe_and_enrich_guidance,
    )

    assert classify_preference_enforcement({"text": "严禁泄露密钥", "nature": "explicit_requirement"}) == "hard_guardrail"
    assert classify_preference_enforcement({"text": "分析问题时按推荐度排序", "nature": "explicit_requirement", "primary_category": "reasoning"}) == "default_policy"
    assert classify_preference_enforcement({"text": "回复简洁", "nature": "inferred_pattern", "primary_category": "communication"}) == "soft_style"
    assert classify_preference_scope({"text": "本次临时脚本", "nature": "task_local"}) == "task_local"
    assert classify_preference_scope({"text": "PPT视觉检查规则", "nature": "explicit_requirement"}) == "project_scoped"
    assert classify_preference_scope({"text": "给出可决策建议", "nature": "declared_preference"}) == "global"

    db = tmp_path / "guidance.sqlite3"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE model_revisions (model_id TEXT, revision INT, payload_json TEXT, active INT, created_at TEXT)")
    con.execute("CREATE TABLE unit_revisions (unit_id TEXT, revision INT, payload_json TEXT, active INT)")
    con.execute("CREATE TABLE unit_audits (unit_id TEXT, state TEXT)")
    con.execute("INSERT INTO model_revisions VALUES ('m1', 1, '{\"title\":\"Dup Model\"}', 1, '2026-09-01')")
    con.execute("INSERT INTO model_revisions VALUES ('m2', 1, '{\"title\":\"Dup Model\"}', 1, '2026-11-01')")
    con.execute("INSERT INTO unit_revisions VALUES ('u1', 1, '{\"text\":\"旧规则\",\"nature\":\"explicit_requirement\"}', 1)")
    con.execute("INSERT INTO unit_audits VALUES ('u1', 'superseded')")
    con.execute("INSERT INTO unit_revisions VALUES ('u2', 1, '{\"text\":\"严禁删除生产\",\"nature\":\"explicit_requirement\"}', 1)")
    con.execute("INSERT INTO unit_revisions VALUES ('u3', 1, '{\"text\":\"一次性任务\",\"nature\":\"task_local\"}', 1)")
    con.commit()
    con.close()

    res = dedupe_and_enrich_guidance(db, dry_run=False)
    assert res["duplicate_models_deactivated"] == 1
    assert res["superseded_units_deactivated"] == 1
    assert res["task_local_units_isolated"] == 1
    assert res["enforcement_counts"]["hard_guardrail"] == 1
    assert res["scope_counts"]["task_local"] == 1


def test_sqlite_hygiene_prunes_only_old_delivered_captures(tmp_path):
    import sqlite3
    from v6.sqlite_hygiene import prune_capture_sqlite

    db = tmp_path / "capture.sqlite3"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE captures (capture_order INTEGER PRIMARY KEY, status TEXT, envelope_json TEXT)")
    for i in range(1, 11):
        con.execute("INSERT INTO captures VALUES (?, 'delivered', ?)", (i, "x" * 1000))
    con.execute("INSERT INTO captures VALUES (11, 'pending', 'keep-pending')")
    con.execute("INSERT INTO captures VALUES (12, 'blocked', 'keep-blocked')")
    con.commit()
    con.close()

    res = prune_capture_sqlite(db, keep_recent_delivered=3, dry_run=False)
    assert res["delivered_pruned"] == 7
    con = sqlite3.connect(str(db))
    rows = con.execute("SELECT status, count(*) FROM captures GROUP BY status").fetchall()
    con.close()
    assert dict(rows) == {"delivered": 3, "pending": 1, "blocked": 1}


def test_memory_gate_is_domain_agnostic_and_non_overfitted(tmp_path):
    from v6.memory_gate import (
        evaluate_l1_familiarity,
        is_user_conditioned_prompt,
        is_user_invariant_trivial,
    )

    # User-invariant trivial tasks -> skipped (zero noise)
    assert is_user_invariant_trivial("123 * 456 = ?")
    assert is_user_invariant_trivial("你好")
    r_math = evaluate_l1_familiarity("123 * 456", data_root=tmp_path, port=1)
    assert r_math["decision"] == "skip" and r_math["cue_text"] == ""

    # User-conditioned prompts across completely unrelated domains -> triggered without domain keywords
    for prompt in (
        "我要给患者做一次糖尿病科普，怎么讲最容易听懂？",
        "帮我挑一台适合出差写代码的轻薄本",
        "周末我想带家人去杭州玩两天，怎么安排路线？",
        "How should I structure my architecture review for leadership?",
        "某市理工大学海洋能源学院，给我介绍他们都是干什么的，然后我要给他们教师和学生讲AI课",
    ):
        assert is_user_conditioned_prompt(prompt), f"missed user-conditioned: {prompt}"
        res = evaluate_l1_familiarity(prompt, data_root=tmp_path, port=1)
        assert res["decision"] == "recall_recommended"
        assert "user_conditioned_task" in res["reasons"]
        assert "<ep_l1_familiarity_cue" in res["cue_text"]


def test_artifact_index_extracts_cross_platform_paths_and_rare_terms():
    from v6.artifact_index import extract_deliverable_paths, extract_rare_search_terms

    sample = (
        "已生成最新版 PDF: /Users/demo/Projects/out/高校教师AI培训_五场专题讲座_竖版全生图.pdf "
        "和 Windows 报告 D:\\Work\\Reports\\q4_summary.docx "
        "以及忽略 /Users/demo/repo/node_modules/pkg/index.js"
    )
    items = extract_deliverable_paths(sample)
    names = [x[1] for x in items]
    assert "高校教师AI培训_五场专题讲座_竖版全生图.pdf" in names
    assert "q4_summary.docx" in names
    assert "index.js" not in names

    terms = extract_rare_search_terms("培训大纲竖版全生图 pdf")
    assert "竖版全生图" in terms
    assert "pdf" in terms


def test_artifact_lane_ignores_units_common_words_and_markup():
    from v6.artifact_index import artifact_match_patterns

    names = ["GB2761-2017.pdf", "大模型是什么.md", "高校_竖版全生图.pdf", "searxng_notes.md"] + [f"report{i}.html" for i in range(80)]
    count = lambda pattern: sum(bool(re.search(pattern, n, re.I)) for n in names)
    assert artifact_match_patterns("降到 1GB 并重启", count) == []
    assert artifact_match_patterns('<pasted_content id="f509">改下 html</pasted_content>', count) == []
    assert any("竖版全生图" in p for p in artifact_match_patterns("培训大纲竖版全生图 pdf", count))
    assert any("searxng" in p for p in artifact_match_patterns("删掉 searxng", count))
    assert artifact_match_patterns("用户现在对子智能体的要求是什么", count) == []
    assert "html" in artifact_match_patterns("那个 html 放哪了", count)


def test_autostart_renders_for_macos_windows_and_linux(tmp_path):
    from v6.autostart import (
        build_service_specs,
        install_autostart,
        render_macos_plist,
        render_systemd_unit,
        render_windows_launcher_vbs,
    )

    specs = build_service_specs(tmp_path / "code", tmp_path / "data")
    assert {s["id"] for s in specs} == {"v6-model-router", "v6-daemon"}
    plist = render_macos_plist(specs[0])
    assert "<key>RunAtLoad</key><true/>" in plist and "<key>KeepAlive</key><true/>" in plist
    vbs = render_windows_launcher_vbs(specs[1])
    assert 'WshShell.Run' in vbs and ', 0, False' in vbs
    unit = render_systemd_unit(specs[1])
    assert "Restart=always" in unit and "WantedBy=default.target" in unit

    for os_name in ("Darwin", "Windows", "Linux"):
        res = install_autostart(tmp_path / "code", tmp_path / "data", system=os_name, dry_run=True)
        assert res["status"] == "ok" and res["autostart_enabled"] is True and len(res["services"]) == 2


def test_model_router_telemetry_names_the_chain_member_and_marks_fallbacks(tmp_path):
    def opener(req, timeout=10):
        if "primary.invalid" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 500, "boom", {}, None)
        body = json.loads(req.data.decode("utf-8"))
        usage = {"prompt_tokens": 12, "completion_tokens": 6} if body["model"] == "m-fallback" else {}
        return io.BytesIO(json.dumps({"choices": [], "usage": usage}).encode())

    router = ModelRouter(
        {"default": [ProviderEndpoint("primary", "https://primary.invalid/v1", "k1", "m-primary"),
                     ProviderEndpoint("fallback", "https://fallback.invalid/v1", "k2", "m-fallback"),
                     ProviderEndpoint("second", "https://second.invalid/v1", "k3", "m-second")]},
        telemetry_path=tmp_path / "telemetry.jsonl", opener=opener)
    router.chat_completions({"messages": [{"role": "user", "content": "hi"}]})
    rows = [json.loads(line) for line in (tmp_path / "telemetry.jsonl").read_text().splitlines()]
    failed, served = rows
    assert (failed["provider"], failed["role"], failed["slot"], failed["via_fallback"]) == ("primary", "primary", 0, False)
    assert (served["provider"], served["role"], served["slot"], served["via_fallback"]) == ("fallback", "fallback", 1, True)
    assert (served["prompt_tokens"], served["completion_tokens"]) == (12, 6) and "estimated" not in served

    # a fallback answer without usage is counted by characters and marked as an estimate
    router2 = ModelRouter({"default": [ProviderEndpoint("only", "https://only.invalid/v1", "k", "m-second")]},
                          telemetry_path=tmp_path / "t2.jsonl", opener=opener)
    router2.chat_completions({"messages": [{"role": "user", "content": "hi"}]})
    row = json.loads((tmp_path / "t2.jsonl").read_text().splitlines()[0])
    assert row["estimated"] is True and row["prompt_tokens"] > 0 and row["role"] == "primary"
