"""WP-805：打包层近似重复折叠与单条限长。开关默认关，关着时输出逐字节不变。夹具全部虚构。"""
import copy
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from lib import pack_dedupe as pd  # noqa: E402
from lib import recall_delivery as rd  # noqa: E402
from lib.memory_packet import build_memory_packet  # noqa: E402

STATEMENT_ZH = "决定：发布流程改为先在预发环境完成冒烟验证，再由负责人在周五下午统一发布，回滚方案写进发布单。"
STATEMENT_EN = "Decision: the release flow runs smoke checks in staging first, then the owner ships on Friday afternoon, with the rollback plan written into the release ticket."


def item(rid, text, **extra):
    row = {"id": rid, "text": text, "type": "world_fact", "metadata": {}}
    row.update(extra)
    return row


def pack(items, **kw):
    return build_memory_packet(full_prompt="发布流程怎么定的", items=items, **kw)


# ---------------------------------------------------------------- 开关关：逐字节不变

def test_switches_off_output_is_byte_identical_and_has_no_new_keys():
    items = [item("a", STATEMENT_ZH), item("b", STATEMENT_ZH + "。"), item("c", "另一件无关的事情，需要在下周三之前完成评审。")]
    legacy = pack(items, max_rendered_chars=900)
    explicit_off = pack(items, max_rendered_chars=900, near_dup_fold=False, item_quota=False)
    assert legacy == explicit_off
    assert "pack_stats" not in legacy and "near_dup_folded" not in legacy
    assert legacy["rendered_context"].count("发布流程改为") == 2  # 关着时近似重复仍各占一位
    assert all("near_dup" not in b and "quota_truncated" not in b for b in legacy["bundles"])


# ---------------------------------------------------------------- 近似重复折叠

def test_near_duplicates_fold_and_ids_stay_readable_zh():
    items = [item("a", STATEMENT_ZH), item("b", STATEMENT_ZH.replace("统一发布", "集中发布")), item("c", "另一件无关的事情，需要在下周三之前完成评审。")]
    packet = pack(items, near_dup_fold=True)
    ctx = packet["rendered_context"]
    assert ctx.count("发布流程改为") == 1
    assert "（另有 1 条相近：b）" in ctx
    assert packet["near_dup_folded"] == [{"kept_claim_id": "a", "folded_count": 1, "folded_evidence_ids": ["b"]}]
    assert packet["pack_stats"]["folded_count"] == 1
    assert packet["admitted_bundle_count"] == 3 and packet["rendered_bundle_count"] == 2
    assert packet["coverage"]["transport_complete"] is True
    folded = [b for b in packet["bundles"] if b["claim_id"] == "b"][0]
    assert folded["delivery_state"] == "folded_near_dup" and folded["folded_into"] == "a"
    assert "b" not in packet["transport_confirmed_record_ids"]  # 被折叠的没有送达，编号只在标注里


def test_near_duplicates_fold_en():
    items = [item("x1", STATEMENT_EN), item("x2", STATEMENT_EN.replace("Friday afternoon", "Friday  afternoon!")),
             item("x3", "Unrelated note: the vendor contract renews in the second quarter of next year.")]
    packet = pack(items, near_dup_fold=True)
    assert packet["rendered_context"].count("smoke checks") == 1
    assert "（另有 1 条相近：x2）" in packet["rendered_context"]


