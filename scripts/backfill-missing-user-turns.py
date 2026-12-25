#!/usr/bin/env python3
"""补录旧版桌面端转换器丢掉的用户原话（旧版转换器的缺陷：以提醒块开头的用户消息被整条丢弃）。

按缺失清单（只含会话号、时间、长度、哈希，不含原文）回到原始会话 jsonl 里取出缺失的用户原话和它所在轮的
助手回复，每个会话组一份小文档，经现有 retain 接口提交。文档带原会话号和"补录"来源标记；文档号由会话号与
消息哈希决定，重复执行只会覆盖同一份文档，不会生出新的。

  默认只打印"将提交什么"（会话、条数、字符数、内容哈希、词元估算），不打印任何原文，也不写任何东西。
  --apply          才真正提交，并把可用于撤回的清单写到 --out-dir（默认状态目录下 backfill-missing-turns/）。
  --revert 清单    按撤回清单删除这些文档（同样默认只演示，--apply 才执行）；删前逐份核对文档确属本批次，
                   此前已存在或被别的批次覆盖的拒删并报告；每份结果逐行记到 <清单>.reverted.jsonl。
  --scope confirmed|upper   confirmed=确认缺失（真用户原话且同会话文档里没找到）；
                            upper=再加不超过 10 字的短消息，是上限。

校验：每条消息用"现行转换器剥离后的文本"算 sha256 前 12 位，必须与清单一致，否则该条跳过并报告，不提交。
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
STATE = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")
SOURCE = "claude-desktop-legacy-gap-backfill"
MAX_ASSISTANT_CHARS = 4000
MAX_ASSISTANT_MESSAGES = 3


def _first_dir(*candidates: Path) -> Path | None:
    return next((c for c in candidates if c.is_dir()), None)


def load_converter():
    root = _first_dir(REPO / "claude-code", STATE / "claude-code")
    if root is None:
        raise SystemExit("找不到 desktop_rollout.py（源码树 claude-code/ 或状态目录 claude-code/）")
    sys.path.insert(0, str(root))
    import desktop_rollout  # noqa: E402
    return desktop_rollout


def load_client_class():
    root = _first_dir(REPO / "host-adapter", STATE / "runtime" / "host-adapter")
    if root is None:
        raise SystemExit("找不到 host-adapter/lib/client.py")
    sys.path.insert(0, str(root))
    from lib.client import HindsightClient  # noqa: E402
    return HindsightClient


def load_retention_policy():
    root = _first_dir(REPO / "host-adapter", STATE / "runtime" / "host-adapter")
    if root is None:
        raise SystemExit("找不到 host-adapter/lib/retention_policy.py")
    sys.path.insert(0, str(root))
    from lib import retention_policy  # noqa: E402
    return retention_policy


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def select(manifest: list[dict], scope: str) -> list[dict]:
    chosen = [x for x in manifest if x.get("cls") == "real" and x.get("found_in_bank_same_session") is False]
    if scope == "upper":
        chosen += [x for x in manifest if x.get("cls") == "real_short"]
    return chosen


def build_documents(entries: list[dict], projects_dir: Path, converter, policy_module=None) -> tuple[list[dict], list[dict]]:
    """返回 (文档列表, 跳过的条目及原因)。文档里含原文，只用于提交，不打印。"""
    policy_module = policy_module or load_retention_policy()
    by_session: dict[str, list[dict]] = {}
    for item in entries:
        by_session.setdefault(item["session_id"], []).append(item)
    documents, skipped = [], []
    for sid, items in sorted(by_session.items()):
        files = glob.glob(str(projects_dir / "*" / f"{sid}.jsonl"))
        if len(files) != 1:
            skipped += [{"session_id": sid, "sha256_12": i["sha256_12"], "reason": f"source_files={len(files)}"} for i in items]
            continue
        messages = converter.read_messages(files[0])
        turns = []
        for item in sorted(items, key=lambda i: i["message_ts"]):
            index = next((n for n, m in enumerate(messages) if m[0] == "user" and m[2] == item["message_ts"]), None)
            if index is None:
                skipped.append({"session_id": sid, "sha256_12": item["sha256_12"], "reason": "message_not_found"})
                continue
            text = messages[index][1]
            if digest(text)[:12] != item["sha256_12"] or len(text) != item["chars"]:
                skipped.append({"session_id": sid, "sha256_12": item["sha256_12"], "reason": "hash_mismatch"})
                continue
            replies = []
            for role, reply, ts in messages[index + 1:]:
                if role == "user":
                    break
                if len(replies) < MAX_ASSISTANT_MESSAGES:
                    replies.append({"role": "assistant", "content": reply[:MAX_ASSISTANT_CHARS], "timestamp": ts})
            turn = [{"role": "user", "content": text, "timestamp": messages[index][2]}] + replies
            # API 的写入闸门要求每条消息带 write_policy 与 source_record；缺了整份会被拒，
            # 且没有 role_quote_v1 就不会做来源角色核验。字段形态与正常留存路径一致。
            policy = policy_module.turn_write_policy(turn)
            if policy.get("knowledge_allowed") is not True:
                skipped.append({"session_id": sid, "sha256_12": item["sha256_12"], "reason": "write_policy_prohibited"})
                continue
            for msg in turn:
                msg["source_record"] = {
                    "transcript_path": files[0], "session_id": sid, "recorded_at": msg.get("timestamp"),
                    "time_semantics": "host_recorded_time_not_claim_valid_time",
                    "actor_identity": "host_role_only; human_or_agent_initiator_not_independently_verified",
                }
                msg["write_policy"] = policy
            turns.append((item, turn))
        if not turns:
            continue
        content = json.dumps([m for _, t in turns for m in t], ensure_ascii=False)
        hashes = sorted(i["sha256_12"] for i, _ in turns)
        doc_id = "claude-desktop-backfill-" + digest(sid + ":" + ",".join(hashes))[:24]
        documents.append({
            "document_id": doc_id, "session_id": sid, "message_hashes": hashes, "user_messages": len(turns),
            "content": content, "content_sha256": digest(content)[:16], "chars": len(content),
            "estimated_tokens": max(1, len(content) // 2),  # CJK 为主，按每 2 字符 1 词元保守估
        })
    return documents, skipped


def metadata_for(doc: dict, batch_id: str) -> dict:
    return {"source": SOURCE, "backfill": "true", "backfill_batch": batch_id, "session_ids": doc["session_id"],
            "origin_agent": "claude-desktop", "retention_write_policy": "per_turn_v1", "source_attribution_required": "role_quote_v1",
            "retained_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "estimated_tokens": str(doc["estimated_tokens"])}


def public_view(doc: dict) -> dict:
    return {k: v for k, v in doc.items() if k != "content"}


def default_bank() -> str:
    return json.loads((STATE / "guidance-v1" / "guidance-v1.json").read_text(encoding="utf-8"))["bank_id"]


def _doc_path(bank_id: str, doc_id: str) -> str:
    import urllib.parse
    return f"/v1/default/banks/{urllib.parse.quote(bank_id, safe='')}/documents/{urllib.parse.quote(doc_id, safe='')}"


def fetch_document(client, bank_id: str, doc_id: str):
    """只读查文档：不存在返回 None；其他错误抛出（调用方当作"无法确认"处理）。"""
    try:
        return client._request("GET", _doc_path(bank_id, doc_id), timeout=15)
    except RuntimeError as exc:
        if "HTTP 404" in str(exc):
            return None
        raise


def document_batch(record) -> str | None:
    """文档上记的补录批次号（retain 的 metadata 落在 retain_params.metadata；也兼容 document_metadata）。"""
    if not isinstance(record, dict):
        return None
    for meta in ((record.get("retain_params") or {}).get("metadata"), record.get("document_metadata")):
        if isinstance(meta, dict) and meta.get("backfill_batch"):
            return str(meta["backfill_batch"])
    return None


def _append(path: Path, rows: list[dict]) -> None:
    new = not path.exists()
    with path.open("a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    if new:
        path.chmod(0o600)


def submit(documents, client, bank_id, out_dir: Path) -> dict:
    """逐份提交。撤回清单先写表头，每份提交前后各追加一行（中途失败也留得下已提交的部分）。
    提交前只读查文档是否已存在：已存在的不提交（覆盖会丢掉原内容且撤回时无法区分），记为 preexisting。"""
    batch_id = "backfill-" + time.strftime("%Y%m%d%H%M%S", time.gmtime())
    out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = out_dir / f"{batch_id}.jsonl"
    _append(path, [{"type": "header", "schema": "ep.backfill_revert.v2", "batch_id": batch_id, "bank_id": bank_id}])
    results = []
    for doc in documents:
        row = public_view(doc)
        try:
            existing = fetch_document(client, bank_id, doc["document_id"])
        except Exception as exc:  # noqa: BLE001
            row.update(ok=False, preexisting=None, error="existence_check_failed:" + type(exc).__name__)
        else:
            if existing is not None:
                row.update(ok=False, preexisting=True, skipped="document_already_exists", existing_batch=document_batch(existing))
            else:
                _append(path, [{"type": "pending", "document_id": doc["document_id"], "batch_id": batch_id}])
                try:
                    response = client.retain(bank_id=bank_id, content=doc["content"], document_id=doc["document_id"],
                                             context="补录：旧版转换器漏记的用户原话及所在轮助手回复，来源会话 " + doc["session_id"],
                                             metadata=metadata_for(doc, batch_id), observation_scopes="shared", timeout=30)
                    row.update(ok=bool(response.get("success")), preexisting=False, operation_id=response.get("operation_id"))
                except Exception as exc:  # noqa: BLE001 - 单份失败不影响其余，报告里留下类型
                    row.update(ok=False, preexisting=False, error=type(exc).__name__)
        _append(path, [{"type": "document", "batch_id": batch_id, **row}])
        results.append(row)
    return {"schema": "ep.backfill_revert.v2", "batch_id": batch_id, "bank_id": bank_id, "documents": results,
            "manifest_path": str(path)}


def read_revert_manifest(path: Path) -> dict:
    """v2 是逐行追加的 jsonl；v1 是整份 json（旧清单照样能撤）。pending 行没有后续 document 行的也列入（提交结果未知）。"""
    text = path.read_text(encoding="utf-8")
    if text.lstrip().startswith("{") and "\n{" not in text.strip():
        manifest = json.loads(text)
        return {"batch_id": manifest["batch_id"], "bank_id": manifest["bank_id"],
                "documents": [d for d in manifest["documents"] if d.get("ok")]}
    header, docs, pending = {}, {}, {}
    for line in text.splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if rec.get("type") == "header":
            header = rec
        elif rec.get("type") == "pending":
            pending[rec["document_id"]] = rec
        elif rec.get("type") == "document":
            docs[rec["document_id"]] = rec
            pending.pop(rec["document_id"], None)
    chosen = [d for d in docs.values() if d.get("ok") or (d.get("preexisting") is False and d.get("error"))]
    chosen += [{"document_id": k, "result_unknown": True} for k in pending]
    return {"batch_id": header.get("batch_id"), "bank_id": header.get("bank_id"), "documents": chosen,
            "refused_preexisting": [d["document_id"] for d in docs.values() if d.get("preexisting")]}


def revert(manifest_path: Path, client, apply: bool) -> dict:
    """按清单撤回。删之前逐份只读核对：文档上的补录批次号必须是本批次，否则拒删并报告（文档此前已存在、
    被别的批次覆盖、或已不存在）。每份的处理结果逐行写到 <清单>.reverted.jsonl。"""
    manifest = read_revert_manifest(manifest_path)
    batch_id, bank_id = manifest["batch_id"], manifest["bank_id"]
    if not batch_id or not bank_id:
        raise SystemExit("撤回清单缺表头（batch_id / bank_id），无法核对批次")
    log_path = Path(str(manifest_path) + ".reverted.jsonl")
    plan, refused, deleted = [], [], []
    refused += [{"document_id": d, "reason": "preexisting_before_this_batch"} for d in manifest.get("refused_preexisting") or []]
    for doc in manifest["documents"]:
        doc_id = doc["document_id"]
        try:
            record = fetch_document(client, bank_id, doc_id)
        except Exception as exc:  # noqa: BLE001
            refused.append({"document_id": doc_id, "reason": "check_failed:" + type(exc).__name__})
            continue
        if record is None:
            refused.append({"document_id": doc_id, "reason": "not_found"})
            continue
        found = document_batch(record)
        if found != batch_id:
            refused.append({"document_id": doc_id, "reason": "not_this_batch", "document_batch": found})
            continue
        plan.append(doc_id)
    if not apply:
        return {"would_delete": plan, "refused": refused, "bank_id": bank_id, "batch_id": batch_id}
    for item in refused:
        _append(log_path, [{"type": "refused", "batch_id": batch_id, **item}])
    for doc_id in plan:
        try:
            client._request("DELETE", _doc_path(bank_id, doc_id), timeout=30)
        except Exception as exc:  # noqa: BLE001
            _append(log_path, [{"type": "delete_failed", "batch_id": batch_id, "document_id": doc_id, "error": type(exc).__name__}])
            continue
        _append(log_path, [{"type": "deleted", "batch_id": batch_id, "document_id": doc_id,
                            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}])
        deleted.append(doc_id)
    return {"deleted": deleted, "refused": refused, "revert_log": str(log_path)}


def main(argv=None, client_factory=None, converter=None, policy_module=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--manifest", type=Path)
    p.add_argument("--projects-dir", type=Path, default=Path.home() / ".claude" / "projects")
    p.add_argument("--scope", choices=["confirmed", "upper"], default="confirmed")
    p.add_argument("--api-url", default=os.environ.get("EVOLVING_PROFILE_API_URL") or "http://127.0.0.1:12088")
    p.add_argument("--bank-id")
    p.add_argument("--out-dir", type=Path, default=STATE / "backfill-missing-turns")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--revert", type=Path)
    args = p.parse_args(argv)
    make_client = client_factory or (lambda: load_client_class()(args.api_url, os.environ.get("EVOLVING_PROFILE_API_TOKEN")))
    if args.revert:
        print(json.dumps(revert(args.revert, make_client(), args.apply), ensure_ascii=False, indent=2))
        return 0
    if not args.manifest:
        p.error("需要 --manifest")
    converter = converter or load_converter()
    entries = select(json.loads(args.manifest.read_text(encoding="utf-8")), args.scope)
    documents, skipped = build_documents(entries, args.projects_dir, converter, policy_module)
    report = {"mode": "apply" if args.apply else "dry-run", "scope": args.scope, "manifest_entries": len(entries),
              "documents": [public_view(d) for d in documents], "skipped": skipped,
              "total_chars": sum(d["chars"] for d in documents),
              "input_tokens_estimate": sum(d["estimated_tokens"] for d in documents)}
    report["total_tokens_estimate_x3"] = report["input_tokens_estimate"] * 3
    if args.apply:
        if skipped:
            print(json.dumps({**report, "refused": "有条目校验未过，先处理 skipped 再 --apply"}, ensure_ascii=False, indent=2))
            return 2
        result = submit(documents, make_client(), args.bank_id or default_bank(), args.out_dir)
        report["submitted"] = result
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if all(d["ok"] for d in result["documents"]) else 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
