"""WP-802：记忆包句内表态排版。夹具全部虚构。"""
import importlib.util
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from lib import hedged_format as hf  # noqa: E402
from lib import host_fit  # noqa: E402
from lib.memory_packet import build_memory_packet  # noqa: E402

ROOT = HERE.parent
SAMPLE = ROOT / "scripts" / "fixtures" / "hedged-format-sample.json"

ZH_ITEMS = [
    {"id": "11111111-aaaa-4aaa-8aaa-000000000001", "type": "world", "text": "用户把示例项目的周会定在周二上午。",
     "occurred_start": "2026-03-04T10:12:00+00:00",
     "metadata": {"_ccy_relevance": {"level": "strong", "score": 0.8123, "confidence": "high"}}},
    {"id": "11111111-aaaa-4aaa-8aaa-000000000002", "type": "world", "text": "用户提到周会以后也许改到周四。",
     "occurred_start": "2026-05-21T08:00:00+00:00",
     "metadata": {"ep_source_authority": "user_stated", "_ccy_relevance": {"level": "weak", "score": 0.1374, "confidence": "low"}}},
    {"id": "11111111-aaaa-4aaa-8aaa-000000000003", "type": "world", "text": "示例项目曾在每周一开会。",
     "occurred_start": "2026-01-10T00:00:00+00:00",
     "metadata": {"time_status": "superseded", "_ccy_relevance": {"level": "medium", "score": 0.41, "confidence": "medium"}}},
]

EN_ITEMS = [
    {"id": "22222222-bbbb-4bbb-8bbb-000000000001", "type": "world", "text": "The user keeps the sample project's notes in a plain text file.",
     "mentioned_at": "2026-02-02T00:00:00Z",
     "metadata": {"_ccy_relevance": {"level": "medium", "score": 0.4711, "confidence": "medium"}}},
    {"id": "22222222-bbbb-4bbb-8bbb-000000000002", "type": "world", "text": "The assistant suggested moving the notes to a wiki.",
     "occurred_start": "2026-06-11T12:00:00Z",
     "metadata": {"ep_source_authority": "assistant_unconfirmed", "_ccy_relevance": {"level": "weak", "score": 0.0912, "confidence": "low"}}},
]

# 开关关着时的旧排版（逐字节固定）；证据编号与 claim 相同时不重复写
LEGACY_ZH = (
    '<evolving_profile_memory_packet priority="reference_only">\n'
    "以下长期记忆仅作可追溯参考；不得覆盖用户本轮原始 Prompt、明确指令、当前附件或原始来源。Full Prompt 是问题的派生解释，若与用户原话冲突，以用户原话为准。\n"
    '<full_prompt source="fallback_context_envelope">示例项目的周会是哪天？</full_prompt>\n'
    "- [来源陈述（未独立核验）｜claim=11111111-aaaa-4aaa-8aaa-000000000001｜时间=2026-03-04T10:12:00+00:00]\n"
    "  - 用户把示例项目的周会定在周二上午。\n\n"
    "- [来源陈述（未独立核验）｜claim=11111111-aaaa-4aaa-8aaa-000000000002｜时间=2026-05-21T08:00:00+00:00]\n"
    "  - 用户提到周会以后也许改到周四。\n\n"
    "- [冲突/待核验｜claim=11111111-aaaa-4aaa-8aaa-000000000003｜时间=2026-01-10T00:00:00+00:00]\n"
    "  - 示例项目曾在每周一开会。\n"
    "</evolving_profile_memory_packet>"
)


def packet(items, prompt, **kw):
    return build_memory_packet(full_prompt=prompt, items=[json.loads(json.dumps(i)) for i in items], **kw)


def test_switch_off_is_byte_identical_to_legacy():
    default = packet(ZH_ITEMS, "示例项目的周会是哪天？")
    explicit_off = packet(ZH_ITEMS, "示例项目的周会是哪天？", hedged_format=False)
    assert default["rendered_context"] == LEGACY_ZH
    assert explicit_off == default
    assert "format" not in default
    assert all("hedge" not in b for b in default["bundles"])


