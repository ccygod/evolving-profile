"""偏好处置脚本：预览不写、执行前备份、合并带走引文与日期、整批撤销后与原样一致。全部虚构数据。"""
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "guidance"))
from repository import GuidanceRepository  # noqa: E402

spec = importlib.util.spec_from_file_location("apply_preference_dispositions", ROOT / "scripts" / "apply-preference-dispositions.py")
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


def _ref(identifier, quote, day):
    return {"memory_id": identifier, "document_id": "doc-" + identifier, "quote": quote, "stored_role": "user",
            "event_at": f"2026-01-{day:02d}T00:00:00+00:00", "evidence_group_id": "origin:" + identifier}


def _unit(identifier, text, refs, **extra):
    return {"id": identifier, "revision": "r-" + identifier, "text": text, "nature": "explicit_requirement", "primary_category": "delivery",
            "scope": {"user_id": "u"}, "scope_level": "global", "applies_when": ["写周报时"], "exceptions": [], "effect_on_action": "旧说明",
            "enforcement": "hard_guardrail", "inject_default": True, "evidence_refs": refs, "source_family_ids": ["f"], **extra}


UNITS = [
    _unit("a", "周报必须先写结论并附三张图", [_ref("1", "以后周报先写结论", 1), _ref("2", "整段说明文件", 2)]),
    _unit("b", "周报开头写结论", [_ref("3", "周报开头就要有结论", 5), _ref("4", "数据要注明来源", 6)]),
    _unit("c", "数据注明来源", [_ref("5", "这个数哪来的，写清楚", 3)]),
    _unit("d", "程序自己的提示", [_ref("6", "内部提示", 4)]),
]


def _item(identifier, action, **extra):
    return {"unit_id": identifier, "revision": "r-" + identifier, "action": action, "reason": "核对后的理由", **extra}


ITEMS = [
    _item("a", "rewrite", changes={"text": "周报先写结论。", "enforcement": "default_policy"}, evidence={"drop": ["整段说明"]}),
    _item("b", "merge", into="a", evidence={"move": [{"to": "c", "match": "注明来源"}]}),
    _item("c", "keep"),
    _item("d", "withdraw"),
]


@pytest.fixture
def world(tmp_path):
    database = tmp_path / "g.sqlite3"
    repo = GuidanceRepository(database, "bank")
    for unit in UNITS:
        repo.store_active_unit_for_migration(unit)
        repo.set_unit_audit(unit["id"], unit["revision"], {"state": "approved", "scope_level": "global", "validity_kind": "stable", "reason": "通过"})
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"bank_id": "bank", "registry": str(database), "owner_token": "o"}))
    dispositions = tmp_path / "dispositions.json"
    dispositions.write_text(json.dumps({"schema": tool.SCHEMA, "items": ITEMS}, ensure_ascii=False))
    return {"repo": repo, "config": config, "file": dispositions, "folder": tmp_path / "preference-dispositions"}


def _snapshot(repo):
    return [{key: value for key, value in unit.items() if key != "preference_audit"} |
            {"audit": {key: unit["preference_audit"].get(key) for key in ("state", "scope_level", "validity_kind", "reason", "superseded_by")}}
            for unit in sorted(repo.active_units(), key=lambda unit: unit["id"])]


def _run(world, *args):
    return tool.main([*args, "--config", str(world["config"])])


def test_plan_writes_nothing(world, capsys):
    before = _snapshot(world["repo"])
    assert _run(world, "--file", str(world["file"])) == 0
    assert "周报先写结论。" in capsys.readouterr().out
    assert _snapshot(world["repo"]) == before and not world["folder"].exists()


def test_apply_then_undo_returns_to_the_exact_start(world):
    before = _snapshot(world["repo"])
    assert _run(world, "apply", "--file", str(world["file"])) == 0
    units = {unit["id"]: unit for unit in world["repo"].active_units()}
    assert units["a"]["text"] == "周报先写结论。" and units["a"]["effect_on_action"] == tool.NEUTRAL_EFFECT
    assert [(ref["quote"], ref["event_at"][:10]) for ref in units["a"]["evidence_refs"]] == [
        ("以后周报先写结论", "2026-01-01"), ("周报开头就要有结论", "2026-01-05")]
    assert units["a"]["governance"]["last_confirmed_at"].startswith("2026-01-05")
    assert "数据要注明来源" in [ref["quote"] for ref in units["c"]["evidence_refs"]]
    assert units["b"]["preference_audit"]["state"] == "superseded" and units["b"]["preference_audit"]["superseded_by"] == "a"
    assert [unit["id"] for unit in world["repo"].withdrawn_units()] == ["d"]

    (saved,) = world["folder"].glob("*-before.sqlite3")
    assert sqlite3.connect(saved).execute("SELECT count(*) FROM unit_revisions WHERE active=1").fetchone()[0] == 4
    (log,) = world["folder"].glob("*-log.jsonl")
    assert _run(world, "undo", "--log", str(log)) == 0
    assert _snapshot(world["repo"]) == before


def test_running_twice_changes_nothing_more(world, capsys):
    _run(world, "apply", "--file", str(world["file"]))
    after = _snapshot(world["repo"])
    capsys.readouterr()
    _run(world, "apply", "--file", str(world["file"]))
    assert _snapshot(world["repo"]) == after


def test_a_unit_edited_since_the_review_is_left_alone_with_everything_merging_into_it(world):
    edited = {**UNITS[0], "text": "后来又改过"}
    world["repo"].write_derived_revision("a", "r-a", edited, reason="edited")
    plan = tool.build_plan(world["repo"].active_units(), tool.validate(json.loads(world["file"].read_text())))
    assert plan["skipped"] == {"a": "changed_since_review", "b": "target_skipped"}
    assert not plan["supersede"] and [row["unit"]["id"] for row in plan["withdraw"]] == ["d"]


def test_undo_keeps_what_was_changed_afterwards(world):
    _run(world, "apply", "--file", str(world["file"]))
    later = next(unit for unit in world["repo"].active_units() if unit["id"] == "a")
    world["repo"].write_derived_revision("a", later["revision"], {**later, "text": "用户后来的更正"}, reason="edited")
    (log,) = world["folder"].glob("*-log.jsonl")
    assert _run(world, "undo", "--log", str(log)) == 1
    units = {unit["id"]: unit for unit in world["repo"].active_units()}
    assert units["a"]["text"] == "用户后来的更正" and units["d"]["revision"] == "r-d" and units["b"]["preference_audit"]["state"] == "approved"


@pytest.mark.parametrize("broken", [
    [_item("b", "merge", into="d"), _item("d", "withdraw")],
    [_item("b", "merge", into="b")],
    [{**_item("a", "rewrite"), "changes": {"id": "x"}}],
    [{**_item("a", "withdraw"), "reason": " "}],
])
def test_an_inconsistent_list_is_refused(broken):
    with pytest.raises(ValueError):
        tool.validate({"schema": tool.SCHEMA, "items": broken})
