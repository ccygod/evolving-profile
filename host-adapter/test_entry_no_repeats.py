import guidance_entry as g


def _row(**kw):
    return {"id": "p1", "text": "虚构：回复先给结论", "applies_when": "写汇报", **kw}


def test_uninformative_fields_are_not_written_but_real_ones_are():
    empty = {"user_id": "u", "project_ids": [], "subject": None}
    text, _ = g.render_entry({"included": [_row(scope=empty, effect_on_action=g.DEFAULT_EFFECT)]}, "写汇报", include_instruction=False)
    assert "虚构：回复先给结论" in text and "写汇报" in text
    assert "作用范围" not in text and "行动影响" not in text
    text, _ = g.render_entry({"included": [_row(scope={"project_ids": ["甲"]}, effect_on_action="改为表格")]}, "写汇报", include_instruction=False)
    assert "甲" in text and "改为表格" in text


def test_hard_constraint_is_not_repeated_as_candidate():
    gov = {"kind": "hard", "action": "虚构：先给结论"}
    result = {"hard_predicates": [{"id": "p1", "governance": gov, "text": "虚构：先给结论"}],
              "included": [_row(), _row(id="p2", text="虚构：另一条")]}
    text, _ = g.render_entry(result, "写汇报", include_instruction=False)
    assert text.count("p1") == 1 and "硬约束 p1" in text and "p2" in text