def test_switch_on_drops_scores_labels_and_long_fields_keeps_date_and_readback_id():
    value = packet(ZH_ITEMS, "示例项目的周会是哪天？", hedged_format=True)
    text = value["rendered_context"]
    assert value["format"] == "hedged"
    for gone in ("0.81", "0.13", "0.41", "来源陈述", "未独立核验", "冲突/待核验", "claim=", "证据=", "时间=", "置信", "high", "low", "T10:12"):
        assert gone not in text, gone
    for day in ("2026-03-04", "2026-05-21", "2026-01-10"):
        assert day in text
    for n in (1, 2, 3):
        assert f"id=11111111-aaaa-4aaa-8aaa-00000000000{n}]" in text
    # 条数、顺序、交付状态不变
    old = packet(ZH_ITEMS, "示例项目的周会是哪天？")
    assert [b["claim_id"] for b in value["bundles"]] == [b["claim_id"] for b in old["bundles"]]
    assert value["rendered_bundle_count"] == old["rendered_bundle_count"] == 3
    assert value["transport_confirmed_record_ids"] == old["transport_confirmed_record_ids"]


def test_low_items_hedge_inside_the_sentence_high_items_stay_plain_zh():
    text = packet(ZH_ITEMS, "示例项目的周会是哪天？", hedged_format=True)["rendered_context"]
    assert "  - 用户把示例项目的周会定在周二上午。\n" in text
    assert "  - （待核实）用户曾提到，可能相关：用户提到周会以后也许改到周四。" in text
    assert "  - （待核实）与其他记录不一致，可能已过时：示例项目曾在每周一开会。" in text
    assert "以“（待核实）”开头的要试探着用" in text and "没有相关记忆就照实说没有" in text


def test_english_memories_get_english_wording():
    text = packet(EN_ITEMS, "Where does the user keep project notes?", hedged_format=True)["rendered_context"]
    assert "Reference only:" in text and "If nothing here is relevant, say so." in text
    assert "  - The user keeps the sample project's notes in a plain text file.\n" in text
    assert "  - (to verify) Said by the assistant, unconfirmed, possibly wrong: The assistant suggested moving" in text
    assert "2026-02-02｜id=22222222-bbbb-4bbb-8bbb-000000000001" in text
    assert "0.47" not in text and "0.09" not in text
    assert not re.search(r"\b[A-Z]{4,}\b", text.split("</full_prompt>", 1)[1])  # 不用全大写强措辞


def test_wording_has_no_strong_imperatives():
    for words in hf.WORDING.values():
        for value in words.values():
            assert "必须" not in value and "绝不" not in value and "MUST" not in value and "NEVER" not in value


def test_multi_evidence_bundle_keeps_first_id_and_counts_the_rest():
    items = [
        {"id": "r1", "text": "同一结论的第一条证据。", "occurred_start": "2026-01-01T00:00:00Z", "metadata": {"claim_id": "c-1"}},
        {"id": "r2", "text": "同一结论的第二条证据。", "occurred_start": "2026-02-01T00:00:00Z", "metadata": {"claim_id": "c-1"}},
    ]
    text = packet(items, "问", hedged_format=True)["rendered_context"]
    assert "- [2026-01-01～2026-02-01｜id=r1+1]" in text
    assert text.count("\n  - （待核实）") == 2


def test_demoted_preview_and_same_text_note_are_rewritten_without_long_ids():
    items = [{"id": "r9", "text": "（弱关联1，与本轮提问词面无重合，仅留开头）一段很长的旧记录开头…（另有 2 条同文：x-1、x-2）",
              "metadata": {"_ccy_relevance": {"confidence": "low", "demoted": True}}}]
    text = packet(items, "问", hedged_format=True)["rendered_context"]
    assert "  - （待核实）与本题只沾边，可能无关，仅留开头：一段很长的旧记录开头…（另有 2 条同文）" in text
    assert "x-1" not in text and "弱关联1" not in text


def test_authority_snapshot_stays_plain():
    items = [{"id": "authority:abc", "type": "authority_snapshot", "text": "示例姓名的正确写法是“甲乙”。",
              "metadata": {"source": "deterministic-authority", "constraint": True}}]
    text = packet(items, "问", hedged_format=True)["rendered_context"]
    assert "  - 示例姓名的正确写法是“甲乙”。" in text and "待核实" not in text.split("</full_prompt>", 1)[1]


