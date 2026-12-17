"""失败提交的落盘队列：入队幂等且权限收紧、不抛错；重放默认只演示、先问状态再提交；放弃只移动不删。数据全为虚构。"""
import importlib.util
import json
import stat
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("retain_failed_queue", HERE / "retain_failed_queue.py")
rq = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rq)

ITEM = {"content": "虚构的待提交正文", "document_id": "codex-batch-abc", "metadata": {"session_ids": "s1"}}


class Client:
    def __init__(self, status=None, fail=False):
        self.status, self.fail, self.posts = status, fail, []

    def operation_status(self, bank_id, operation_id):
        if self.status is None:
            raise RuntimeError("HTTP 404 from x: nf")
        return {"status": self.status}

    def _request(self, method, path, body=None, timeout=0):
        if self.fail:
            raise RuntimeError("HTTP 500")
        self.posts.append((method, path, body))
        return {"success": True, "operation_id": body["operation_id"]}


def test_enqueue_is_idempotent_private_and_never_raises(tmp_path):
    first = rq.enqueue("bank-a", ITEM, RuntimeError("x"), source="retain.py", root=tmp_path)
    second = rq.enqueue("bank-a", ITEM, RuntimeError("x"), source="retain.py", root=tmp_path)
    assert first == second and len(list((tmp_path / "pending").glob("*.json"))) == 1
    path = tmp_path / "pending" / f"{first}.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    entry = json.loads(path.read_text())
    assert entry["attempts"] == 1 and entry["last_error"] == "RuntimeError" and entry["body"]["items"][0]["content"] == ITEM["content"]
    assert entry["operation_id"] == rq.dedupe_key("bank-a", "codex-batch-abc")
    assert rq.enqueue("b", None, "e", root=tmp_path) is None  # 坏输入吞掉


def test_list_shows_lengths_and_hash_but_never_text(tmp_path, capsys):
    rq.enqueue("bank-a", ITEM, "boom", root=tmp_path)
    assert rq.main(["list", "--root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "虚构的待提交正文" not in out and '"content_chars": 8' in out


def test_replay_defaults_to_dry_run(tmp_path):
    rq.enqueue("bank-a", ITEM, "boom", root=tmp_path)
    client = Client()
    rows = rq.replay(client, root=tmp_path)
    assert rows[0]["action"] == "would_replay" and not client.posts and len(list((tmp_path / "pending").glob("*.json"))) == 1


def test_apply_replays_with_original_dedupe_key_and_moves_to_done_without_text(tmp_path):
    entry_id = rq.enqueue("bank-a", ITEM, "boom", root=tmp_path)
    client = Client()
    rows = rq.replay(client, apply=True, root=tmp_path)
    assert rows[0]["action"] == "replayed"
    method, path, body = client.posts[0]
    assert body["operation_id"] == rq.dedupe_key("bank-a", "codex-batch-abc") and body["items"][0]["document_id"] == "codex-batch-abc"
    assert not list((tmp_path / "pending").glob("*.json"))
    done = json.loads((tmp_path / "done" / f"{entry_id}.json").read_text())
    assert "body" not in done and done["content_chars"] == 8 and "虚构的待提交正文" not in json.dumps(done, ensure_ascii=False)
    assert rq.enqueue("bank-a", ITEM, "again", root=tmp_path) == entry_id and not list((tmp_path / "pending").glob("*.json"))  # 已处理的不重新入队


def test_already_completed_operation_is_not_resubmitted(tmp_path):
    rq.enqueue("bank-a", ITEM, "boom", root=tmp_path)
    client = Client(status="completed")
    rows = rq.replay(client, apply=True, root=tmp_path)
    assert rows[0]["action"] == "skipped_completed" and not client.posts and len(list((tmp_path / "done").glob("*.json"))) == 1


def test_in_flight_operation_stays_pending(tmp_path):
    rq.enqueue("bank-a", ITEM, "boom", root=tmp_path)
    rows = rq.replay(Client(status="processing"), apply=True, root=tmp_path)
    assert rows[0]["action"] == "skipped_processing" and len(list((tmp_path / "pending").glob("*.json"))) == 1


def test_failed_replay_keeps_entry_and_counts_attempt(tmp_path):
    entry_id = rq.enqueue("bank-a", ITEM, "boom", root=tmp_path)
    rows = rq.replay(Client(fail=True), apply=True, root=tmp_path)
    assert rows[0]["action"] == "failed"
    assert json.loads((tmp_path / "pending" / f"{entry_id}.json").read_text())["attempts"] == 1


def test_abandon_moves_to_quarantine_and_keeps_payload(tmp_path):
    entry_id = rq.enqueue("bank-a", ITEM, "boom", root=tmp_path)
    assert rq.abandon(entry_id, "不再需要", tmp_path) is True and rq.abandon(entry_id, "", tmp_path) is False
    kept = json.loads((tmp_path / "quarantine" / f"{entry_id}.json").read_text())
    assert kept["body"]["items"][0]["content"] == ITEM["content"] and kept["abandon_reason"] == "不再需要"
    assert not list((tmp_path / "pending").glob("*.json"))


def test_cli_status_and_apply_through_main(tmp_path, capsys):
    rq.enqueue("bank-a", ITEM, "boom", root=tmp_path)
    assert rq.main(["status", "--root", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == {"pending": 1, "quarantine": 0, "done": 0}
    client = Client()
    assert rq.main(["replay", "--apply", "--root", str(tmp_path)], client_factory=lambda: client) == 0
    assert client.posts


def test_state_paths_cover_the_queue():
    spec = importlib.util.spec_from_file_location("ep7_state_paths", HERE / "ep7_state_paths.py")
    ep7 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ep7)
    assert ep7.is_backed_up("retain-failed/pending/x.json") and "retain-failed" in ep7.PROTECTED and "retain-failed" in ep7.SCAN_ROOTS
