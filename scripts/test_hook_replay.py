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


USEFUL = "- [观察/偏好参考｜claim={id}｜时间=2026-05-04]\n  - 星河学院的展厅由乙方供货，灯带型号为暖白三千开，安装高度两米六，验收日期在五月底，编号{id}"
EXTRA = "- [来源陈述｜claim={id}｜时间=2026-05-04]\n  - 你再看看吧我觉得还行{id}"


def labelled(count=40):
    return [{"prompt": f"展厅灯带怎么装{n}", "items": [
        {"id": f"d{n}{i}", "text": USEFUL.format(id=f"d{n}{i}"), "label": "D"} for i in range(2)] + [
        {"id": f"n{n}{i}", "text": EXTRA.format(id=f"n{n}{i}"), "label": "N"} for i in range(3)]} for n in range(count)]


def pair(n, extra):
    old = {f"u{n}": USEFUL.format(id=f"u{n}")}
    return row({**answer(old), "blocks": old}, {**answer(old), "blocks": {**old, **{f"x{n}{i}": EXTRA.format(id=f"x{n}{i}") for i in range(extra)}}},
               prompt=f"展厅的灯带型号{n}")


def test_clearly_more_memories_without_use_fail_and_a_few_do_not():
    worse = hr.verdict([pair(n, 2) for n in range(20)], flat(0.2), labelled())
    assert not worse["passed"] and "do not help" in worse["fails"][0] and worse["over"]["rise"] > 1
    chance = hr.verdict([pair(n, 1 if n < 5 else 0) for n in range(20)], flat(0.2), labelled())
    assert chance["passed"] and "extra memories: estimated" in hr.report(chance, 20)


def test_more_useful_memories_are_no_failure_and_a_label_beats_the_estimate():
    rows = [pair(n, 0) for n in range(20)]
    for n, r in enumerate(rows):
        r["new"]["blocks"] = {**r["old"]["blocks"], f"v{n}": USEFUL.format(id=f"v{n}")}
    assert hr.verdict(rows, flat(0.2), labelled())["passed"]
    said = [{"prompt": r["prompt"], "items": [{"id": k, "text": t, "label": "M"} for k, t in r["new"]["blocks"].items() if k[0] == "v"]} for r in rows]
    result = hr.verdict(rows, flat(0.2), labelled() + said)
    assert not result["passed"] and len(result["over"]["known_useless"]) == 20


def test_without_enough_labels_the_check_says_it_was_skipped():
    result = hr.verdict([pair(n, 3) for n in range(20)], flat(0.2), labelled(3))
    assert result["passed"] and "not checked (15 labels" in hr.report(result, 20)


def test_labels_are_merged_backed_up_and_checked(tmp_path):
    assert hr.add_labels(tmp_path, labelled(2)) == 10 and hr.add_labels(tmp_path, labelled(2)) == 0
    assert hr.add_labels(tmp_path, [{"prompt": "展厅灯带怎么装0", "items": [{"id": "z", "text": "t", "label": "E"}]}]) == 1
    rows = hr.read_lines(tmp_path / hr.LABELS)
    assert [len(r["items"]) for r in rows] == [6, 5] and (tmp_path / hr.LABELS).with_suffix(".jsonl.bak").is_file()
    assert (tmp_path / hr.LABELS).stat().st_mode & 0o077 == 0
    with pytest.raises(SystemExit):
        hr.add_labels(tmp_path, [{"prompt": "q", "items": [{"id": "a", "text": "t", "label": "X"}]}])
    asked = hr.with_labelled([{"prompt": "展厅灯带怎么装0"}], rows)
    assert [q["prompt"] for q in asked] == ["展厅灯带怎么装0", "展厅灯带怎么装1"]


def test_whole_blocks_are_read_from_an_injection():
    text = ("<evolving_profile_memory_packet p=\"x\">\n说明\n- [来源陈述｜claim=a:1｜时间=2026-05-04]\n  - 第一条\n    当时的答复（AI 自述，未核实）：好了\n"
            "\n- [观察｜claim=b｜时间=2026-05-04]\n  - 第二条\n</evolving_profile_memory_packet>\n- [x｜claim=c]\n  - 不算")
    found = hr.blocks(text)
    assert list(found) == ["a:1", "b"] and "当时的答复" in found["a:1"] and found["b"].endswith("第二条")


def test_losing_a_memory_labelled_useless_is_no_loss():
    rows = [row(answer("abz"), answer("z"))] * 2
    said = [{"prompt": "q", "items": [{"id": k, "text": "t", "label": "N"} for k in "ab"]}]
    assert not hr.verdict(rows, flat(0.9))["passed"] and hr.verdict(rows, flat(0.9), said)["passed"]


def test_a_comparison_without_scores_is_not_a_pass():
    collapse = [row(answer("ab"), answer("", text="other blocks"), prompt=f"q{i}") for i in range(34)]
    result = hr.verdict(collapse, lambda p, t: None)
    assert not result["passed"] and any("not valid" in f for f in result["fails"]) and any("less than half" in f for f in result["fails"])
    one = [row(answer("a"), answer("a"), prompt=f"q{i}") for i in range(20)] + [row(answer("a"), answer("b"), prompt="z")]
    assert hr.verdict(one, lambda p, t: None)["passed"]  # a single miss is only a note


def test_delivering_half_as_much_is_a_failure_even_when_all_of_it_scores_low():
    rows = [row(answer("abcz"), answer("z"), prompt=f"q{i}") for i in range(10)]
    assert any("less than half" in f for f in hr.verdict(rows, flat(0.1))["fails"])