def test_switch_resolution_env_config_and_per_host():
    assert hf.hedged_format_enabled("claude-code", {}, env={}) is False
    assert hf.hedged_format_enabled("claude-code", {}, env={hf.ENV_KEY: "on"}) is True
    assert hf.hedged_format_enabled("codex", {}, env={hf.ENV_KEY: "claude"}) is False
    assert hf.hedged_format_enabled("claude-desktop", {}, env={hf.ENV_KEY: "claude"}) is True
    assert hf.hedged_format_enabled("codex", {}, env={hf.ENV_KEY: "claude-code,codex"}) is True
    assert hf.hedged_format_enabled("codex", {hf.CONFIG_KEY: True}, env={}) is True
    assert hf.hedged_format_enabled("codex", {hf.CONFIG_KEY: ["codex"]}, env={}) is True
    assert hf.hedged_format_enabled("codex", {hf.CONFIG_KEY: True}, env={hf.ENV_KEY: "off"}) is False
    assert hf.hedged_format_enabled("", {}, env={hf.ENV_KEY: "codex"}) is False


def test_host_fit_treats_hedged_items_as_low_and_reads_their_id():
    hedged = "- [2026-05-21｜id=abc-2]\n  - （待核实）用户曾提到，可能相关：示例。\n"
    plain = "- [2026-03-04｜id=abc-1]\n  - 示例。\n"
    assert host_fit._item_is_low(hedged) and not host_fit._item_is_low(plain)
    # 旧排版仍按首行标签判断
    assert host_fit._item_is_low("- [来源陈述（未独立核验）｜claim=x｜证据=x｜时间=t]\n  - 正文\n")
    assert not host_fit._item_is_low("- [历史规则参考（本轮指令优先）｜claim=x｜证据=x｜时间=t]\n  - （待核实）正文\n")
    body = "<evolving_profile_memories>\n" + plain + "\n" + hedged + "\n</evolving_profile_memories>"
    # 只超一点：删掉一条就够；先删的应是待核实那条（即使它排在后面的位置更靠后也一样先删低档）
    fitter = host_fit._Fitter(body, limit=len(body) + host_fit.NOTE_RESERVE - 5)
    fitter.drop_candidates()
    assert fitter.dropped == ["abc-2"]
    assert "id=abc-1" in fitter.text and "id=abc-2" not in fitter.text


def test_recall_fit_hook_context_rebuild_keeps_hedged_format():
    import recall
    args = {"full_prompt": "示例项目的周会是哪天？", "items": json.loads(json.dumps(ZH_ITEMS)), "required_slots": [],
            "full_prompt_source": "fallback_context_envelope", "guidance_reserve_chars": 0, "guidance_preferred_types": [],
            "validated_coverage": {}, "hedged_format": True}
    first = build_memory_packet(**args)
    context = "<evolving_profile_memories>\n" + "x" * 900 + "\n" + first["rendered_context"] + "\n</evolving_profile_memories>"
    fitted, limited = recall.fit_hook_context(context, first, args, {"hookContextMaxChars": 1400})
    assert limited.get("format") == "hedged"
    assert limited["rendered_bundle_count"] < 3  # 确实因预算重建过
    assert "claim=" not in fitted and "来源陈述" not in fitted
    assert "以“（待核实）”开头的要试探着用" in fitted


def test_compare_script_on_sample():
    spec = importlib.util.spec_from_file_location("hedged_compare", ROOT / "scripts" / "hedged-format-compare.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    cases = json.loads(SAMPLE.read_text(encoding="utf-8"))["cases"]
    rows = [mod.render_case(c) for c in cases]
    summary = mod.summarize(rows)
    assert summary["same_bundle_counts"] is True
    assert summary["saved_item_chars_per_item"] > 0
    assert summary["hedged_items"] >= 4
    # 旧排版不再重复写证据编号后，两种排版的词元数已接近，新排版的好处只剩表态，不再断言更省
    report = mod.text_report(rows, summary)
    assert "旧排版" in report and "新排版" in report


def test_rewritten_observation_shows_the_date_of_its_last_source():
    row = {"id": "o1", "text": "2026年12月22日5609项测试通过。", "occurred_start": "2026-09-20T00:00:00Z",
           "mentioned_at": "2026-12-22T00:00:00Z", "metadata": {}}
    shown = lambda kind: json.dumps(packet([{**row, "type": kind}], "测试"), ensure_ascii=False, default=str)  # noqa: E731
    assert "2026-12-22T" in shown("observation") and "2026-09-20" not in shown("observation")
    assert "2026-09-20" in shown("world")
