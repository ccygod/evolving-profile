"""sealed_eval (WP-814): the sealed-set exposure ledger turns into a warn alert once the batch is used up."""
import importlib.util
import json
from pathlib import Path

spec = importlib.util.spec_from_file_location("ep_health_watch", Path(__file__).with_name("ep-health-watch.py"))
hw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hw)


def write(path, rows):
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return path


def test_missing_ledger_is_ok(tmp_path):
    out = hw.check_sealed_eval(tmp_path / "none.jsonl")
    assert out["status"] == "ok" and out["alerts"] == []


def test_below_limit_is_ok_and_reports_remaining(tmp_path):
    f = write(tmp_path / "l.jsonl", [{"batch": "sealed-v1.jsonl", "run_no": i, "limit": 12} for i in range(1, 6)])
    out = hw.check_sealed_eval(f)
    assert out["status"] == "ok" and out["details"]["used"] == 5 and out["details"]["remaining"] == 7


def test_limit_reached_warns_and_only_current_batch_counts(tmp_path):
    rows = [{"batch": "sealed-v0.jsonl", "limit": 2}] * 5 + [{"batch": "sealed-v1.jsonl", "limit": 2}] * 2
    out = hw.check_sealed_eval(write(tmp_path / "l.jsonl", rows))
    assert out["status"] == "warn" and out["details"]["used"] == 2
    assert out["alerts"][0]["id"] == "sealed_eval:retire_due" and "该换了" in out["alerts"][0]["message"]
    rows.append({"batch": "sealed-v1.jsonl", "limit": 2})
    out = hw.check_sealed_eval(write(tmp_path / "l.jsonl", rows))
    assert "已过期批次" in out["alerts"][0]["message"]
    fresh = write(tmp_path / "f.jsonl", rows + [{"batch": "sealed-v2.jsonl", "limit": 2}])
    assert hw.check_sealed_eval(fresh)["status"] == "ok"  # 换批后从头计数
