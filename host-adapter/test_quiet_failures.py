import json

from lib import quiet_failures as qf


def _fail(message="boom"):
    try:
        raise RuntimeError(message)
    except RuntimeError as exc:
        return exc


def _rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def _use(monkeypatch, path):
    monkeypatch.setattr(qf, "log_path", lambda: str(path))
    qf._SEEN.clear()


def test_a_survived_failure_leaves_place_type_and_line(monkeypatch, tmp_path):
    path = tmp_path / "audit" / "q.jsonl"
    _use(monkeypatch, path)
    qf.note("recall.main", _fail("x" * 500))
    row, = _rows(path)
    assert (row["where"], row["error"]) == ("recall.main", "RuntimeError")
    assert row["raised_at"].startswith("test_quiet_failures.py:") and len(row["message"]) == 160
    assert path.stat().st_mode & 0o077 == 0


def test_expected_types_are_not_recorded_and_repeats_are_capped(monkeypatch, tmp_path):
    path = tmp_path / "q.jsonl"
    _use(monkeypatch, path)
    qf.note("a", _fail(), expected=(RuntimeError,))
    assert not path.exists()
    for _ in range(qf.MAX_PER_PROCESS + 5):
        qf.note("a", _fail())
    assert len(_rows(path)) == qf.MAX_PER_PROCESS


def test_it_never_raises_and_rolls_over(monkeypatch, tmp_path):
    blocked = tmp_path / "file"
    blocked.write_text("")
    _use(monkeypatch, blocked / "q.jsonl")
    qf.note("a", _fail())
    path = tmp_path / "q.jsonl"
    _use(monkeypatch, path)
    path.write_text("x" * (qf.MAX_BYTES + 1))
    qf.note("a", _fail())
    assert len(_rows(path)) == 1 and (tmp_path / "q.jsonl.1").exists()


def test_tests_do_not_write_to_the_real_record():
    assert qf.log_path() is None


def test_the_counter_module_finds_its_neighbours_when_loaded_by_path():
    # guidance/ and events/ load it this way; the model tier used to be lost there without a trace.
    import importlib.util
    from pathlib import Path

    from lib import mechanism_fires as packaged

    path = Path(__file__).parent / "lib" / "mechanism_fires.py"
    spec = importlib.util.spec_from_file_location("mechanism_fires_by_path", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    context = {"model": "claude-opus-5-6"}
    assert module._tier_of(context) and module._tier_of(context) == packaged._tier_of(context)


def test_a_failing_git_read_is_not_taken_for_an_empty_history(monkeypatch, tmp_path):
    import subprocess

    from lib import knowledge_plane as kp

    seen = []
    monkeypatch.setattr(kp, "_note_quiet", lambda where, exc, **_: seen.append((where, str(exc))))
    kp._git(str(tmp_path), "log", "-1")  # not a repository: a normal answer for a plain folder
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    kp._git(str(tmp_path), "log", "-1")  # no commit yet
    kp._git(str(tmp_path), "show", "HEAD:missing.md")
    kp._git(str(tmp_path), "cat-file", "-e", "HEAD:missing.md")
    assert seen == []
    kp._git(str(tmp_path), "log", "nosuchref")
    assert [w for w, _ in seen] == ["knowledge_plane.git_log"] and "exit 128" in seen[0][1]
