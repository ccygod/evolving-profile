#!/usr/bin/env python3
"""写入失败的落盘待重试队列（A3）：失败的提交连同负载存盘，可列出、重放、放弃。

放在宿主提交路径之外：提交路径只调用 ``enqueue(...)``（永不抛错、不联网、不调模型），其余都是命令行。

  retain_failed_queue.py list
  retain_failed_queue.py replay [--id ID] [--api-url URL] [--apply]   # 默认只演示；--apply 才提交
  retain_failed_queue.py abandon ID [--reason 文字]                     # 移到 quarantine/，不删
  retain_failed_queue.py status                                         # 各目录条数

目录（状态目录下 retain-failed/，目录 700、文件 600，负载里可能含用户原话）：
  pending/     等待重放
  quarantine/  放弃的条目（原样保留，供事后查看）
  done/        已重放成功；负载正文已替换为长度与哈希（正文早已进库），保留文档号与结果

幂等：条目号由 库+文档号+去重键 决定，同一次失败反复入队只有一份；重放时带上原提交的 operation_id 与
document_id（与 retention_worker 同一套：operation_id 是 uuid5(NAMESPACE_URL, "ep-retain:库:批次号") ），
API 侧按同一文档号覆盖，重放前先问该 operation_id 的状态，已完成或进行中就不再提交。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "ep.retain_failed.v1"
STATE = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")
DIRS = ("pending", "quarantine", "done")


def queue_root(root: Path | None = None) -> Path:
    return Path(root) if root else STATE / "retain-failed"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def dedupe_key(bank_id: str, document_id: str) -> str:
    """与 retention_worker 同一公式：batch_id 即文档号去掉宿主前缀后的部分，这里直接用文档号保证稳定。"""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"ep-retain:{bank_id}:{document_id}"))


def _write(path: Path, value: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def enqueue(bank_id: str, item: dict, error, *, operation_id: str | None = None, source: str = "unknown",
            root: Path | None = None) -> str | None:
    """提交失败时调用。返回条目号；任何异常都吞掉并返回 None（绝不影响宿主提交路径）。"""
    try:
        document_id = str(item.get("document_id") or "")
        op = operation_id or dedupe_key(bank_id, document_id)
        entry_id = _sha(f"{bank_id}\n{document_id}\n{op}")[:20]
        base = queue_root(root)
        for state in ("done", "quarantine"):  # 已处理过的同一次提交不重新入队
            if (base / state / f"{entry_id}.json").exists():
                return entry_id
        path = base / "pending" / f"{entry_id}.json"
        existing = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        entry = existing or {"schema": SCHEMA, "entry_id": entry_id, "created_at": _now(), "attempts": 0}
        entry.update(bank_id=bank_id, api_path=f"/v1/default/banks/{urllib.parse.quote(bank_id, safe='')}/memories",
                     body={"async": True, "operation_id": op, "items": [item]}, operation_id=op, document_id=document_id,
                     source=source, last_error=type(error).__name__ if isinstance(error, BaseException) else str(error)[:80],
                     updated_at=_now())
        entry["attempts"] = int(entry.get("attempts", 0)) + (1 if existing else 0)
        _write(path, entry)
        return entry_id
    except Exception:  # noqa: BLE001
        return None


def _entries(root: Path | None, state: str = "pending") -> list[dict]:
    directory = queue_root(root) / state
    rows = []
    for path in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        try:
            rows.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return sorted(rows, key=lambda r: r.get("created_at", ""))


def summary(entry: dict) -> dict:
    """不含正文的一行视图。"""
    content = ((entry.get("body") or {}).get("items") or [{}])[0].get("content") or ""
    return {"entry_id": entry["entry_id"], "bank_id": entry.get("bank_id"), "document_id": entry.get("document_id"),
            "operation_id": entry.get("operation_id"), "source": entry.get("source"), "attempts": entry.get("attempts", 0),
            "last_error": entry.get("last_error"), "created_at": entry.get("created_at"),
            "content_chars": entry.get("content_chars", len(content)), "content_sha256": entry.get("content_sha256") or _sha(content)[:16]}


def abandon(entry_id: str, reason: str = "", root: Path | None = None) -> bool:
    base = queue_root(root)
    src = base / "pending" / f"{entry_id}.json"
    if not src.exists():
        return False
    entry = json.loads(src.read_text(encoding="utf-8"))
    entry.update(abandoned_at=_now(), abandon_reason=reason[:200])
    _write(base / "quarantine" / f"{entry_id}.json", entry)
    src.unlink()
    return True


def _finish(entry: dict, result: str, root: Path | None) -> None:
    base = queue_root(root)
    info = summary(entry)
    done = {k: v for k, v in entry.items() if k != "body"}
    done.update(replayed_at=_now(), replay_result=result, content_chars=info["content_chars"], content_sha256=info["content_sha256"])
    _write(base / "done" / f"{entry['entry_id']}.json", done)
    (base / "pending" / f"{entry['entry_id']}.json").unlink()


def replay(client, *, entry_id: str | None = None, apply: bool = False, root: Path | None = None) -> list[dict]:
    out = []
    for entry in _entries(root):
        if entry_id and entry["entry_id"] != entry_id:
            continue
        row = summary(entry)
        if not apply:
            out.append({**row, "action": "would_replay"})
            continue
        try:
            status = None
            try:
                status = client.operation_status(entry["bank_id"], entry["operation_id"]).get("status")
            except RuntimeError as exc:
                if "HTTP 404" not in str(exc):
                    raise
            if status in {"completed", "pending", "processing", "running"}:
                if status == "completed":
                    _finish(entry, "already_completed", root)
                out.append({**row, "action": "skipped_" + status})
                continue
            response = client._request("POST", entry["api_path"], entry["body"], timeout=30)
            if not response.get("success"):
                raise RuntimeError("acceptance_missing")
            _finish(entry, "replayed:" + str(response.get("operation_id")), root)
            out.append({**row, "action": "replayed", "operation_id": response.get("operation_id")})
        except Exception as exc:  # noqa: BLE001 - 失败留在 pending，记次数
            entry["attempts"] = int(entry.get("attempts", 0)) + 1
            entry["last_error"] = type(exc).__name__
            entry["updated_at"] = _now()
            _write(queue_root(root) / "pending" / f"{entry['entry_id']}.json", entry)
            out.append({**row, "action": "failed", "error": type(exc).__name__})
    return out


def _client(api_url: str):
    here = Path(__file__).resolve().parent
    for root in (here.parent / "host-adapter", STATE / "runtime" / "host-adapter"):
        if (root / "lib" / "client.py").is_file():
            sys.path.insert(0, str(root))
            from lib.client import HindsightClient
            return HindsightClient(api_url, os.environ.get("EVOLVING_PROFILE_API_TOKEN"))
    raise SystemExit("找不到 host-adapter/lib/client.py")


def main(argv=None, client_factory=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["list", "replay", "abandon", "status"])
    p.add_argument("entry", nargs="?")
    p.add_argument("--id")
    p.add_argument("--reason", default="")
    p.add_argument("--api-url", default=os.environ.get("EVOLVING_PROFILE_API_URL") or "http://127.0.0.1:12088")
    p.add_argument("--root", type=Path)
    p.add_argument("--apply", action="store_true")
    a = p.parse_args(argv)
    if a.command == "list":
        print(json.dumps([summary(e) for e in _entries(a.root)], ensure_ascii=False, indent=2))
    elif a.command == "status":
        base = queue_root(a.root)
        print(json.dumps({d: len(list((base / d).glob("*.json"))) if (base / d).is_dir() else 0 for d in DIRS}))
    elif a.command == "abandon":
        if not a.entry:
            p.error("abandon 需要条目号")
        ok = abandon(a.entry, a.reason, a.root)
        print(json.dumps({"abandoned": ok}))
        return 0 if ok else 1
    else:
        client = (client_factory or (lambda: _client(a.api_url)))() if a.apply else None
        print(json.dumps(replay(client, entry_id=a.id, apply=a.apply, root=a.root), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
