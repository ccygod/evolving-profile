"""What the hooks keep of a long transcript must give exactly what a full parse gives. All text is invented."""
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import desktop_rollout as dr
import transcript_cache as tc


def line(n, text=None):
    return json.dumps({"type": "user" if n % 2 else "assistant", "uuid": f"u{n}", "timestamp": f"2030-01-01T00:{n:02d}:00Z",
                       "message": {"role": "user" if n % 2 else "assistant", "content": text or f"第 {n} 句 🙂"}}, ensure_ascii=False) + "\n"


@pytest.fixture
def talk(tmp_path, monkeypatch):
    monkeypatch.setattr(tc, "MIN_BYTES", 0)
    monkeypatch.setattr(dr, "CACHE", tmp_path / "cache")
    path = tmp_path / "t.jsonl"
    path.write_text("".join(line(n) for n in range(1, 9)), encoding="utf-8")
    parsed = []
    reduce = dr._slim
    monkeypatch.setattr(tc, "_parse", lambda h, r, real=tc._parse: real(h, lambda e: parsed.append(1) or reduce(e)))

    def read():
        parsed.clear()
        got = dr.read_records(path)
        count = len(parsed)
        with monkeypatch.context() as m:
            m.setattr(tc, "MIN_BYTES", float("inf"))
            assert got == dr.read_records(path)      # the same as a full parse, always
        return count, got

    return path, read


def test_only_what_was_added_is_parsed(talk):
    path, read = talk
    assert read()[0] == 8 and read()[0] == 0
    with path.open("a", encoding="utf-8") as out:
        out.write(line(9) + line(10))
    count, got = read()
    assert count == 2 and len(got) == 10 and read()[0] == 0


def test_a_line_still_being_written_is_not_kept(talk):
    path, read = talk
    read()
    whole = line(9)
    with path.open("a", encoding="utf-8") as out:
        out.write(whole[:20])
    assert len(read()[1]) == 8
    with path.open("a", encoding="utf-8") as out:
        out.write(whole[20:-1])                      # complete, but without its line end
    assert len(read()[1]) == 9
    with path.open("a", encoding="utf-8") as out:
        out.write("\n" + line(10))
    assert len(read()[1]) == 10


@pytest.mark.parametrize("change", ["shorter", "rewritten", "replaced", "other code", "damaged", "cut off", "no meta"])
def test_anything_doubtful_is_parsed_in_full(talk, monkeypatch, change):
    path, read = talk
    read()
    data = next((path.parent / "cache").glob("*.jsonl"))
    if change == "shorter":
        path.write_text(line(1) + line(2), encoding="utf-8")
    elif change == "rewritten":
        path.write_text("".join(line(n, "改过的话") for n in range(1, 12)), encoding="utf-8")
    elif change == "replaced":
        other = path.with_suffix(".new")
        other.write_bytes(path.read_bytes())
        os.replace(other, path)
    elif change == "other code":
        monkeypatch.setattr(dr, "_slim_version", lambda: "next")
    elif change == "damaged":
        data.write_bytes(data.read_bytes().replace("第 3 句".encode(), "第 4 句".encode()))
    elif change == "cut off":
        data.write_bytes(data.read_bytes()[:-10])
    else:
        data.with_suffix(".json").unlink()
    assert read()[0] > 0 and read()[0] == 0


def test_a_folder_that_cannot_be_written_only_costs_time(talk, monkeypatch):
    path, read = talk
    blocked = path.parent / "file"
    blocked.write_text("")
    monkeypatch.setattr(dr, "CACHE", blocked)
    assert read()[0] == 8 and read()[0] == 8
