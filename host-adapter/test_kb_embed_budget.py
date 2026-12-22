"""检索前补向量有时限：到点先返回，剩下的下次接着补。"""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import knowledge_plane as KP  # noqa: E402


def test_embedding_stops_at_the_budget_and_resumes(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE docs(id INTEGER PRIMARY KEY, title, aliases)")
    conn.execute("CREATE TABLE chunks(id INTEGER PRIMARY KEY, doc_id, heading, text, vec)")
    conn.execute("INSERT INTO docs VALUES(1,'t','')")
    conn.executemany("INSERT INTO chunks(doc_id,heading,text) VALUES(1,?,?)", [("h", str(i)) for i in range(50)])
    monkeypatch.setattr(KP, "_encode", lambda batch, cfg, kind: [[0.0, 1.0]] * len(batch))
    assert KP._embed_pending(conn, {}, 0.0) == {"embedded": 16, "status": "partial", "pending": 34}
    assert KP._embed_pending(conn, {}) == {"embedded": 34, "status": "ok"}
    assert KP._embed_pending(conn, {}, 1.0)["status"] == "up_to_date"
