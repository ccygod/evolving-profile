"""补录脚本：干跑不写任何东西且不打印原文；--apply 经假接口提交、校验哈希、写撤回清单；撤回默认只演示。数据全为虚构。"""
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("backfill_missing", HERE / "backfill-missing-user-turns.py")
bf = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bf)

SID = "11111111-2222-3333-4444-555555555555"
USER = "请把第三节改短一点，这是虚构的补录原话"
TS = "2026-11-20T08:00:00.000Z"
REMINDER = "<system-reminder>\n虚构提醒\n</system-reminder>\n"


def make_projects(tmp_path, text=USER):
    folder = tmp_path / "projects" / "-some-project"
    folder.mkdir(parents=True)
    rows = [
        {"type": "user", "timestamp": TS, "message": {"role": "user", "content": REMINDER + text}},
        {"type": "assistant", "timestamp": "2026-11-20T08:00:05.000Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "已改短"}]}},
        {"type": "user", "timestamp": "2026-11-20T08:01:00.000Z", "message": {"role": "user", "content": "下一个问题"}},
    ]
    (folder / f"{SID}.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    return tmp_path / "projects"


def make_manifest(tmp_path, sha=None, chars=None):
    entry = {"session_id": SID, "message_ts": TS, "chars": chars if chars is not None else len(USER),
             "sha256_12": sha or hashlib.sha256(USER.encode()).hexdigest()[:12], "cls": "real", "found_in_bank_same_session": False}
    noise = [{"session_id": SID, "message_ts": TS, "chars": 9, "sha256_12": "0" * 12, "cls": "host_generated", "found_in_bank_same_session": None},
             {"session_id": "other", "message_ts": TS, "chars": 9, "sha256_12": "1" * 12, "cls": "real", "found_in_bank_same_session": True}]
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps([entry, *noise]), encoding="utf-8")
    return path


class FakeClient:
    def __init__(self):
        self.calls, self.requests = [], []

    def retain(self, **kwargs):
        self.calls.append(kwargs)
        return {"success": True, "operation_id": "op-1"}

    def _request(self, method, path, body=None, timeout=0):
        self.requests.append((method, path))
        return {}


def run(args, client=None, capsys=None):
    code = bf.main(args, client_factory=(lambda: client) if client else None)
    return code, json.loads(capsys.readouterr().out)


def test_dry_run_prints_lengths_and_hashes_but_no_text_and_calls_nothing(tmp_path, capsys):
    client = FakeClient()
    code, out = run(["--manifest", str(make_manifest(tmp_path)), "--projects-dir", str(make_projects(tmp_path))], client, capsys)
    assert code == 0 and out["mode"] == "dry-run" and out["manifest_entries"] == 1
    doc = out["documents"][0]
    assert doc["user_messages"] == 1 and doc["chars"] > 0 and doc["content_sha256"] and "content" not in doc
    assert not client.calls and not (tmp_path / "out").exists()
    assert USER not in json.dumps(out, ensure_ascii=False) and "已改短" not in json.dumps(out, ensure_ascii=False)


def test_apply_submits_one_document_per_session_with_source_marker_and_writes_revert_manifest(tmp_path, capsys):
    client = FakeClient()
    out_dir = tmp_path / "out"
    code, out = run(["--manifest", str(make_manifest(tmp_path)), "--projects-dir", str(make_projects(tmp_path)),
                     "--bank-id", "test-bank", "--out-dir", str(out_dir), "--apply"], client, capsys)
    assert code == 0 and len(client.calls) == 1
    call = client.calls[0]
    assert call["bank_id"] == "test-bank" and call["document_id"].startswith("claude-desktop-backfill-")
    assert call["metadata"]["session_ids"] == SID and call["metadata"]["source"] == bf.SOURCE and call["metadata"]["backfill"] == "true"
    assert call["metadata"]["source_attribution_required"] == "role_quote_v1" and call["metadata"]["retention_write_policy"] == "per_turn_v1"
    assert "补录" in call["context"] and SID in call["context"]
    messages = json.loads(call["content"])
    assert [m["role"] for m in messages] == ["user", "assistant"] and messages[0]["content"] == USER  # 提醒块已剥
    assert all(m["write_policy"]["knowledge_allowed"] is True and m["write_policy"]["version"] == 1 for m in messages)
    assert all(m["source_record"]["session_id"] == SID for m in messages)
    manifest = json.loads(Path(out["submitted"]["manifest_path"]).read_text())
    assert manifest["bank_id"] == "test-bank" and manifest["documents"][0]["document_id"] == call["document_id"]
    assert "content" not in manifest["documents"][0]
    assert oct(Path(out["submitted"]["manifest_path"]).stat().st_mode & 0o777) == "0o600"


def test_document_id_is_stable_so_a_rerun_overwrites_instead_of_duplicating(tmp_path, capsys):
    args = ["--manifest", str(make_manifest(tmp_path)), "--projects-dir", str(make_projects(tmp_path))]
    _, first = run(args, FakeClient(), capsys)
    _, second = run(args, FakeClient(), capsys)
    assert first["documents"][0]["document_id"] == second["documents"][0]["document_id"]


def test_hash_mismatch_is_skipped_and_apply_refuses(tmp_path, capsys):
    client = FakeClient()
    code, out = run(["--manifest", str(make_manifest(tmp_path, sha="f" * 12)), "--projects-dir", str(make_projects(tmp_path)),
                     "--out-dir", str(tmp_path / "out"), "--apply"], client, capsys)
    assert code == 2 and out["skipped"][0]["reason"] == "hash_mismatch" and not client.calls


def test_missing_source_file_is_reported(tmp_path, capsys):
    (tmp_path / "projects").mkdir()
    _, out = run(["--manifest", str(make_manifest(tmp_path)), "--projects-dir", str(tmp_path / "projects")], FakeClient(), capsys)
    assert out["documents"] == [] and out["skipped"][0]["reason"] == "source_files=0"


def test_revert_is_dry_run_by_default_then_deletes_listed_documents_only(tmp_path, capsys):
    client = FakeClient()
    _, out = run(["--manifest", str(make_manifest(tmp_path)), "--projects-dir", str(make_projects(tmp_path)),
                  "--bank-id", "test-bank", "--out-dir", str(tmp_path / "out"), "--apply"], client, capsys)
    path = out["submitted"]["manifest_path"]
    _, plan = run(["--revert", path], client, capsys)
    assert plan["would_delete"] == [out["documents"][0]["document_id"]] and not client.requests
    _, done = run(["--revert", path, "--apply"], client, capsys)
    assert done["deleted"] == plan["would_delete"] and [m for m, _ in client.requests] == ["DELETE"]
    assert "test-bank" in client.requests[0][1]


def test_explicit_no_memory_instruction_in_the_turn_is_skipped_and_apply_refuses(tmp_path, capsys):
    text = "请不要把这段写入记忆，这是虚构的原话"
    manifest = make_manifest(tmp_path, sha=hashlib.sha256(text.encode()).hexdigest()[:12], chars=len(text))
    client = FakeClient()
    code, out = run(["--manifest", str(manifest), "--projects-dir", str(make_projects(tmp_path, text)),
                     "--out-dir", str(tmp_path / "out"), "--apply"], client, capsys)
    assert code == 2 and out["skipped"][0]["reason"] == "write_policy_prohibited" and not client.calls