def test_different_numbers_dates_versions_do_not_fold():
    a = "当前线上稳定版本 6.2.9，已于本周完成灰度并全量发布，回滚方案保持不变。"
    b = "当前线上稳定版本 6.2.10，已于本周完成灰度并全量发布，回滚方案保持不变。"
    assert pd.fold_near_dups([a, b]) == {}
    d1 = "项目评审会议定于 2026-12-18 下午召开，请各负责人提前准备材料并同步风险清单。"
    d2 = "项目评审会议定于 2026-12-25 下午召开，请各负责人提前准备材料并同步风险清单。"
    assert pd.fold_near_dups([d1, d2]) == {}
    e1 = "The stable build is v6.2.9 and the rollout finished this week without any rollback."
    e2 = "The stable build is v6.2.10 and the rollout finished this week without any rollback."
    assert pd.fold_near_dups([e1, e2]) == {}
    packet = pack([item("a", a), item("b", b)], near_dup_fold=True)
    assert packet["rendered_bundle_count"] == 2 and packet["pack_stats"]["folded_count"] == 0
    # 数字完全一致时仍折叠
    assert pd.fold_near_dups([a, a + "。"]) == {0: [1]}


def test_negation_difference_does_not_fold():
    a = "发布流程改为先在预发环境完成冒烟验证，再由负责人在周五下午统一发布，回滚方案写进发布单，并且启用灰度。"
    b = a.replace("并且启用灰度", "并且不启用灰度")
    assert pd.fold_near_dups([a, b]) == {}


def test_shorter_later_text_contained_in_kept_folds_but_longer_later_does_not():
    short = "发布流程改为先在预发环境完成冒烟验证，再由负责人在周五下午统一发布。"
    long = short + "回滚方案写进发布单，并由值班同学在发布后一小时内复核监控指标，异常时立即回滚。"
    assert pd.fold_near_dups([long, short]) == {0: [1]}   # 短的是长的子集：折叠
    assert pd.fold_near_dups([short, long]) == {}         # 后面的更长、带新信息：不折叠


def test_conflict_bundles_are_never_folded():
    items = [item("a", STATEMENT_ZH), item("b", STATEMENT_ZH, metadata={"conflict": True})]
    packet = pack(items, near_dup_fold=True)
    assert packet["rendered_bundle_count"] == 2


def test_threshold_is_configurable():
    a = "发布流程改为先在预发环境完成冒烟验证，再由负责人在周五下午统一发布，回滚方案写进发布单。"
    b = "发布流程改为先在预发环境完成冒烟验证，再由负责人在周五下午统一发布，回滚方案另行记录在值班手册里。"
    assert pd.fold_near_dups([a, b], threshold=0.95) == {}
    assert pd.fold_near_dups([a, b], threshold=0.6) == {0: [1]}


def test_short_texts_never_fold():
    assert pd.fold_near_dups(["版本 6.2.9 已发布", "版本 6.2.9 已发布。"]) == {}


# ---------------------------------------------------------------- 单条限长

def long_summary(sentences=40):
    return "".join(f"第{i}段纪要：本次评审讨论了第{i}项改进事项并记录了结论。" for i in range(sentences))


def test_item_quota_cuts_long_item_at_sentence_boundary_and_later_items_fit():
    big = long_summary()
    smalls = [item(f"s{i}", f"独立事实{i}：负责人在第{i}周完成了对应模块的验收并记录了结论。") for i in range(4)]
    items = [item("big", big)] + smalls
    base = pack(items, max_rendered_chars=1600)
    capped = pack(items, max_rendered_chars=1600, item_quota=True)
    assert base["rendered_bundle_count"] == 0 or base["rendered_bundle_count"] < capped["rendered_bundle_count"]
    assert capped["rendered_bundle_count"] == 5
    ctx = capped["rendered_context"]
    assert pd.QUOTA_MARKER in ctx
    assert len(ctx) <= 1600
    big_block = ctx.split(pd.QUOTA_MARKER)[0]
    assert big_block.rstrip().endswith("。")   # 落在句号上
    assert "claim=big" in ctx                     # 编号在，可回读
    stats = capped["pack_stats"]
    assert stats["truncated_count"] == 1 and stats["extra_rendered_count"] == capped["rendered_bundle_count"] - base["rendered_bundle_count"] > 0
    assert stats["baseline_deferred_count"] > stats["deferred_count"]


