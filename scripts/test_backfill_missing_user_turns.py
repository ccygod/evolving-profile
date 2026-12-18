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
    folder.mkdir(parents=True, exist_ok=True)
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
    """假接口：retain 存文档（含 retain_params.metadata），GET 不存在时 404，DELETE 删除。"""

    def __init__(self, docs=None):
        self.calls, self.requests, self.docs = [], [], dict(docs or {})

    def retain(self, **kwargs):
        self.calls.append(kwargs)
        self.docs[kwargs["document_id"]] = {"id": kwargs["document_id"], "retain_params": {"metadata": kwargs["metadata"]}}
        return {"success": True, "operation_id": "op-1"}

    def _request(self, method, path, body=None, timeout=0):
        self.requests.append((method, path))
        doc_id = path.rsplit("/", 1)[-1]
        if method == "GET":
            if doc_id not in self.docs:
                raise RuntimeError("HTTP 404 from fake: not found")
            return self.docs[doc_id]
        if method == "DELETE":
            self.docs.pop(doc_id, None)
        return {}

    def writes(self):
        return [r for r in self.requests if r[0] != "GET"]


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
    lines = [json.loads(ln) for ln in Path(out["submitted"]["manifest_path"]).read_text().splitlines()]
    assert lines[0]["type"] == "header" and lines[0]["bank_id"] == "test-bank"
    docs = [ln for ln in lines if ln["type"] == "document"]
    assert docs[0]["document_id"] == call["document_id"] and docs[0]["preexisting"] is False
    assert all("content" not in ln for ln in lines)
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
    assert plan["would_delete"] == [out["documents"][0]["document_id"]] and not client.writes()
    _, done = run(["--revert", path, "--apply"], client, capsys)
    assert done["deleted"] == plan["would_delete"] and [m for m, _ in client.writes()] == ["DELETE"]
    assert "test-bank" in client.writes()[0][1]
    log = [json.loads(ln) for ln in Path(done["revert_log"]).read_text().splitlines()]
    assert [(r["type"], r["document_id"]) for r in log] == [("deleted", plan["would_delete"][0])]


def _apply(tmp_path, client, capsys):
    return run(["--manifest", str(make_manifest(tmp_path)), "--projects-dir", str(make_projects(tmp_path)),
                "--bank-id", "test-bank", "--out-dir", str(tmp_path / "out"), "--apply"], client, capsys)


def test_preexisting_document_is_not_overwritten_and_never_deleted(tmp_path, capsys):
    """复审 B9：文档号是确定的；此前已存在的文档不提交（不覆盖），撤回也拒删并报告。"""
    probe = FakeClient()
    _, dry = run(["--manifest", str(make_manifest(tmp_path)), "--projects-dir", str(make_projects(tmp_path))], probe, capsys)
    doc_id = dry["documents"][0]["document_id"]
    client = FakeClient({doc_id: {"id": doc_id, "retain_params": {"metadata": {"source": "earlier"}}}})
    code, out = _apply(tmp_path, client, capsys)
    assert not client.calls and code == 1
    row = out["submitted"]["documents"][0]
    assert row["preexisting"] is True and row["skipped"] == "document_already_exists"
    _, done = run(["--revert", out["submitted"]["manifest_path"], "--apply"], client, capsys)
    assert done["deleted"] == [] and done["refused"][0]["reason"] == "preexisting_before_this_batch"
    assert doc_id in client.docs and not client.writes()


def test_revert_refuses_a_document_now_owned_by_another_batch(tmp_path, capsys):
    client = FakeClient()
    _, out = _apply(tmp_path, client, capsys)
    doc_id = out["documents"][0]["document_id"]
    client.docs[doc_id]["retain_params"]["metadata"]["backfill_batch"] = "backfill-other"
    _, plan = run(["--revert", out["submitted"]["manifest_path"]], client, capsys)
    assert plan["would_delete"] == [] and plan["refused"] == [{"document_id": doc_id, "reason": "not_this_batch", "document_batch": "backfill-other"}]


def test_manifest_lines_are_appended_before_and_after_each_submit(tmp_path, capsys):
    """中途崩溃也能撤：提交前已落 pending 行，读清单时没有结果行的 pending 也列入撤回范围。"""
    class Crash(FakeClient):
        def retain(self, **kwargs):
            super().retain(**kwargs)
            raise KeyboardInterrupt  # 模拟提交后进程被杀，结果行没写上
    client = Crash()
    with pytest.raises(KeyboardInterrupt):
        _apply(tmp_path, client, capsys)
    capsys.readouterr()
    [path] = list((tmp_path / "out").glob("*.jsonl"))
    assert [json.loads(ln)["type"] for ln in path.read_text().splitlines()] == ["header", "pending"]
    _, plan = run(["--revert", str(path)], client, capsys)
    assert plan["would_delete"] == list(client.docs)


def test_legacy_v1_manifest_still_reverts_with_batch_check(tmp_path, capsys):
    client = FakeClient({"doc-1": {"id": "doc-1", "retain_params": {"metadata": {"backfill_batch": "backfill-1"}}},
                         "doc-2": {"id": "doc-2", "retain_params": {"metadata": {"source": "other"}}}})
    path = tmp_path / "old.json"
    path.write_text(json.dumps({"schema": "ep.backfill_revert.v1", "batch_id": "backfill-1", "bank_id": "test-bank",
                                "documents": [{"document_id": "doc-1", "ok": True}, {"document_id": "doc-2", "ok": True}]}, indent=2))
    _, done = run(["--revert", str(path), "--apply"], client, capsys)
    assert done["deleted"] == ["doc-1"] and done["refused"][0]["document_id"] == "doc-2" and "doc-2" in client.docs


def test_explicit_no_memory_instruction_in_the_turn_is_skipped_and_apply_refuses(tmp_path, capsys):
    text = "请不要把这段写入记忆，这是虚构的原话"
    manifest = make_manifest(tmp_path, sha=hashlib.sha256(text.encode()).hexdigest()[:12], chars=len(text))
    client = FakeClient()
    code, out = run(["--manifest", str(manifest), "--projects-dir", str(make_projects(tmp_path, text)),
                     "--out-dir", str(tmp_path / "out"), "--apply"], client, capsys)
    assert code == 2 and out["skipped"][0]["reason"] == "write_policy_prohibited" and not client.calls
