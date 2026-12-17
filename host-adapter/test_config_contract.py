"""config_contract：报告默认只读；--write-missing 先备份、只补缺的、不动已有值、可回退。"""
import json
import os
from pathlib import Path

import pytest

from lib.host_integration import config_contract as cc

REPO = Path(__file__).resolve().parents[1]


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def world(tmp_path):
    state = tmp_path / "state"
    shipped = tmp_path / "shipped"
    contract = {
        "schema": "ep.config-contract.v7", "revision": "t1",
        "files": [
            {"id": "policy", "location": "runtime:config/policy.json", "shipped": "policy.json", "schema": "s.policy.v1", "required": True,
             "changes": [{"path": "delivery", "kind": "section", "default_from": "shipped", "absent_behavior": "legacy"},
                         {"path": "delivery.mode", "kind": "key", "default": "annotate", "absent_behavior": "legacy"}]},
            {"id": "kp", "location": "state:kp/config.json", "shipped": None, "schema": "s.kp", "schema_match": "prefix", "required": True,
             "changes": [{"path": "governance", "kind": "section", "default": {"a": False, "b": 3}, "absent_behavior": "defaults"}]},
            {"id": "newfile", "location": "runtime:config/new.json", "shipped": "new.json", "schema": "s.new.v1", "new_file": True,
             "changes": [], "absent_file_behavior": "builtin"},
        ],
        "env": [{"scope": "api", "file": "state:profiles/api.env", "prefix": "P_", "vars": [{"name": "A", "default": "false"}, {"name": "B", "default": "1"}]}],
    }
    write(shipped / "config-contract.v7.json", contract)
    write(shipped / "policy.json", {"schema": "s.policy.v1", "delivery": {"mode": "annotate", "annotate": {"max_results": 60}, "injection": {"mode": "annotate"}}})
    write(state / "runtime/config/policy.json", {"schema": "s.policy.v1", "other": 1})
    write(state / "kp/config.json", {"schema": "s.kp.v1", "enabled": True, "governance": {"a": True}})
    write(state / "profiles/api.env", "P_A=SECRETVALUE\nOTHER=x\n")
    roots = {"state": state, "runtime": state / "runtime", "shipped": shipped}
    return roots, cc.load_contract(shipped / "config-contract.v7.json")