def test_item_quota_en_and_short_items_untouched():
    big = " ".join(f"Sentence number {i} records a conclusion of the review meeting." for i in range(60))
    items = [item("big", big), item("tiny", "A short fact that should stay whole and untouched.")]
    capped = pack(items, max_rendered_chars=2000, item_quota=True, item_quota_ratio=0.25)
    ctx = capped["rendered_context"]
    assert ctx.count(pd.QUOTA_MARKER) == 1 and "A short fact that should stay whole and untouched." in ctx
    cut = ctx.split(pd.QUOTA_MARKER)[0]
    assert cut.rstrip().endswith(".")


def test_item_quota_ratio_and_switch_are_independent():
    big = long_summary()
    items = [item("big", big), item("dup1", STATEMENT_ZH), item("dup2", STATEMENT_ZH)]
    only_quota = pack(items, max_rendered_chars=3000, item_quota=True)
    only_fold = pack(items, max_rendered_chars=3000, near_dup_fold=True)
    assert pd.QUOTA_MARKER in only_quota["rendered_context"] and "相近" not in only_quota["rendered_context"]
    assert "相近" in only_fold["rendered_context"] and pd.QUOTA_MARKER not in only_fold["rendered_context"]


def test_truncate_at_boundary_prefers_paragraph_or_sentence():
    text = "第一句。第二句。第三句很长很长很长很长很长。"
    cut, did = pd.truncate_at_boundary(text, 12)
    assert did and cut.endswith("。") and len(cut) <= 12
    assert pd.truncate_at_boundary("短", 12) == ("短", False)
    cut, did = pd.truncate_at_boundary("没有任何标点的一长串文字" * 5, 10)
    assert did and len(cut) == 10


def test_switch_resolution_env_over_config():
    assert pd.switch_enabled(None, pd.ENV_ITEM_QUOTA, env={}) is False
    assert pd.switch_enabled(True, pd.ENV_ITEM_QUOTA, env={}) is True
    assert pd.switch_enabled(True, pd.ENV_ITEM_QUOTA, env={pd.ENV_ITEM_QUOTA: "0"}) is False
    assert pd.switch_enabled(False, pd.ENV_NEAR_DUP_FOLD, env={pd.ENV_NEAR_DUP_FOLD: "1"}) is True
    assert pd.clean_threshold("bad") == 0.9 and pd.clean_ratio(5) == 1.0


# ---------------------------------------------------------------- 检索工具这一路（annotate 页）

def rows3():
    return [
        {"id": "m1", "text": STATEMENT_ZH, "confidence": "high"},
        {"id": "m2", "text": STATEMENT_ZH.replace("统一发布", "集中发布"), "confidence": "high"},
        {"id": "m3", "text": "另一件无关的事情，需要在下周三之前完成评审。", "confidence": "high"},
    ]


def test_fold_near_dup_rows_keeps_ids_and_does_not_mutate_input():
    rows = rows3()
    before = copy.deepcopy(rows)
    kept, folded = rd.fold_near_dup_rows(rows)
    assert rows == before
    assert [r["id"] for r in kept] == ["m1", "m3"] and folded == ["m2"]
    assert kept[0]["near_dup_count"] == 1 and kept[0]["near_dup_ids"] == ["m2"]


def test_fold_near_dup_rows_respects_numbers():
    rows = [{"id": "v1", "text": "当前线上稳定版本 6.2.9，已于本周完成灰度并全量发布，回滚方案保持不变。"},
            {"id": "v2", "text": "当前线上稳定版本 6.2.10，已于本周完成灰度并全量发布，回滚方案保持不变。"}]
    kept, folded = rd.fold_near_dup_rows(rows)
    assert len(kept) == 2 and folded == []


def test_projection_passes_near_dup_fields():
    from lib.host_projection import _MEMORY_FIELDS
    assert "near_dup_count" in _MEMORY_FIELDS and "near_dup_ids" in _MEMORY_FIELDS
