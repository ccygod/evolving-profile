"""复审 A1：主库编号运行时解析，代码里不写死；解析不到时给明确错误，不静默用默认值。数据全部虚构。"""
import json
import os
import re
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from lib import exhaustive_query as eq  # noqa: E402

FAKE = "fictional-bank-for-tests"


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    for name in ("EVOLVING_PROFILE_BANK_ID", "EVOLVING_PROFILE_GUIDANCE_CONFIG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EVOLVING_PROFILE_STATE_ROOT", str(tmp_path / "state"))
    return tmp_path / "state"


def _write_guidance(state, bank):
    (state / "guidance-v1").mkdir(parents=True, exist_ok=True)
    (state / "guidance-v1" / "guidance-v1.json").write_text(json.dumps({"bank_id": bank}), encoding="utf-8")


def test_env_wins_over_state_config(clean_env, monkeypatch):
    _write_guidance(clean_env, "from-config")
    monkeypatch.setenv("EVOLVING_PROFILE_BANK_ID", FAKE)
    assert eq.resolve_bank_id() == FAKE


def test_state_config_is_read_at_call_time(clean_env):
    _write_guidance(clean_env, FAKE)
    assert eq.resolve_bank_id() == FAKE


def test_explicit_guidance_config_path(clean_env, monkeypatch, tmp_path):
    cfg = tmp_path / "elsewhere.json"
    cfg.write_text(json.dumps({"bank_id": "explicit-" + FAKE}), encoding="utf-8")
    monkeypatch.setenv("EVOLVING_PROFILE_GUIDANCE_CONFIG", str(cfg))
    _write_guidance(clean_env, FAKE)
    assert eq.resolve_bank_id() == "explicit-" + FAKE


def test_missing_configuration_is_an_explicit_error(clean_env):
    with pytest.raises(eq.BankNotConfigured) as err:
        eq.resolve_bank_id()
    assert "EVOLVING_PROFILE_BANK_ID" in str(err.value)
    assert eq.resolve_bank_id(required=False) == ""
    _write_guidance(clean_env, "")  # 空值与缺失一样处理
    with pytest.raises(eq.BankNotConfigured):
        eq.resolve_bank_id()


def test_adapter_source_has_no_literal_bank():
    src = (HERE / "evolving_profile_controller_mcp.py").read_text(encoding="utf-8")
    assert not re.search(r"^BANK\s*=\s*['\"]", src, re.M)
    assert re.search(r"^BANK\s*=\s*resolve_bank_id\(required=False\)", src, re.M)


def test_adapter_bank_accessor(clean_env, monkeypatch):
    import evolving_profile_controller_mcp as mcp
    monkeypatch.setattr(mcp, "BANK", None)
    with pytest.raises(eq.BankNotConfigured):
        mcp._bank()
    _write_guidance(clean_env, FAKE)  # 导入后补上配置：调用时取到
    assert mcp._bank() == FAKE
    monkeypatch.setattr(mcp, "BANK", "patched-" + FAKE)  # 测试与评测的直接赋值照常生效
    assert mcp._bank() == "patched-" + FAKE


def test_adapter_paths_use_the_resolved_bank(clean_env, monkeypatch):
    import evolving_profile_controller_mcp as mcp
    seen = []

    def fake_official(path, body=None, timeout=None, **_):
        seen.append(path)
        return {"items": []}

    monkeypatch.setattr(mcp, "official_json", fake_official)
    monkeypatch.setattr(mcp, "BANK", "patched-" + FAKE)
    mcp.find_sources({"terms": ["虚构短语"]})
    assert seen[-1] == "/v1/default/banks/patched-" + FAKE + "/sources/search"
    monkeypatch.setattr(mcp, "BANK", None)  # 没配置：明确报错，不打到空库名
    with pytest.raises(eq.BankNotConfigured):
        mcp.find_sources({"terms": ["虚构短语"]})
    assert len(seen) == 1
