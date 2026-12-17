"""H8：并发写的事务暂存、按批回退、非可信来源单独存放。

现状（已核对）：ProcessMemoryStore 的所有写方法都在"进程内可重入锁 + records.json.lock 的 flock"下做
读-改-写，写入用临时文件加原子替换，所以多个宿主同时写不会互相覆盖（见 test_process_staging 的多进程测试）。
两个遗留风险本轮已补：
1. 写入前没有 fsync，断电可能留下空文件；而读取遇到解析失败会退回"空库"，下一次写入就把整库覆盖成一条。
   -> _write 现在先 fsync 再替换；写路径读取遇到"非空却解析失败"改为抛 process_memory_store_unreadable。
2. 每次写都重写 65 MB，批量写入互相排队。
   -> 本模块提供可选的暂存日志：stage() 只往 `<库>.staging.jsonl` 追加一行（短锁、fsync），
   commit() 一次性并入；同一 batch_id 的暂存可在并入前整批撤销，并入后按批标记弃用（不删除）。
   默认不接入现有写路径（开关 EVOLVING_PROFILE_PROCESS_STAGED_WRITES 供调度者决定接入处）。

非可信来源（外部网页、他人消息、未经验证的助手自述）：route_record 把它们写进旁边独立的
`<库>.untrusted.json`（同样的存储类，同样的锁），记录带 `trust="untrusted"` 与原因；
默认检索只看可信库，要看非可信分区须显式打开它。
"""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

from . import platform_lock as fcntl
from .process_memory import ProcessMemoryStore, normalize_record

UNTRUSTED_SOURCE_TYPES = {"external_text", "web", "third_party_message", "assistant_self_report", "tool_output_unverified"}


def staged_writes_enabled() -> bool:
    return str(os.environ.get("EVOLVING_PROFILE_PROCESS_STAGED_WRITES", "0")).strip().casefold() in {"1", "true", "on", "yes"}


def journal_path(store: ProcessMemoryStore) -> Path:
    return store.path.with_name(store.path.stem + ".staging.jsonl")


def untrusted_store_for(store: ProcessMemoryStore) -> ProcessMemoryStore:
    return ProcessMemoryStore(store.path.with_name(store.path.stem + ".untrusted.json"))


def classify_trust(record: dict[str, Any]) -> tuple[str, str | None]:
    """返回 (trusted|untrusted, 原因)。拿不准按可信处理（宁多勿漏），只有明确标注才分流。"""
    source_type = str(record.get("source_type") or (record.get("memory_envelope") or {}).get("source_type") or "")
    if source_type in UNTRUSTED_SOURCE_TYPES:
        return "untrusted", f"source_type:{source_type}"
    if str(record.get("verifier_kind") or "") == "agent_self_report":
        return "untrusted", "verifier_kind:agent_self_report"
    if record.get("trust") == "untrusted":
        return "untrusted", str(record.get("untrusted_reason") or "marked_untrusted")
    return "trusted", None


def route_record(store: ProcessMemoryStore, record: dict[str, Any]) -> dict[str, Any]:
    """按来源把一条原始观察写入可信库或非可信分区（走各自的锁与原子写）。"""
    trust, reason = classify_trust(record)
    if trust == "trusted":
        return store.record_trajectory(record)
    target = untrusted_store_for(store)
    identity = record.get("process_memory_id") or f"pm_trace_{uuid.uuid4().hex}"
    row = normalize_record({**record, "process_memory_id": identity, "kind": "trace", "maturity": "observed",
                            "source_trace_ids": record.get("source_trace_ids") or [identity], "trust": "untrusted", "untrusted_reason": reason})
    return target._append(row)


# ---- 暂存日志 ----
def _append_line(path: Path, line: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(line, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        with os.fdopen(fd, "ab", closefd=False) as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def stage(store: ProcessMemoryStore, record: dict[str, Any], *, batch_id: str) -> dict[str, Any]:
    """把一条原始轨迹暂存进日志（还不在库里、也不可检索），返回规范化后的记录。"""
    identity = record.get("process_memory_id") or f"pm_trace_{uuid.uuid4().hex}"
    value = normalize_record({**record, "process_memory_id": identity, "kind": "trace", "maturity": "observed",
                              "source_trace_ids": record.get("source_trace_ids") or [identity], "staging_batch": batch_id})
    _append_line(journal_path(store), {"op": "add", "batch_id": batch_id, "record": value})
    return value


def _read_journal(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    lines = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            lines.append(json.loads(raw))
        except ValueError:
            continue  # 半行（崩溃时的尾部）忽略，其余照常
    return lines


def staged_batches(store: ProcessMemoryStore) -> dict[str, int]:
    reverted = {l["batch_id"] for l in _read_journal(journal_path(store)) if l.get("op") == "revert"}
    out: dict[str, int] = {}
    for line in _read_journal(journal_path(store)):
        if line.get("op") == "add" and line["batch_id"] not in reverted:
            out[line["batch_id"]] = out.get(line["batch_id"], 0) + 1
    return out


def revert_staged(store: ProcessMemoryStore, batch_id: str) -> None:
    """并入前整批撤销：追加墓碑行，提交时跳过该批。"""
    _append_line(journal_path(store), {"op": "revert", "batch_id": batch_id})


def commit(store: ProcessMemoryStore) -> dict[str, int]:
    """把日志里未撤销的批一次性并入库（一次读-改-写），然后清空日志。已在库里的 id 不重复并入。

    先拿库锁、再拿日志的 flock，读完并入后就地截断（同一个文件，不删除重建），
    所以并入期间到达的 stage() 要么在锁外等到截断之后追加，要么已经被读到——不会丢。"""
    path = journal_path(store)
    path.parent.mkdir(parents=True, exist_ok=True)
    with store.locked():
        fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            with os.fdopen(fd, "r+b", closefd=False) as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                try:
                    handle.seek(0)
                    lines = []
                    for raw in handle.read().decode("utf-8", errors="replace").splitlines():
                        try:
                            lines.append(json.loads(raw))
                        except ValueError:
                            continue
                    if not lines:
                        return {"committed": 0, "skipped_reverted": 0, "skipped_existing": 0}
                    reverted = {l["batch_id"] for l in lines if l.get("op") == "revert"}
                    data = store._read_strict()
                    existing = {str(r.get("process_memory_id")) for r in data["records"] if isinstance(r, dict)}
                    committed = skipped_reverted = skipped_existing = 0
                    for line in lines:
                        if line.get("op") != "add":
                            continue
                        if line["batch_id"] in reverted:
                            skipped_reverted += 1
                            continue
                        rid = str(line["record"].get("process_memory_id"))
                        if rid in existing:
                            skipped_existing += 1
                            continue
                        data["records"].append(line["record"])
                        existing.add(rid)
                        committed += 1
                    if committed:
                        store._write(data)
                    handle.truncate(0)
                    handle.flush()
                    os.fsync(handle.fileno())
                finally:
                    fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    return {"committed": committed, "skipped_reverted": skipped_reverted, "skipped_existing": skipped_existing}


def revert_committed(store: ProcessMemoryStore, batch_id: str) -> int:
    """已并入的批：标记弃用（不删除），可由人工把 status 改回。"""
    with store.locked():
        data = store._read_strict()
        n = 0
        for record in data["records"]:
            if isinstance(record, dict) and record.get("staging_batch") == batch_id and record.get("status") != "deprecated":
                record["status"] = "deprecated"
                record["reverted_batch"] = batch_id
                n += 1
        if n:
            store._write(data)
    return n
