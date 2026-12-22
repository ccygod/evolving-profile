"""轮次检索状态回执（EP 7.0.0 M1 B6）。

目的：任一历史轮次都能按回执还原"当时的检索状态"——哪个宿主、哪个模型、
候选集里有谁（分数、是否注入/返回、被滤掉的原因）、用的是哪版策略与配置、
记忆库当时大致到了哪儿、跑的是哪版代码——并能按 check_id 把
"注入 → 工具调用"串成一条轨迹，供 K 工作流（效用重放）使用。

设计约束：
- 现有回执（hook-output-receipts、memory-route-receipts、mcp-tool-activity）只加字段，
  不改名不删；hook-output-receipts 会被裁剪到最近 240 份，所以另开一条
  只追加的按日分片 jsonl（``audit/turn-traces/YYYY-MM-DD.jsonl``）作为持久轨迹。
- 钩子内调用：纯本地、无网络、无模型；所有入口吞掉异常，绝不影响钩子返回。
- 单条记录有上限：候选默认最多 80 条，每条只留必要字段；超出时截断并记下总数。
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
from pathlib import Path
from .quiet_failures import note as _note_quiet

SCHEMA = "ep.turn_trace.v1"
STATE_SCHEMA = "ep.retrieval_state.v1"
MAX_CANDIDATES = 80
MAX_RECORD_BYTES = 64 * 1024

_LIB = Path(__file__).resolve().parent
_ADAPTER = _LIB.parent


def _home() -> Path:
    return Path.home()


def state_root() -> Path:
    return Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or (_home() / ".evolving-profile"))


def trace_root(config: dict | None = None) -> Path:
    explicit = os.environ.get("EVOLVING_PROFILE_TURN_TRACE_ROOT") or (config or {}).get("turnTraceRoot")
    if explicit:
        return Path(os.path.expanduser(str(explicit)))
    return state_root() / "audit" / "turn-traces"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_sha(path: Path) -> str | None:
    try:
        return _sha(path.read_bytes())[:16]
    except OSError:
        return None


# ---------------------------------------------------------------- 策略、代码、记忆库快照

def policy_paths() -> dict[str, Path]:
    """影响记忆行为的配置文件。路径沿用各模块现有的取法，不假设源码仓结构。"""
    paths: dict[str, Path] = {}
    # 与 lib.recall_relevance.POLICY_MANIFEST_PATH 同一取法（lib 的上两级 / config），
    # 不导入该模块以免给钩子加约 10ms 的导入开销。
    paths["recall_policy"] = _ADAPTER.parent / "config" / "recall-policy.json"
    root = state_root()
    paths["memory_contract"] = root / "memory-contract-v5.json"
    paths["memory_access_policy"] = root / "memory-access-policy-v3.json"
    paths["guidance_settings"] = root / "config" / "guidance-settings.json"
    return paths


_SECRET_HINTS = ("token", "secret", "password", "apikey", "api_key", "authorization")


def config_fingerprint(config: dict | None) -> str | None:
    """钩子运行配置的哈希；含密钥字样的键不参与（只为比对版本，不存原值）。"""
    if not isinstance(config, dict):
        return None
    safe = {k: v for k, v in config.items() if not any(h in str(k).lower() for h in _SECRET_HINTS)}
    try:
        return _sha(json.dumps(safe, sort_keys=True, ensure_ascii=False, default=str).encode())[:16]
    except Exception as quiet_exc:
        _note_quiet("turn_trace.config_fingerprint", quiet_exc)
        return None


def policy_fingerprint(config: dict | None = None) -> dict:
    files = {name: _file_sha(path) for name, path in policy_paths().items()}
    combined = _sha(json.dumps(files, sort_keys=True).encode())[:16]
    return {"files": files, "config_sha": config_fingerprint(config), "combined": combined}


_CODE_CACHE: dict | None = None


def code_version() -> dict:
    """便宜的代码版本：读路径主文件内容哈希 + 全部 .py 的 (名, 大小, mtime) 指纹 + VERSION。

    钩子是短进程，不跑 git 子进程；完整内容哈希/提交号由离线评测（memory_eval）负责。
    """
    global _CODE_CACHE
    if _CODE_CACHE is not None:
        return _CODE_CACHE
    stat = hashlib.sha256()
    try:
        for path in sorted([*_ADAPTER.glob("*.py"), *_LIB.glob("*.py")]):
            if path.name.startswith("test_"):
                continue
            st = path.stat()
            stat.update(f"{path.name}:{st.st_size}:{st.st_mtime_ns}\n".encode())
    except OSError:
        pass
    version = None
    for candidate in (_ADAPTER.parent / "VERSION", _ADAPTER / "VERSION"):
        try:
            version = candidate.read_text(encoding="utf-8").strip()[:40]
            break
        except OSError:
            continue
    _CODE_CACHE = {
        "version": version,
        "recall_sha": _file_sha(_ADAPTER / "recall.py"),
        "mcp_sha": _file_sha(_ADAPTER / "evolving_profile_controller_mcp.py"),
        "stat_fingerprint": stat.hexdigest()[:16],
    }
    return _CODE_CACHE


def bank_snapshot(max_candidate_mentioned_at: str | None = None) -> dict:
    """记忆库快照指示：写入工作者的累计完成数（单调、本地小文件）+ 候选里最新的时间。"""
    out: dict = {}
    try:
        state = json.loads((state_root() / "retention" / "worker-state.json").read_text(encoding="utf-8"))
        out["retention_completed_total"] = state.get("completed_total")
        out["retention_submitted_total"] = state.get("submitted_total")
        out["retention_state_at"] = state.get("at")
    except (OSError, ValueError, AttributeError):
        pass
    if max_candidate_mentioned_at:
        out["max_candidate_mentioned_at"] = max_candidate_mentioned_at
    return out


# ---------------------------------------------------------------- 候选集

def _reason(item: dict) -> str | None:
    admission = item.get("admission")
    if isinstance(admission, dict):
        text = admission.get("reason_detail") or admission.get("reason") or admission.get("decision")
        return str(text)[:120] if text else None
    return None


def compact_candidates(payload: dict, limit: int = MAX_CANDIDATES) -> dict:
    """把注入回执里的候选/拒绝/延后/注入四张表合成一张紧凑候选表。"""
    injected = {str(i.get("id")) for i in payload.get("injected_items") or [] if isinstance(i, dict) and i.get("id")}
    injected.update(str(i) for i in payload.get("injected_ids") or [] if i)
    rows: dict[str, dict] = {}

    def add(item, status=None):
        if not isinstance(item, dict):
            return
        cid = str(item.get("id") or item.get("record_id") or "")[:120]
        if not cid:
            return
        row = rows.setdefault(cid, {"id": cid})
        if item.get("type") or item.get("record_type"):
            row.setdefault("type", str(item.get("type") or item.get("record_type"))[:40])
        if item.get("source"):
            row.setdefault("source", str(item.get("source"))[:60])
        if item.get("score") is not None and row.get("score") is None:
            try:
                row["score"] = round(float(item["score"]), 4)
            except (TypeError, ValueError):
                pass
        if item.get("mentioned_at"):
            row.setdefault("mentioned_at", str(item["mentioned_at"])[:40])
        if status and row.get("status") not in {"injected"}:
            row["status"] = status
        reason = _reason(item) or (str(item.get("reason_detail") or item.get("reason") or "")[:120] or None
                                   if item.get("action") else None)
        if reason and status != "injected":
            row.setdefault("filter_reason", reason)

    for item in payload.get("candidate_items") or []:
        add(item, "candidate")
    for item in payload.get("deferred_items") or []:
        add(item, "deferred")
    for item in payload.get("rejected_items") or []:
        add(item, "rejected")
    for decision in payload.get("admission_decisions") or []:
        if isinstance(decision, dict) and decision.get("action") in {"reject", "defer"}:
            add(decision, "rejected" if decision.get("action") == "reject" else "deferred")
    for item in payload.get("injected_items") or []:
        add(item, "injected")
    for cid in injected:
        rows.setdefault(cid, {"id": cid})["status"] = "injected"
    stamps = []
    for row in rows.values():
        row["injected"] = row.get("status") == "injected"
        stamp = row.pop("mentioned_at", None)
        if stamp:
            stamps.append(stamp)
    ordered = sorted(rows.values(), key=lambda r: (not r["injected"], -(r.get("score") or 0.0)))
    return {"total": len(ordered), "truncated": len(ordered) > limit, "items": ordered[:limit],
            "injected_count": sum(1 for r in ordered if r["injected"]),
            "max_mentioned_at": max(stamps) if stamps else None}


def tool_candidates(value: dict, limit: int = MAX_CANDIDATES) -> dict:
    """MCP 工具返回值里的候选（memories / records / items）→ 紧凑表；返回的都标 returned。"""
    rows = []
    if isinstance(value, dict):
        for key in ("memories", "records", "items", "results"):
            for item in value.get(key) or []:
                if not isinstance(item, dict):
                    continue
                cid = item.get("id") or item.get("process_memory_id") or item.get("memory_id") \
                    or item.get("scenario_id") or item.get("kb_id")
                if not cid:
                    continue
                score = item.get("score")
                if score is None and isinstance(item.get("scores"), dict):
                    score = item["scores"].get("final")
                row = {"id": str(cid)[:120], "list": key, "returned": True}
                if item.get("type") or item.get("memory_type"):
                    row["type"] = str(item.get("type") or item.get("memory_type"))[:40]
                try:
                    if score is not None:
                        row["score"] = round(float(score), 4)
                except (TypeError, ValueError):
                    pass
                rows.append(row)
    discovered = value.get("discovered_reference_count", value.get("candidate_count")) if isinstance(value, dict) else None
    return {"total": len(rows), "discovered": discovered, "truncated": len(rows) > limit, "items": rows[:limit]}


# ---------------------------------------------------------------- 组装与落盘

def _identity(entry: str, hook_input: dict | None) -> dict:
    try:
        from lib.host_identity import resolve_host_id, resolve_model_id
        return {"host_id": resolve_host_id(entry, hook_input), "model_id": resolve_model_id(entry, hook_input)}
    except Exception as quiet_exc:
        _note_quiet("turn_trace._identity", quiet_exc)
        return {"host_id": None, "model_id": None}


def delivery_tier_state(model_id: str | None) -> dict:
    """本轮投递档与依据（J15）。分档开关关时记 baseline（被动统计按此归档）。"""
    try:
        from lib.recall_delivery import tier_delivery
        tier = tier_delivery(model_id)
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("turn_trace.delivery_tier_state", quiet_exc)
        tier = None
    if not tier:
        return {"delivery_tier": "baseline", "tier_layer": None, "tier_basis": "分档投递开关关闭，按全局策略投递"}
    return {"delivery_tier": tier["tier"], "tier_layer": tier.get("layer"), "tier_basis": tier.get("basis"),
            "tier_model": tier.get("normalized")}


def retrieval_state(payload: dict, *, hook_input: dict | None = None, config: dict | None = None,
                    entry: str = "recall_hook") -> dict:
    """注入回执的检索状态（加在 hook-output 回执的 ``retrieval_state`` 字段，并写入轨迹）。"""
    candidates = compact_candidates(payload)
    ident = _identity(entry, hook_input)
    if payload.get("host_id"):
        ident["host_id"] = payload["host_id"]
    return {
        "schema": STATE_SCHEMA,
        **ident,
        "check_id": payload.get("hook_invocation_id"),
        "memory_action": payload.get("memory_action"),
        "memory_policy": payload.get("memory_policy"),
        "admission_policy": payload.get("admission_policy"),
        "source_revision": payload.get("source_revision"),
        "policy": policy_fingerprint(config),
        "code": code_version(),
        "bank_snapshot": bank_snapshot(candidates.get("max_mentioned_at")),
        "candidates": candidates,
        **delivery_tier_state(ident.get("model_id")),
    }


def _shrink(record: dict) -> dict:
    """单条记录超过上限时逐步砍候选，保证几十 KB 内。"""
    data = json.dumps(record, ensure_ascii=False)
    state = record.get("retrieval_state") or record
    cands = state.get("candidates") if isinstance(state, dict) else None
    while len(data.encode()) > MAX_RECORD_BYTES and cands and cands.get("items"):
        cands["items"] = cands["items"][: max(0, len(cands["items"]) // 2)]
        cands["truncated"] = True
        data = json.dumps(record, ensure_ascii=False)
    return record


def append_trace(record: dict, *, config: dict | None = None, root: Path | None = None) -> bool:
    """追加一条轨迹记录；任何失败都返回 False，不抛异常。"""
    try:
        if os.environ.get("EVOLVING_PROFILE_TURN_TRACE", "1") == "0":
            return False
        # 测试进程没有显式指定轨迹目录时一律不落盘，避免写进真实状态目录。
        if root is None and os.environ.get("PYTEST_CURRENT_TEST") and not (
                os.environ.get("EVOLVING_PROFILE_TURN_TRACE_ROOT") or (config or {}).get("turnTraceRoot")):
            return False
        now = _dt.datetime.now(_dt.timezone.utc)
        record = _shrink({"schema": SCHEMA, "at": now.isoformat(), **record})
        line = (json.dumps(record, ensure_ascii=False, default=str) + "\n").encode("utf-8")
        target = Path(root) if root else trace_root(config)
        target.mkdir(parents=True, exist_ok=True)
        path = target / (now.strftime("%Y-%m-%d") + ".jsonl")
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
        return True
    except Exception as quiet_exc:
        _note_quiet("turn_trace.append_trace", quiet_exc)
        return False


def record_injection(payload: dict, *, hook_input: dict | None = None, config: dict | None = None,
                     context_sha256: str | None = None) -> dict | None:
    """钩子注入后调用：返回 retrieval_state（供写进现有回执），同时追加轨迹。失败返回 None。"""
    try:
        state = retrieval_state(payload, hook_input=hook_input, config=config)
        append_trace({
            "kind": "injection",
            "check_id": payload.get("hook_invocation_id"),
            "session_id": payload.get("session_id"),
            "turn_id": payload.get("turn_id"),
            "query_id": payload.get("query_id"),
            "prompt_fingerprint": payload.get("prompt_fingerprint"),
            "prompt_origin": payload.get("prompt_origin"),
            "execution_mode": payload.get("execution_mode"),
            "injection_receipt_state": payload.get("injection_receipt_state"),
            "injected_ids": list(payload.get("injected_ids") or [])[:MAX_CANDIDATES],
            "context_sha256": context_sha256,
            "retrieval_state": state,
        }, config=config)
        return state
    except Exception as quiet_exc:
        _note_quiet("turn_trace.record_injection", quiet_exc)
        return None


def record_tool_call(event: dict, value: dict | None, *, args: dict | None = None) -> dict | None:
    """MCP 工具调用审计事件之后调用：返回追加到事件里的 ``retrieval_state``，并写轨迹。"""
    try:
        state = {
            "schema": STATE_SCHEMA,
            **_identity("mcp_tool", None),
            "check_id": event.get("check_id"),
            "policy": policy_fingerprint(None),
            "code": {**code_version(), "adapter_build_sha256": event.get("adapter_build_sha256")},
            "bank_snapshot": bank_snapshot(),
            "candidates": tool_candidates(value or {}),
            "arguments_shape": {k: type(v).__name__ for k, v in (args or {}).items()},
        }
        state.update(delivery_tier_state(state.get("model_id")))
        if event.get("host_id"):
            state["host_id"] = event["host_id"]
        keep = ("tool", "check_id", "session_id", "turn_id", "hook_invocation_id", "binding_state",
                "tool_call_id", "plane", "stage", "purpose", "returned_count", "candidate_count",
                "source_read_count", "memory_id", "failed", "status", "error_kind")
        append_trace({"kind": "tool_call", **{k: event.get(k) for k in keep if k in event},
                      "retrieval_state": state})
        return state
    except Exception as quiet_exc:
        _note_quiet("turn_trace.record_tool_call", quiet_exc)
        return None


# ---------------------------------------------------------------- 读取

def _iter_trace_files(root: Path, days: int | None):
    files = sorted(root.glob("*.jsonl"), reverse=True)
    return files[:days] if days else files


def load_turn_trace(check_id: str, *, root: Path | None = None, audit_root: Path | None = None,
                    days: int | None = None) -> dict:
    """按 check_id 拼出一轮完整轨迹：注入回执 + 该轮所有 EP 工具调用。

    主数据来自 turn-traces；旧轮次（B6 之前）回退到 memory-route-receipts 的
    tool_events 与 mcp-tool-activity.jsonl，标明 ``source``。
    """
    check_id = str(check_id or "").strip()
    trace = {"check_id": check_id, "injection": None, "tool_calls": [], "sources": [], "complete": False}
    if not check_id:
        return trace
    root = Path(root) if root else trace_root()
    seen_calls: set = set()
    if root.is_dir():
        for path in _iter_trace_files(root, days):
            try:
                handle = path.open(encoding="utf-8")
            except OSError:
                continue
            with handle:
                for line in handle:
                    if check_id not in line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if row.get("check_id") != check_id and row.get("hook_invocation_id") != check_id:
                        continue
                    if row.get("kind") == "injection" and trace["injection"] is None:
                        trace["injection"] = row
                    elif row.get("kind") == "tool_call":
                        key = row.get("tool_call_id") or json.dumps(row, sort_keys=True)[:200]
                        if key not in seen_calls:
                            seen_calls.add(key)
                            trace["tool_calls"].append(row)
        if trace["injection"] or trace["tool_calls"]:
            trace["sources"].append("turn-traces")

    audit = Path(audit_root) if audit_root else state_root() / "audit"
    if not trace["tool_calls"]:
        receipt_path = audit / "memory-route-receipts" / (hashlib.sha256(check_id.encode()).hexdigest() + ".json")
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            for event in receipt.get("tool_events") or []:
                key = event.get("tool_call_id")
                if key not in seen_calls:
                    seen_calls.add(key)
                    trace["tool_calls"].append({"kind": "tool_call", "legacy": True, **event})
            trace["route_receipt"] = {k: receipt.get(k) for k in (
                "recommended_route", "minimum_action", "route_required", "delivery_state", "prompt_binding")}
            trace["sources"].append("memory-route-receipts")
        except (OSError, ValueError):
            pass
    if trace["injection"] is None:
        hook_dir = audit / "hook-output-receipts"
        for lane in ("production", "diagnostic"):
            for path in (hook_dir / lane).glob("*.json") if (hook_dir / lane).is_dir() else []:
                try:
                    text = path.read_text(encoding="utf-8")
                except OSError:
                    continue
                if check_id not in text:
                    continue
                try:
                    receipt = json.loads(text)
                except ValueError:
                    continue
                if receipt.get("hook_invocation_id") == check_id:
                    trace["injection"] = {"kind": "injection", "legacy": True, "check_id": check_id,
                                          "session_id": receipt.get("session_id"),
                                          "turn_id": receipt.get("turn_id"),
                                          "injected_ids": receipt.get("injected_ids"),
                                          "retrieval_state": receipt.get("retrieval_state")
                                          or {"candidates": compact_candidates(receipt)}}
                    trace["sources"].append("hook-output-receipts")
                    break
            if trace["injection"]:
                break
    trace["tool_calls"].sort(key=lambda r: str(r.get("at") or r.get("invocation_started_at") or ""))
    trace["complete"] = bool(trace["injection"] and (trace["injection"].get("retrieval_state") or {}).get("policy"))
    return trace
