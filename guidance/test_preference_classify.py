"""F8 维度归类的单独执行入口：强弱词改判规则、dry-run 不写、按批写入与回退、类目表。虚构数据。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import preference_backfill as bf  # noqa: E402
import preference_governance as g  # noqa: E402
from repository import GuidanceRepository  # noqa: E402


def unit(uid, text, category="delivery", **extra):
    return {"id": uid, "revision": "v-" + uid, "text": text, "applies_when": ["撰写文档"], "exceptions": [], "scope": {},
            "primary_category": category, "nature": "explicit_requirement", "scope_level": "global", "evidence_refs": [],
            "preference_audit": {"state": "approved"}, **extra}


def test_generic_prohibition_words_alone_do_not_make_a_redline():
    # 旧规则（不分强弱）会因“禁止/不得”把普通交付规范判成硬红线
    assert g.classify_dimension(unit("a", "交付文档时禁止使用图片展示文字，标题不得嵌入正文"))["dimension"] == "delivery"
    assert g.classify_dimension(unit("b", "涉及不可逆操作的红线：删除前必须先确认，禁止直接清理"))["dimension"] == "mode_switch_redlines"


def test_weak_words_count_only_next_to_a_strong_word():
    assert g.classify_dimension(unit("c", "结论要有证据和来源", category="reasoning"))["dimension"] == "reasoning"
    assert g.classify_dimension(unit("c", "结论要有证据和来源", category="reasoning"))["ambiguous"] is True     # 交给模型看
    assert g.classify_dimension(unit("d", "说实话，不要迎合，结论要有证据", category="communication"))["dimension"] == "epistemics"
    assert g.classify_dimension(unit("e", "已授权你自主推进，不要问我", category="collaboration"))["dimension"] == "autonomy_delegation"


def test_dimension_table_lists_all_eight_classes_five_legacy_three_new():
    summary = bf.summarize_classify([], g.load_config())
    table = summary["dimension_table"]
    assert len(table) == 8 and [r["legacy"] for r in table] == [True] * 5 + [False] * 3
    assert {r["key"] for r in table[5:]} == {"autonomy_delegation", "epistemics", "mode_switch_redlines"}


def _repo(tmp_path, rows):
    repo = GuidanceRepository(tmp_path / "g.sqlite3", "bank-test")
    for row in rows:
        repo.store_active_unit_for_migration({k: v for k, v in row.items() if k != "preference_audit"})
        repo.set_unit_audit(row["id"], row["revision"], {"state": "approved", "reason": "fixture"})
    return repo


ROWS = [unit("auto", "已授权你自主推进，不要问我", "collaboration"), unit("plain", "交付前统一字体字号"),
        unit("epi", "说实话，不要迎合，结论要有证据", "communication")]


def test_dry_run_lists_changes_and_writes_nothing_then_apply_and_rollback(tmp_path):
    repo = _repo(tmp_path, ROWS)
    before = {u["id"]: u["revision"] for u in repo.active_units()}
    units = bf.read_units(tmp_path / "g.sqlite3", immutable=False)
    plan = bf.plan_classify(units)
    summary = bf.summarize_classify(plan)
    assert summary["to_write"] == 2 and {c["id"]: c["new"] for c in summary["changes"]} == {"auto": "autonomy_delegation", "epi": "epistemics"}
    assert {u["id"]: u["revision"] for u in repo.active_units()} == before                    # dry-run 不写
    work = bf.Workdir(tmp_path / "work", "classify")
    out = bf.apply_classify(repo, {u["id"]: u for u in units}, plan, work, batch_size=1, max_batches=1)
    assert out["remaining"] == 1 and len(out["applied_batches"]) == 1
    now = {u["id"]: u for u in repo.active_units()}
    changed = [uid for uid in now if now[uid]["revision"] != before[uid]]
    assert len(changed) == 1 and now[changed[0]]["governance"]["dimension"] in {"autonomy_delegation", "epistemics"}
    assert now[changed[0]]["primary_category"] in {"collaboration", "communication"}           # 旧五维不改
    assert now[changed[0]]["preference_audit"]["state"] == "approved" and now["plain"]["revision"] == before["plain"]
    again = bf.apply_classify(repo, {u["id"]: u for u in bf.read_units(tmp_path / "g.sqlite3", immutable=False)}, plan, work, batch_size=5)
    assert again["remaining"] == 0                                                            # 断点续跑
    bf.rollback(repo, work, out["applied_batches"][0]["batch_id"])
    assert {u["id"]: u["revision"] for u in repo.active_units()}[changed[0]] == before[changed[0]]
    assert len(repo.unit_history(changed[0])) == 2                                            # 派生修订保留


def test_model_judged_dimension_is_not_overridden():
    row = unit("m", "说实话，不要迎合，结论要有证据", "communication", governance={"dimension": "reasoning", "dimension_basis": "model"})
    plan = bf.plan_classify([row])
    assert plan[0]["new"] == "reasoning" and plan[0]["changed"] is False
