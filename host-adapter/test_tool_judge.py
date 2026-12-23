"""Memory tools: order and labels come from the model that read both texts. All fixtures are invented."""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import evidence_workspace as ew  # noqa: E402
from lib import tool_judge as tj  # noqa: E402

IDS = [f"00000000-0000-4000-8000-00000000000{n}" for n in range(4)]
TEXTS = ["食堂菜单每周一更新" * 20, "李老师要一部能录音的单线电话", "李老师推荐信电助电话盒", "张老师谈具身智能标准" * 20]
SCORES = {TEXTS[1]: 0.9, TEXTS[2]: 0.7}


def api(path, body=None, timeout=None):
    if body is not None:
        return {"results": [{"id": i, "text": t, "type": "world"} for i, t in zip(IDS, TEXTS)]}
    mid = path.rsplit("/", 1)[1]
    return {"id": mid, "state": "valid", "type": "world", "text": TEXTS[IDS.index(mid)]}


def search(tmp_path, monkeypatch, ask, mode="on", **kw):
    monkeypatch.setenv(tj.ENV_KEY, mode)
    monkeypatch.setattr(tj.score, "__defaults__", (ask,))
    return ew.search("b", "李老师的电话最后推荐了什么", api, root=tmp_path, delivery_mode="annotate", page_size=60, **kw)


def answer(query, texts):
    return [next((v for t, v in SCORES.items() if t.startswith(x)), 0.01) for x in texts]


def test_related_rows_lead_with_a_true_label_and_nothing_is_lost(tmp_path, monkeypatch):
    out = search(tmp_path, monkeypatch, answer)
    rows = out["memories"]
    assert [r["id"] for r in rows[:2]] == IDS[1:3] and {r["id"] for r in rows} == set(IDS)
    assert [r["confidence"] for r in rows] == ["high", "high", "low", "low"]
    assert rows[0]["text"] == TEXTS[1] and "downgrade_reason" not in rows[0]
    assert len(rows[2]["text"]) <= 122 and rows[2]["downgrade_reason"] == tj.NOTE
    assert "2 条相关" in out["confidence_summary"]["note"]


def test_every_page_keeps_the_same_order(tmp_path, monkeypatch):
    first = ew
    out = search(tmp_path, monkeypatch, answer)
    second = first.read_page("b", out["research_id"], 2, api, root=tmp_path, page_size=2)
    assert [r["id"] for r in second["memories"]] == [r["id"] for r in out["memories"][2:]]
    assert {r["confidence"] for r in second["memories"]} == {"low"}


def test_without_scores_or_switched_off_the_search_order_stays(tmp_path, monkeypatch):
    def broken(query, texts):
        raise OSError("down")
    for ask, mode in ((lambda q, t: None, "on"), (broken, "on"), (answer, "off")):
        out = search(tmp_path, monkeypatch, ask, mode)
        assert [r["id"] for r in out["memories"]] == IDS
        assert "重排模型" not in out["confidence_summary"]["note"]


def test_each_candidate_is_compared_with_the_part_that_found_it(tmp_path, monkeypatch):
    asked = []
    search(tmp_path, monkeypatch, lambda q, t: asked.append(q) or [0.5] * len(t), facets=["电话型号是哪一个，最终怎么定的", "报价是多少，有没有优惠"])
    assert asked == ["电话型号是哪一个，最终怎么定的"]


def test_unscored_rows_follow_in_search_order():
    assert tj.order(["a", "x", "b", "c", "y"], {"a": 0.1, "b": 0.2, "c": 0.9}) == ["c", "b", "a", "x", "y"]
    assert tj.order(["a", "b"], {}) == ["a", "b"]


def test_the_host_gets_unrelated_rows_as_id_date_and_a_few_words(tmp_path, monkeypatch):
    from lib.host_projection import project
    shown = project("user_recall", search(tmp_path, monkeypatch, answer))
    rows = {r["id"]: r for r in shown["memories"]}
    assert set(rows) == set(IDS) and set(rows[IDS[0]]) <= {"id", "text", "mentioned_at", "confidence"}
    assert rows[IDS[0]]["confidence"] == "low" and rows[IDS[1]]["text"] == TEXTS[1] and "delivery_judged" not in shown


def test_a_long_row_is_read_where_it_answers(tmp_path):
    seen = []
    tj.score(["a"], {"a": "无关的开头。" * 60 + "电话盒型号是信电助。"}, {"a": "电话盒是什么型号"}, lambda q, t: seen.extend(t) or [0.9])
    assert "信电助" in seen[0] and len(seen[0]) <= 165
