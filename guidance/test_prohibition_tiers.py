"""禁令分档（WP-803）：判档、本轮动作识别、红线上限、开关关时读取结果不变。全部虚构偏好，不联网不调模型。"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import preference_governance as g  # noqa: E402
import prohibition_tiers as pt  # noqa: E402
import recall_first  # noqa: E402
from selector import get_task_guidance  # noqa: E402

SWITCHES = ("PROHIBITION_TIERS", "HARD_PREDICATES_ALWAYS", "GOVERNANCE_VIEW_FIELDS", "ASSISTANT_COMPENSATION_FILTER")


def ban(uid, text, cond="", day="2026-01-02", **extra):
    return {"id": uid, "revision": "v1", "text": text, "applies_when": [cond] if cond else [], "exceptions": ["当前要求优先"],
            "scope": {}, "primary_category": extra.pop("category", "delivery"), "nature": "explicit_requirement",
            "enforcement": "hard_guardrail", "scope_level": extra.pop("scope_level", "global"),
            "preference_audit": {"state": "approved"},
            "evidence_refs": [{"memory_id": "m-" + uid, "stored_role": "user", "event_at": f"{day}T00:00:00Z"}], **extra}


RED_LINES = [
    ban("red-verify", "没验证不许说完成，汇报要如实"),
    ban("red-bypass", "严禁绕过安全限制或权限检查"),
]
LAYOUT = [
    ban("lay-1", "禁止在交付文档里把表格标题加粗", "排版交付文档"),
    ban("lay-2", "不得把正文字号调小到小四以下", "排版交付文档"),
    ban("lay-3", "严禁正文行距小于1.5倍", "调整文档段落格式"),
    ban("lay-4", "不许在页眉里放公司全称", "文档页眉页脚设置"),
    ban("lay-5", "禁止正文用斜体强调", "文档排版"),
    ban("lay-6", "不得在一级标题后直接接表格", "文档标题层级与表格"),
    ban("lay-7", "严禁目录手打，必须用自动目录", "生成 Word 文档目录"),
    ban("lay-8", "禁止段落首行不缩进", "公文段落格式"),
    ban("lay-9", "不许混用中英文字体", "文档字体设置"),
]


class Repo:
    def __init__(self, units): self.units = units
    def active_units(self): return self.units
    def active_models(self): return []
    def active_revision(self): return "r1"


def _request(text):
    task = {"objective": text, "current_user_message": text, "context_summary": "", "phase": "execute",
            "current_constraints": [], "domains": [], "media": [], "resolved_entities": [], "unresolved_references": []}
    return {"task": task, "loaded": [], "memory_policy": "allowed"}


@pytest.fixture
def switches(monkeypatch):
    def set_(**values):
        for name in SWITCHES:
            monkeypatch.setenv("EP_PREF_" + name, "on" if values.get(name.lower()) else "off")
    return set_


def _carried(result):
    return [row["id"] for row in result.get("hard_predicates") or []]


# ---------------------------------------------------------------- 开关
def test_switch_defaults_off_and_is_registered(monkeypatch):
    monkeypatch.delenv("EP_PREF_PROHIBITION_TIERS", raising=False)
    monkeypatch.delenv("EP_PREF_HARD_PREDICATES_ALWAYS", raising=False)
    assert g.switch("prohibition_tiers") is False and g.switch("hard_predicates_always") is False
    registry = json.loads((Path(__file__).parents[1] / "config/mechanism-registry.json").read_text(encoding="utf-8"))
    rows = [row for row in registry["mechanisms"] if row["id"] == "pref_prohibition_tiers"]
    assert rows and rows[0]["switch"]["key"] == "switches.prohibition_tiers" and rows[0]["default_on_tiers"] == []
    assert pt.load_config()["global_cap"] == 8


# ---------------------------------------------------------------- 验收四条
def test_unrelated_question_carries_only_the_two_red_lines(switches):
    switches(prohibition_tiers=True)
    out = get_task_guidance(Repo(RED_LINES + LAYOUT), _request("帮我想想下周和合作方开会要准备哪些议题"))
    assert sorted(_carried(out)) == ["red-bypass", "red-verify"]
    meta = out["prohibition_tiers"]
    assert meta["turn_actions"] == [] and sorted(meta["action_bound_withheld"]) == sorted(u["id"] for u in LAYOUT)
    assert all(row["prohibition_tier"]["tier"] == "global" for row in out["hard_predicates"])


def test_layout_request_carries_every_layout_ban_plus_red_lines(switches):
    switches(prohibition_tiers=True)
    out = get_task_guidance(Repo(RED_LINES + LAYOUT), _request("帮我把这份报告排版一下"))
    assert sorted(_carried(out)) == sorted(u["id"] for u in RED_LINES + LAYOUT)
    assert out["prohibition_tiers"]["turn_actions"] == ["document_layout"]
    layout_rows = [row for row in out["hard_predicates"] if row["id"].startswith("lay-")]
    assert all(row["prohibition_tier"]["matched_actions"] == ["document_layout"] for row in layout_rows)
    assert _carried(out)[:2] == ["red-verify", "red-bypass"] or set(_carried(out)[:2]) == {"red-verify", "red-bypass"}


def test_red_lines_over_cap_keep_the_most_recently_confirmed(switches):
    switches(prohibition_tiers=True)
    reds = [ban(f"red-{i:02d}", f"绝不编造结论或出处（第{i}条）", day=f"2026-03-{i + 1:02d}") for i in range(10)]
    forget = ban("forget-1", "忘掉我之前提过的那个旧地址")
    out = get_task_guidance(Repo(reds + [forget] + LAYOUT), _request("帮我想想下周和合作方开会要准备哪些议题"))
    meta = out["prohibition_tiers"]
    assert meta["global_cap"] == 8
    assert meta["global"][0] == "forget-1"                                    # “忘掉”类不占名额
    assert meta["global"][1:] == [f"red-{i:02d}" for i in range(9, 1, -1)]   # 新到旧取 8 条
    assert meta["global_truncated"] == ["red-01", "red-00"]
    assert len(_carried(out)) == 9


def test_switch_off_leaves_reads_byte_identical(switches, monkeypatch):
    units = RED_LINES + LAYOUT + [ban("forget-1", "忘掉我之前提过的那个旧地址")]
    for old in (False, True):
        switches(prohibition_tiers=False, hard_predicates_always=old, governance_view_fields=True)
        before = json.dumps(get_task_guidance(Repo(units), _request("帮我把这份报告排版一下")), ensure_ascii=False, sort_keys=True)

        def boom(*_a, **_k):
            raise AssertionError("prohibition_tiers must not run while its switch is off")
        monkeypatch.setattr(pt, "select_prohibitions", boom)
        again = json.dumps(get_task_guidance(Repo(units), _request("帮我把这份报告排版一下")), ensure_ascii=False, sort_keys=True)
        monkeypatch.undo()
        switches(prohibition_tiers=False, hard_predicates_always=old, governance_view_fields=True)
        assert before == again
        out = json.loads(before)
        assert "prohibition_tiers" not in out
        if old:   # 旧开关语义不变：全部禁令都给，行字段与之前完全一样
            assert sorted(_carried(out)) == sorted(u["id"] for u in units)
            assert all(set(row) == {"id", "revision", "governance", "guidance_role", "may_override_current_prompt"}
                       for row in out["hard_predicates"])
        else:
            assert "hard_predicates" not in out


def test_new_switch_supersedes_old_when_both_on(switches):
    switches(prohibition_tiers=True, hard_predicates_always=True)
    out = get_task_guidance(Repo(RED_LINES + LAYOUT), _request("帮我想想下周和合作方开会要准备哪些议题"))
    assert sorted(_carried(out)) == ["red-bypass", "red-verify"]


# ---------------------------------------------------------------- 判档细则
def _cls(unit):
    return pt.classify(unit, g.governance_view(unit))


def test_structured_scope_wins_and_keyword_fallback_is_flagged():
    stored = ban("s", "不许用这种写法", governance={"kind": "hard_predicate", "scope": {"domains": ["presentations"], "media": []},
                                                  "dimension": "delivery"})
    c = _cls(stored)
    assert c["tier"] == "action_bound" and c["action_tags"] == ["presentation"] and not c["keyword_fallback"]
    assert c["basis"] == ["structured:presentation:domain=presentations"]
    kw = _cls(ban("k", "禁止出图时加水印", "用 ComfyUI 出图"))
    assert "image_generation" in kw["action_tags"] and kw["keyword_fallback"] is True
    assert _cls(ban("r", "没验证不许说完成"))["keyword_fallback"] is True


def test_uncertain_goes_to_action_bound_never_resident():
    vague = _cls(ban("v", "禁止仅抛出问题不给建议"))
    assert vague["tier"] == "action_bound" and vague["uncertain"] and vague["action_tags"] == []
    project = _cls(ban("p", "没验证不许说完成", scope_level="project_scoped"))
    assert project["tier"] == "action_bound" and project["uncertain"]
    by_dimension = _cls(ban("d", "不许迎合我", governance={"kind": "hard_predicate", "scope": {"domains": [], "media": []},
                                                     "dimension": "epistemics"}))
    assert by_dimension["tier"] == "global" and by_dimension["basis"] == ["structured:dimension=epistemics"]


def test_action_words_override_red_line_markers():
    c = _cls(ban("c", "提交代码前没验证不许说完成"))
    assert c["tier"] == "action_bound" and {"commit_release", "code_change"} <= set(c["action_tags"])


def test_english_keywords_match_whole_words_only():
    assert pt.match_terms("ask codex to review", ["code"]) == []
    assert pt.match_terms("please review this code", ["code"]) == ["code"]
    assert pt.match_terms("two commits ahead", ["commit*"]) == ["commit*"]
    assert pt.match_terms("帮我写个脚本", ["脚本"]) == ["脚本"]


def test_turn_actions_from_message_task_state_and_structured_fields():
    assert pt.detect_turn_actions({"current_user_message": "这周的发票帮我整理成报销单"})["tags"] == ["expense_claim"]
    assert pt.detect_turn_actions({"current_user_message": "继续",
                                   "task_state": {"current_objective": "给汇报 PPT 统一字体"}})["tags"] == ["document_layout", "presentation"]
    assert pt.detect_turn_actions({"current_user_message": "看下这个", "domains": ["presentations"]})["tags"] == ["presentation"]
    assert pt.detect_turn_actions({"objective": "本轮用户消息入口检查", "current_user_message": ""})["tags"] == []


def test_every_action_tag_is_well_formed():
    config = pt.load_config()
    governance = g.load_config()
    for tag, spec in config["action_tags"].items():
        assert spec.get("label") and spec.get("keywords"), tag
        assert set(spec.get("domains") or []) <= set(governance["domains"]["order"]), tag
        assert set(spec.get("media") or []) <= set(governance["media"]["order"]), tag
    assert set(config["global_dimensions"]) <= set(governance["dimensions"]["order"])


# ---------------------------------------------------------------- 只读预演脚本
def test_preview_lists_tier_and_basis_for_every_ban():
    import prohibition_tiers_preview as pv
    plain = dict(ban("pref", "回答先给结论", "日常回答"), nature="inferred_pattern", enforcement="soft_style")
    out = pv.preview(RED_LINES + LAYOUT + [plain], ["帮我把这份报告排版一下", "帮我想想下周和合作方开会要准备哪些议题"])
    s = out["summary"]
    assert s["prohibitions"] == 11 and s["global"] == 2 and s["action_bound"] == 9 and s["uncertain_not_resident"] == 0
    assert s["by_action_tag"]["document_layout"] == 9
    assert all(row["basis"] for row in out["rows"]) and {row["id"] for row in out["rows"]} == {u["id"] for u in RED_LINES + LAYOUT}
    assert len(out["simulations"][0]["carried"]) == 11 and len(out["simulations"][1]["carried"]) == 2
    assert len(pv.preview(RED_LINES + [plain], [], include_all=True)["rows"]) == 3


def test_ambiguous_layout_words_do_not_fire_next_to_another_action():
    def detect(text):
        return pt.detect_turn_actions({"current_user_message": text})["tags"]
    assert detect("这个脚本报错，把目录结构和返回格式改一下") == ["code_change"]
    assert "document_layout" in detect("把表格对齐一下")  # 没有别的动作：照旧带出
    assert "document_layout" in detect("写个脚本调整 Word 的字体")  # 有明确排版词：照旧带出
