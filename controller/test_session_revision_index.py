import hashlib, json, os, sqlite3, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host-adapter"))
from lib.session_context_index import index_transcript, retrieve_context_bundle


def line(role, text):
    payload = {"type": "message", "role": role, "phase": "final_answer", "content": [{"type": "text", "text": text}]}
    return json.dumps({"type": "response_item", "payload": payload, "timestamp": "2026-12-22T00:00:00Z"}, ensure_ascii=False) + "\n"


def revision(root, body, name="s1.jsonl"):
    path = root / "transcripts/revisions" / hashlib.sha256(body.encode()).hexdigest() / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return str(path)


def rows(db):
    with sqlite3.connect(db) as c:
        return [r[0] for r in c.execute("SELECT content FROM session_turn ORDER BY id")]


def test_next_revision_only_indexes_appended_turns(tmp_path):
    db = str(tmp_path / "i.sqlite")
    body = line("user", "第一句话") + line("assistant", "第一句回答")
    assert index_transcript(revision(tmp_path, body), db)["indexed_messages"] == 2
    second = revision(tmp_path, body + line("user", "第二句话"))
    result = index_transcript(second, db)
    assert result["indexed_messages"] == 1 and result["indexed_total"] == 3 and result["source_path"] == second
    bundle = retrieve_context_bundle("第一句话", db, source_path=second)
    assert "第一句话" in json.dumps(bundle, ensure_ascii=False)
    assert len(rows(db)) == 3


def test_rewritten_revision_replaces_rows_and_sessions_stay_apart(tmp_path):
    db = str(tmp_path / "i.sqlite")
    index_transcript(revision(tmp_path, line("user", "旧开头内容") + line("user", "旧第二句")), db)
    index_transcript(revision(tmp_path, line("user", "别的会话"), "s2.jsonl"), db)
    index_transcript(revision(tmp_path, line("user", "新开头内容") + line("user", "新第二句") + line("user", "新第三句")), db)
    assert sorted(rows(db)) == sorted(["别的会话", "新开头内容", "新第二句", "新第三句"])
    index_transcript(revision(tmp_path, line("user", "新开头内容")), db)
    assert sorted(rows(db)) == sorted(["别的会话", "新开头内容"])
