import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent / "hook-replay.py"
spec = importlib.util.spec_from_file_location("hook_replay", SCRIPT)
hr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hr)


def answer(memories=(), text=None, crash="", seconds=2.0):
    memories = {m: f"memory {m}" for m in memories}
    return {"text": " ".join(memories.values()) if text is None else text, "memories": memories, "crash": crash, "seconds": seconds}


def row(old, new, expect=(), prompt="q"):
    return {"prompt": prompt, "expect": list(expect), "old": old, "new": new}


def flat(value):
    return lambda prompt, texts: [value] * len(texts)


def test_the_same_answers_pass():
    result = hr.verdict([row(answer("ab"), answer("ab"))] * 5, flat(1.0))
    assert result["passed"] and result["delivered"] == [10, 10]


@pytest.mark.parametrize("rows, says", [
    ([row(answer("a"), answer("", crash="Unexpected error in recall"))], "crash"),
    ([row(answer("a"), answer("", text=""))], "empty answer"),
    ([row(answer("ab"), answer("b"), expect=["memory a"])], "not delivered"),
    ([row(answer("a"), answer("", text="other blocks"))], "lost every memory"),
    ([row(answer("abz"), answer("z"))] * 2, "4 clearly related memories lost, 0 gained"),
    ([row(answer("a"), answer("a", seconds=9.0))], "slower"),
    ([row(answer(text="x"), answer(text="x"))], "no memory at all"),
])
def test_what_fails(rows, says):
    result = hr.verdict(rows, flat(0.9))
    assert not result["passed"] and any(says in fail for fail in result["fails"])


def test_swapping_unrelated_memories_or_a_few_related_ones_is_not_a_failure():
    assert hr.verdict([row(answer("abcdefz"), answer("z"))], flat(0.2))["passed"]
    assert hr.verdict([row(answer("abz"), answer("cdz"))] * 9, flat(0.9))["passed"]


def test_a_text_the_old_code_did_not_deliver_either_is_only_noted():
    result = hr.verdict([row(answer("a"), answer("a"), expect=["never there"])], flat(0.9))
    assert result["passed"] and "never there" in result["notes"][0]


def test_unscored_differences_are_noted():
    assert "not scored" in hr.verdict([row(answer("a"), answer("b"))], lambda p, t: None)["notes"][0]


def test_only_code_that_reaches_a_prompt_counts():
    assert hr.relevant(["host-adapter/lib/relevance.py", "config/recall-policy.json"]) != []
    assert hr.relevant(["host-adapter/test_x.py", "events/tests/test_y.py", "docs/a.md", "console/a.ts", "api/x.py"]) == []


def test_questions_are_added_once_and_private(tmp_path):
    assert hr.add_questions(tmp_path, [{"prompt": "a"}, {"prompt": "b", "expect": ["c"]}]) == 2
    assert hr.add_questions(tmp_path, [{"prompt": "a"}]) == 0
    assert [q["prompt"] for q in hr.read_questions(tmp_path)] == ["a", "b"]
    assert (tmp_path / hr.QUESTIONS).stat().st_mode & 0o077 == 0


def test_a_side_changes_its_own_copy_and_never_the_installation(tmp_path):
    root = tmp_path / "root"
    for name in ("host-adapter", "controller", "guidance", "api"):
        (root / "runtime" / name).mkdir(parents=True)
        (root / "runtime" / name / "a.py").write_text("old")
    for name in ("audit", "control-plane", "state", "knowledge-plane"):
        (root / name).mkdir()
        (root / name / "f").write_text("live")
    (root / "codex.json").write_text(json.dumps({"url": "http://127.0.0.1:12079/v1"}))
    change = [{"path": "host-adapter/a.py", "live": root / "runtime/host-adapter/a.py", "content": b"new"}]
    side = hr.Side("new", root, tmp_path / "home", change)
    assert (side.state / "runtime/host-adapter/a.py").read_text() == "new"
    assert not (side.state / "audit/f").exists() and (side.state / "knowledge-plane").is_symlink()
    (side.state / "control-plane/f").write_text("written by recall")
    assert f":{side.port}/v1" in (side.state / "codex.json").read_text()
    assert (root / "runtime/host-adapter/a.py").read_text() == "old" and (root / "control-plane/f").read_text() == "live"
    assert side.env["HOME"] == str(tmp_path / "home")


def test_a_memory_is_lost_only_when_two_answers_agree():
    old, new = hr.settle(answer("abc"), answer("a"), answer("ab"), answer("ad"))
    assert set(old["memories"]) == {"a", "b"} and set(new["memories"]) == {"a", "d"}
    assert hr.settle(answer("a"), answer("", crash="x"), answer("a"), answer("a"))[1]["crash"] == ""
    assert hr.settle(answer("a"), answer("", crash="x"), answer("a"), answer("", crash="x"))[1]["crash"] == "x"
    assert "memory b" in hr.settle(answer("b"), answer("a"), answer("b"), answer("b"))[1]["text"]
