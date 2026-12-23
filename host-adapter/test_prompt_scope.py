from lib import prompt_scope as ps

REPORT = "\n".join([
    "Ran list project files", "Analyzed notes.md", "# 云栖图书馆改造方案", "", "**预算说明**：一共三部分。",
    "| 项目 | 金额 |", "| --- | --- |", "| 书架 | 12 万 |", "| 灯光 | 8 万 |",
    "## 施工顺序", "先拆旧书架，再布线。详见 [清单](file:///data/云栖图书馆/书架采购清单.xlsx)。",
    "正文说明" * 260,
])
SPEECH = "我想说一下这个图书馆的事，书架要换，灯光也要换，你先帮我想想顺序，再看看以前是怎么做的。" * 30


def plan_of(prompt, **context):
    seen = {}

    def build(text, ctx):
        seen.update(ctx, text=text)
        return {"queries": [text, text + "\n记忆检索维度：反例"], "query_metrics": [{}, {}]}

    plan = ps.plan_scoped(build, prompt, {"full_prompt": prompt, "raw_user_prompt": prompt, **context}, lambda t: (t, {"n": len(t)}))
    return plan, seen


def test_paste_is_reduced_to_points_and_own_words_stay():
    got = ps.scope(f'<pasted_content id="1">\n{REPORT}\n</pasted_content id="1">\n你看看这个方案行不行')
    assert got.own == "你看看这个方案行不行"
    assert "云栖图书馆改造方案" in got.points and "书架采购清单" in got.points
    assert "Ran" not in got.points and len(got.points) <= ps.POINTS_CHARS + 40


def test_untagged_paste_keeps_first_and_last_line():
    got = ps.scope(f"这是另一个助手写的\n{REPORT}\n有没有要改的地方")
    assert got.own == "这是另一个助手写的\n有没有要改的地方" and "预算说明" in got.points


def test_speech_and_short_prompts_stay_whole():
    for prompt in (SPEECH, f'<pasted_content id="1">\n{SPEECH}\n</pasted_content id="1">', "继续", "# 标题\n| a | b |"):
        got = ps.scope(prompt)
        assert not got.narrowed and got.text == prompt.strip()


def test_material_only_is_searched_by_its_points():
    prompt = f'<pasted_content id="1">\n{REPORT}\n</pasted_content id="1">'
    got = ps.scope(prompt)
    assert got.own == "" and "云栖图书馆改造方案" in got.text
    _, seen = plan_of(prompt)
    assert seen["material_only"] is True


def test_scoping_twice_changes_nothing():
    text = ps.scope(f"看看这个\n{REPORT}\n行不行").text
    assert ps.scope(text).text == text


def test_plan_routes_by_own_words_and_every_search_carries_the_points():
    prompt = f"看看这个\n{REPORT}\n行不行"
    plan, seen = plan_of(prompt, contextual_intent={"used_context": True, "routing_hints": {"force_shapes": ["audit"]}})
    assert seen["text"] == "看看这个\n行不行" and seen["contextual_intent"]["routing_hints"] == {}
    assert all("云栖图书馆改造方案" in query for query in plan["queries"])
    assert plan["queries"][1].endswith("记忆检索维度：反例")
    assert plan["raw_user_prompt"] == prompt and plan["prompt_scope"]["narrowed"]
    assert ps.whole_prompt(plan, "x") == prompt  # standing rules still see the paste


def test_same_question_about_another_paste_is_another_request():
    a, _ = plan_of(f"看看这个\n{REPORT}\n行不行")
    b, _ = plan_of(f"看看这个\n{REPORT}补充一句\n行不行")
    assert a["query_fingerprint"] != b["query_fingerprint"]


def test_switch(monkeypatch):
    monkeypatch.setenv("EP_PROMPT_SCOPE", "0")
    prompt = f"看看这个\n{REPORT}\n行不行"
    plan, seen = plan_of(prompt)
    assert seen["text"] == prompt and "prompt_scope" not in plan and ps.whole_prompt(plan, "x") == "x"


def test_a_log_without_a_subject_is_left_out_when_the_user_asked_something():
    log = "\n".join(f"Ran list workspace files\n12:0{i % 10}:11 project read list" for i in range(40))
    asked = ps.scope(f"看看它检索的方式有没有问题\n<pasted_content id=\"a\">\n{log}\n</pasted_content>")
    assert asked.narrowed and asked.text == "看看它检索的方式有没有问题"
    alone = ps.scope(f"<pasted_content id=\"a\">\n{log}\n</pasted_content>")
    assert not alone.narrowed and "Ran list" in alone.text