def snapshot(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def by_id(report, file_id):
    return next(f for f in report["files"] if f["id"] == file_id)


def test_report_finds_missing_sections_and_differences(world):
    roots, contract = world
    report = cc.run_check(contract, roots, environ={})
    policy = by_id(report, "policy")
    assert [i["state"] for i in policy["items"]] == ["missing", "missing"]
    kp = by_id(report, "kp")
    assert kp["schema"] == "ok"
    assert kp["items"][0]["state"] == "partial"
    assert kp["items"][0]["missing_keys"] == ["governance.b"]
    assert kp["items"][0]["differing_keys"] == ["governance.a"]       # 值与默认不同被如实报告，不当成缺
    assert by_id(report, "newfile")["file"] == "missing_file"
    assert report["summary"]["clean"] is False


def test_report_mode_writes_nothing(world):
    roots, contract = world
    before = snapshot(roots["state"].parent)
    cc.run_check(contract, roots, environ={})
    assert cc.main(["--state-root", str(roots["state"]), "--shipped-root", str(roots["shipped"])]) == 1
    assert snapshot(roots["state"].parent) == before


def test_env_report_names_only_never_values(world, capsys):
    roots, contract = world
    report = cc.run_check(contract, roots, environ={"P_B": "1"})
    rows = {v["name"]: v for v in report["env"][0]["vars"]}
    assert rows["P_A"]["in_env_file"] is True and rows["P_B"]["in_env_file"] is False and rows["P_B"]["in_process_env"] is True
    cc.main(["--state-root", str(roots["state"]), "--shipped-root", str(roots["shipped"]), "--json"])
    assert "SECRETVALUE" not in capsys.readouterr().out


def test_write_missing_backs_up_adds_only_missing_and_keeps_existing_values(world):
    roots, contract = world
    actions = cc.write_missing(contract, roots, now="20261217000000")
    done = {a["id"]: a for a in actions}
    assert done["policy"]["action"] == "written"
    assert done["kp"]["added"] == ["governance.b"]
    assert done["newfile"]["action"] == "skipped"                      # 文件不存在不凭空造
    policy = json.loads((roots["runtime"] / "config/policy.json").read_text())
    assert policy["delivery"]["mode"] == "annotate" and policy["other"] == 1
    kp = json.loads((roots["state"] / "kp/config.json").read_text())
    assert kp["governance"] == {"a": True, "b": 3}                     # 已有的 a=True 没被改回默认
    backup = Path(done["policy"]["backup"])
    assert backup.name.endswith(".pre-config-contract-20261217000000")
    assert json.loads(backup.read_text()) == {"schema": "s.policy.v1", "other": 1}


def test_write_missing_is_idempotent_and_backup_restores(world):
    roots, contract = world
    first = cc.write_missing(contract, roots, now="1")
    second = cc.write_missing(contract, roots, now="2")
    assert all(a["action"] != "written" for a in second)
    target = roots["runtime"] / "config/policy.json"
    cc.restore_from_backup(target, Path(next(a for a in first if a["id"] == "policy")["backup"]))
    assert json.loads(target.read_text()) == {"schema": "s.policy.v1", "other": 1}


def test_unparseable_file_is_reported_and_left_alone(world):
    roots, contract = world
    bad = roots["runtime"] / "config/policy.json"
    write(bad, "{ not json")
    report = cc.run_check(contract, roots, environ={})
    assert by_id(report, "policy")["file"].startswith("unreadable")
    assert cc.write_missing(contract, roots)[0]["action"] == "skipped"
    assert bad.read_text() == "{ not json"


def test_schema_mismatch_is_reported(world):
    roots, contract = world
    write(roots["state"] / "kp/config.json", {"schema": "other.thing", "governance": {"a": False, "b": 3}})
    assert by_id(cc.run_check(contract, roots, environ={}), "kp")["schema"].startswith("mismatch")


def test_cli_exit_codes(world, tmp_path):
    roots, _ = world
    args = ["--state-root", str(roots["state"]), "--shipped-root", str(roots["shipped"])]
    assert cc.main(args + ["--write-missing", "--only", "policy,kp"]) in (0, 1)
    assert cc.main(args + ["--only", "policy"]) == 0                  # 补齐后与默认一致
    assert cc.main(args + ["--only", "kp"]) == 1                      # kp 里有一个值与默认不同，如实报 1，但不改它
    assert cc.main(["--state-root", str(roots["state"]), "--contract", str(tmp_path / "nope.json")]) == 2


def test_shipped_contract_is_wellformed_and_defaults_resolve():
    contract = cc.load_contract(REPO / "config" / cc.CONTRACT_NAME)
    ids = [f["id"] for f in contract["files"]]
    assert len(ids) == len(set(ids))
    roots = {"state": Path("/nonexistent"), "runtime": Path("/nonexistent/runtime"), "shipped": REPO / "config"}
    for entry in contract["files"]:
        cc.resolve_location(entry["location"], roots)
        for change in entry["changes"]:
            assert cc.expected_default(change, entry, roots) is not cc._MISSING, (entry["id"], change["path"])
            assert change["kind"] in ("key", "section")
            assert change.get("absent_behavior"), (entry["id"], change["path"])


def test_shipped_defaults_equal_the_shipped_files_they_describe():
    """契约里写死的默认值必须与随附配置文件里的值一致，改一处漏另一处会在这里报错。"""
    contract = cc.load_contract(REPO / "config" / cc.CONTRACT_NAME)
    for entry in contract["files"]:
        if not entry.get("shipped"):
            continue
        shipped = json.loads((REPO / "config" / entry["shipped"]).read_text(encoding="utf-8"))
        if entry.get("schema"):
            assert shipped.get("schema") == entry["schema"], entry["id"]
        for change in entry["changes"]:
            if "default" in change:
                assert cc.get_path(shipped, change["path"]) == change["default"], (entry["id"], change["path"])


def test_headers_in_contract_match_host_identity():
    from lib.host_identity import HEADER_HOST, HEADER_HOST_MODEL
    contract = cc.load_contract(REPO / "config" / cc.CONTRACT_NAME)
    assert contract["headers"]["host"] == HEADER_HOST
    assert contract["headers"]["host_model"] == HEADER_HOST_MODEL
