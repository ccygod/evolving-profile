"""The console's knowledge graph and browse "new" flags come from the docs index and Git, never from file mtimes."""
import json
from pathlib import Path

from lib import knowledge_plane as kp


class FakeConn:
    def __init__(self, rows): self.rows = rows
    def execute(self, sql, *args): return list(self.rows)


def test_graph_resolves_wikilinks_and_kb_ids_and_counts_broken_links(monkeypatch):
    rows = [("lib", "a.md", "kb-1", "A", "rule", "active", 1.0, json.dumps(["b", "missing"]), json.dumps(["kb-3"])),
            ("lib", "dir/b.md", "kb-2", "B", "", "", 2.0, json.dumps(["a#part"]), "[]"),
            ("lib", "c.md", "kb-3", "C", "", "", 3.0, "[]", "[]")]
    monkeypatch.setattr(kp, "load_config", lambda: {"mounts": [{"id": "lib", "name": "Lib"}]})
    monkeypatch.setattr(kp, "_db", lambda: FakeConn(rows))
    g = kp.graph()
    edges = {(e["source"], e["target"], e["kind"]) for e in g["edges"]}
    assert edges == {("lib:a.md", "lib:dir/b.md", "link"), ("lib:dir/b.md", "lib:a.md", "link"), ("lib:a.md", "lib:c.md", "kbref")}
    assert g["unresolved_links"] == 1
    assert {n["folder"] for n in g["nodes"]} == {"(根目录)", "dir"}


def test_graph_lists_each_broken_link_with_its_source(monkeypatch):
    rows = [("lib", "a.md", "", "A", "", "", 1.0, json.dumps(["gone", "b"]), "[]"),
            ("lib", "b.md", "", "B", "", "", 1.0, "[]", "[]")]
    monkeypatch.setattr(kp, "load_config", lambda: {"mounts": [{"id": "lib", "name": "Lib", "role": "primary"}]})
    monkeypatch.setattr(kp, "_db", lambda: FakeConn(rows))
    g = kp.graph()
    assert g["broken_links"] == [{"source": "lib:a.md", "link": "gone"}]
    assert g["mounts"][0]["role"] == "primary"


def test_commit_detail_lists_files_and_rejects_bad_ids(tmp_path, monkeypatch):
    import subprocess
    import pytest
    repo = tmp_path / "lib"
    repo.mkdir()
    run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    run("init", "-q"); run("config", "user.email", "t@t"); run("config", "user.name", "T")
    (repo / "x.md").write_text("one\n", encoding="utf-8")
    run("add", "."); run("commit", "-qm", "add x")
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    monkeypatch.setattr(kp, "load_config", lambda: {"mounts": [{"id": "lib", "name": "Lib", "path": str(repo)}]})
    monkeypatch.setattr(kp, "_mount", lambda cfg, mid=None: cfg["mounts"][0])
    c = kp.commit_detail(head)
    assert c["message"] == "add x" and c["files"] == [{"path": "x.md", "added": 1, "deleted": 0, "change": "A"}]
    with pytest.raises(ValueError):
        kp.commit_detail("HEAD; rm -rf /")
