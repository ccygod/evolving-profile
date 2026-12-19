"""人工体检待测队列的只读投影：开关关闭时说明原因、有条目时给颜色与提示词、隐藏文字模式不外带题面。数据全为虚构。"""
import datetime as dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ep7_projection as ep7  # noqa: E402


def _seed(root: Path):
    ep7._ensure_path(ep7.host_adapter_root())
    from lib import human_checkup as hc  # type: ignore
    q = hc.make_question("q1", "judge", "虚构题面", [("A", "改得对"), ("B", "改错了或改坏了"), ("C", "说不清")], {"kind": "kb_revision"})
    hc.enqueue_human_check(rule_id="incident_rollback", object_key="k", questions=[q], source={"module": "test"}, root=root,
                           environ={"EP_HUMAN_CHECKUP": "on"}, private={"blind": {"q1": {"A": "with", "B": "without"}}})


def test_projection_lists_items_with_prompt_and_no_private(tmp_path, monkeypatch):
    monkeypatch.setenv("EP_HUMAN_CHECKUP", "on")
    monkeypatch.delenv("EP_STATUS_PROJECTION_TEXT", raising=False)
    _seed(tmp_path)
    view = ep7.checkup_projection(tmp_path)
    assert view["available"] and view["count"] == 1 and view["color"] in ("orange", "red")
    assert "【第一部分" in view["items"][0]["prompt"] and view["prompt_all"]
    assert "private" not in json.dumps(view) and "blind" not in json.dumps(view)
    assert "/api/ep7/checkup" in ep7.ROUTES


def test_projection_off_and_hidden_text(tmp_path, monkeypatch):
    monkeypatch.setenv("EP_HUMAN_CHECKUP", "off")
    off = ep7.checkup_projection(tmp_path)
    assert off["available"] is False and off["enabled"] is False and off["color"] == "green"
    monkeypatch.setenv("EP_HUMAN_CHECKUP", "on")
    monkeypatch.setenv("EP_STATUS_PROJECTION_TEXT", "off")
    _seed(tmp_path)
    view = ep7.checkup_projection(tmp_path)
    assert view["items"][0]["questions"][0]["text"] is None and "虚构题面" not in json.dumps(view, ensure_ascii=False)
