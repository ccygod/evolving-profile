"""The extractor's self-contained sentence survives source attribution as a labelled search aid."""
import json
from types import SimpleNamespace

from evolving_profile_api.engine.memories.base import build_text_signals
from evolving_profile_api.engine.retain import source_attribution as sa
from evolving_profile_api.engine.retain.embedding_processing import augment_texts_with_dates


def _fact(meta):
    return SimpleNamespace(fact_text="这个字都看不清了", metadata=meta, occurred_start=None, occurred_end=None,
                           mentioned_at=None, entities=[])


def test_gist_is_kept_with_place_and_bounded():
    assert sa.gist_metadata("周报卡片的重量标签看不清", "周报卡片")["model_gist"] == "周报卡片的重量标签看不清"
    assert sa.gist_metadata("标签看不清", "周报卡片")["model_gist"] == "标签看不清（周报卡片）"
    assert len(sa.gist_metadata("长" * 2000)["model_gist"]) == sa.GIST_MAX_CHARS
    assert sa.gist_metadata(None) == {} == sa.gist_metadata("  ")


def test_a_placeholder_is_not_a_place():
    for empty in ("N/A", "n/a", "NA", "不适用", "无", "未提及", "未说明具体地点"[:3], "None", "N/A（线上对话）", " "):
        assert sa.gist_metadata("标签看不清", empty)["model_gist"] == "标签看不清", empty
    for place in ("无锡", "无锡工厂", "Nanjing", "NAS 机房", "未来科技城", "没有围墙的展厅"):
        assert sa.gist_metadata("标签看不清", place)["model_gist"] == f"标签看不清（{place}）", place


def test_switch_off(monkeypatch):
    monkeypatch.setenv(sa.ENV_KEEP_GIST, "0")
    assert sa.gist_metadata("x") == {}


def test_search_text_uses_gist_and_is_unchanged_without_one():
    assert augment_texts_with_dates([_fact({})], str) == ["这个字都看不清了"]
    assert "周报卡片" in augment_texts_with_dates([_fact({"model_gist": "周报卡片重量标签看不清"})], str)[0]
    assert build_text_signals(_fact({})) is None
    assert "周报卡片" in build_text_signals(_fact({"model_gist": "周报卡片重量标签看不清"}))


def test_quote_stays_the_stored_text():
    chunk = json.dumps([{"role": "user", "content": "这个字都看不清了", "source_record": {}}], ensure_ascii=False)
    raw = {"source_role": "user", "source_message_index": 0, "source_quote": "这个字都看不清了", "what": "周报卡片重量标签看不清"}
    text, kind, meta = sa.verify_attribution(chunk, raw, {"source_attribution_required": "role_quote_v1"})
    assert (text, kind) == ("这个字都看不清了", "world") and "model_gist" not in meta


def test_speech_act_label_comes_from_wording_and_gist():
    def label(text, role="user", **gist):
        return sa.speech_act_metadata((text, "world", {"source_role": role}), gist)

    assert label("你再看看这个导出有没有问题") == {"speech_act": "one_shot_request"}
    assert label("以后都用中文写提交说明") == {"speech_act": "standing_instruction"}
    assert label("你再看看这个导出", model_gist="用户决定改用新的导出格式") == {}
    assert label("备份放在外接硬盘上") == {} == label("你再看看这个导出", role="assistant")
