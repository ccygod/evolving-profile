"""样本门槛每日检查：首次到线只通知一次、第一次运行不补发、卡住提醒每 14 天最多一次、历史只留 180 天、--dry-run 不写。数据全为虚构。"""
import datetime as dt
import importlib.util
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "status"))
SPEC = importlib.util.spec_from_file_location("ep_sample_gates_watch", HERE / "ep-sample-gates-watch.py")
watch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(watch)
import sample_gates as sg  # noqa: E402

DAY0 = dt.date(2026, 12, 1)


@pytest.fixture
def fake(monkeypatch):
    """把 collect 换成按天给定的数值：values[gate_id] = current；门槛固定 10。"""
    state = {"values": {}}
    real = sg.collect

    def collect(root, *, history=None, today=None, **_):
        measures = {gid: (lambda g: (lambda ctx: {"current": state["values"].get(g), "threshold": 10,
                                                  "unknown_reason": None if g in state["values"] else "测试里没给"}))(gid)
                    for gid in sg.GATE_IDS}
        return real(root, history=history, today=today, measures=measures)

    monkeypatch.setattr(sg, "collect", collect)
    return state


def run(root, day, sent, **kw):
    return watch.run(root, today=day, send=lambda t, m: sent.append((t, m)), **kw)


def test_first_reach_notifies_once(tmp_path, fake):
    sent = []
    fake["values"] = {"k1_replay_pairs": 3}
    run(tmp_path, DAY0, sent)
    assert sent == []
    fake["values"] = {"k1_replay_pairs": 12}
    out = run(tmp_path, DAY0 + dt.timedelta(days=1), sent)
    assert out["newly_reached"] == ["k1_replay_pairs"]
    assert len(sent) == 1 and "夜间配对重放" in sent[0][0] + sent[0][1] and "可以启用" in sent[0][1]
    run(tmp_path, DAY0 + dt.timedelta(days=2), sent)
    fake["values"] = {"k1_replay_pairs": 4}   # 掉回去再到线也不再通知
    run(tmp_path, DAY0 + dt.timedelta(days=3), sent)
    fake["values"] = {"k1_replay_pairs": 20}
    run(tmp_path, DAY0 + dt.timedelta(days=4), sent)
    assert len(sent) == 1


def test_already_reached_on_first_run_is_recorded_silently(tmp_path, fake):
    sent = []
    fake["values"] = {"k1_replay_pairs": 50}
    out = run(tmp_path, DAY0, sent)
    assert sent == [] and out["newly_reached"] == []
    snap = json.loads((tmp_path / sg.SNAPSHOT_REL).read_text())
    assert snap["notified"]["k1_replay_pairs"]["reached_silently"] is True
    run(tmp_path, DAY0 + dt.timedelta(days=1), sent)
    assert sent == []


def test_stall_reminder_at_most_every_14_days(tmp_path, fake):
    sent = []
    fake["values"] = {"k7_router_shadow": 2}
    days_notified = []
    for i in range(30):
        out = run(tmp_path, DAY0 + dt.timedelta(days=i), sent)
        if out["stalled_notified"]:
            days_notified.append(i)
    assert days_notified == [7, 21]
    assert all("卡住" in t for t, _ in sent)
    assert "连续 7 天没有新增" in sent[0][1]


def test_growing_gate_is_not_reported_stalled(tmp_path, fake):
    sent = []
    for i in range(9):
        fake["values"] = {"k7_router_shadow": i % 9}
        run(tmp_path, DAY0 + dt.timedelta(days=i), sent)
    assert sent == []


def test_no_notify_still_writes_history(tmp_path, fake):
    sent = []
    fake["values"] = {"k1_replay_pairs": 1}
    run(tmp_path, DAY0, sent, notify_enabled=False)
    fake["values"] = {"k1_replay_pairs": 11}
    out = run(tmp_path, DAY0 + dt.timedelta(days=1), sent, notify_enabled=False)
    assert sent == [] and out["newly_reached"] == ["k1_replay_pairs"]
    rows = sg.load_history(tmp_path / sg.HISTORY_REL)
    assert [r["values"]["k1_replay_pairs"] for r in rows] == [1, 11]


def test_dry_run_writes_nothing(tmp_path, fake):
    sent = []
    fake["values"] = {"k1_replay_pairs": 1}
    run(tmp_path, DAY0, sent, write=False)
    assert not (tmp_path / "state").exists() and sent == []


def test_history_one_row_per_day_and_keeps_180_days():
    hist = [{"day": (DAY0 - dt.timedelta(days=d)).isoformat(), "values": {}} for d in range(1, 300)]
    rows = watch.merge_history(hist + [{"day": DAY0.isoformat(), "values": {"x": 1}}], {"day": DAY0.isoformat(), "values": {"x": 2}}, DAY0)
    assert rows[-1] == {"day": DAY0.isoformat(), "values": {"x": 2}}
    assert sum(1 for r in rows if r["day"] == DAY0.isoformat()) == 1
    assert rows[0]["day"] > (DAY0 - dt.timedelta(days=180)).isoformat()


def test_multiple_gates_share_one_notification():
    gates = [{"prd": "K7", "title": "甲", "current": 1, "threshold": 2, "unit": "条", "what_it_unlocks": "x"},
             {"prd": "K8", "title": "乙", "current": 1, "threshold": 2, "unit": "条", "what_it_unlocks": "y"}]
    title, message = watch.reached_message(gates)
    assert "2 项" in title and "K7「甲」" in message and "K8「乙」" in message


# ----------------------------------------------------------------- 人工体检待测队列（同一个每日检查顺带跑）

def _kb_run(root, commit, sources=1):
    path = root / "knowledge-plane" / "auto-reflect-runs.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
    batch = {"status": "applied", "commit": commit, "target": "notes/虚构.md", "title": "虚构文档", "sources": [f"note:n-{i}" for i in range(sources)],
             "diff": [{"id": "g-1", "change": "改写", "before": "旧", "after": "新"}, {"id": "g-2", "change": "新增", "before": None, "after": "补"}]}
    path.write_text(json.dumps({"id": "ar-x", "at": at.isoformat(), "dry_run": False, "batches": [batch]}, ensure_ascii=False) + "\n")


def test_checkup_step_queues_and_notifies_once(tmp_path, monkeypatch):
    monkeypatch.setenv("EP_HUMAN_CHECKUP", "on")
    _kb_run(tmp_path, "abc1234")
    sent = []
    out = watch.checkup_step(tmp_path, send=lambda t, m: sent.append((t, m)))
    assert len(out["queued"]) == 1 and len(sent) == 1 and "判断" in sent[0][0]
    again = watch.checkup_step(tmp_path, send=lambda t, m: sent.append((t, m)))
    assert again["queued"] == [] and len(sent) == 1


def test_checkup_step_dry_run_writes_nothing_and_switch_off_skips(tmp_path, monkeypatch):
    monkeypatch.setenv("EP_HUMAN_CHECKUP", "on")
    _kb_run(tmp_path, "abc1234")
    sent = []
    out = watch.checkup_step(tmp_path, send=lambda t, m: sent.append((t, m)), write=False)
    assert out["would_queue"] and not (tmp_path / "state" / "human-checkup").exists() and sent == []
    monkeypatch.setenv("EP_HUMAN_CHECKUP", "off")
    assert watch.checkup_step(tmp_path, send=lambda t, m: sent.append((t, m))) == {"enabled": False}
