"""F10 偏好有效性验证的数据接口：回执里的注入 id、与事后信号的严格/宽松关联、样本不足不出结论。虚构数据。"""
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import preference_effectiveness as e  # noqa: E402


def receipt(dirpath, name, check, session, at, stable=(), sections=(), candidates=()):
    body = {"request": {"check_id": check}, "session_id": session, "at": at,
            "result": {"stable_profile": [{"id": i} for i in stable], "preference_candidates": [{"id": i} for i in candidates],
                       "model_sections": [{"guidance_refs": [{"id": i} for i in sections]}]}}
    (dirpath / f"{name}.json").write_text(json.dumps(body))


def signals_db(path, rows):
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE signals (id TEXT PRIMARY KEY, type TEXT, category TEXT, host TEXT, session_id TEXT, turn_index INTEGER,"
               " turn_key TEXT, prompt_fingerprint TEXT, check_id TEXT, at TEXT)")
    for i, (kind, session, check, at) in enumerate(rows):
        db.execute("INSERT INTO signals(id,type,category,session_id,check_id,at) VALUES(?,?,?,?,?,?)", (f"s{i}", kind, "c", session, check, at))
    db.commit(); db.close()


def fixture(tmp_path):
    rdir = tmp_path / "r"; rdir.mkdir()
    receipt(rdir, "1", "c1", "S1", "2026-12-01T10:00:00+00:00", stable=["a", "b"])
    receipt(rdir, "2", "c2", "S1", "2026-12-01T11:00:00+00:00", stable=["a"], sections=["c"], candidates=["z"])
    receipt(rdir, "3", "c3", "S2", "2026-12-02T10:00:00+00:00", stable=["a"])
    receipt(rdir, "dup", "c3", "S2", "2026-12-02T10:00:01+00:00", stable=["b"])        # 同 check_id 合并
    db = tmp_path / "s.sqlite"
    signals_db(db, [("correction", "S1", "c1", "2026-12-01T10:05:00+00:00"), ("reask", "S1", "c2", "2026-12-01T11:05:00+00:00"),
                    ("correction", "S1", None, "2026-12-01T11:30:00+00:00"), ("correction", "S9", "gone", "2026-12-01T10:00:00+00:00")])
    return rdir, db


def test_only_delivered_ids_count_and_same_check_id_is_merged(tmp_path):
    rdir, _ = fixture(tmp_path)
    rows = {r["check_id"]: r for r in e.load_injections(rdir)}
    assert rows["c2"]["ids"] == {"a", "c"} and "z" not in rows["c2"]["ids"]              # 候选不算注入
    assert rows["c3"]["ids"] == {"a", "b"}


def test_strict_and_window_links_are_reported_separately(tmp_path):
    rdir, db = fixture(tmp_path)
    out = e.effectiveness(e.load_injections(rdir), e.load_signals(db), min_n=2)
    units = {u["id"]: u for u in out["units"]}
    assert out["injection_turns"] == 3 and out["signals_with_check_id"] == 3 and out["signals_matched_strictly"] == 2
    assert units["a"]["n"] == 3 and units["a"]["strict_corrected_turns"] == 1            # 只有 c1 的纠正算严格关联
    assert units["a"]["window_corrected_turns"] == 1                                      # 无 check_id 的纠正落在 c2 之后
    assert units["b"]["n"] == 2 and units["b"]["strict_corrected_turns"] == 1


def test_small_samples_report_n_and_draw_no_conclusion(tmp_path):
    rdir, db = fixture(tmp_path)
    out = e.effectiveness(e.load_injections(rdir), e.load_signals(db), min_n=20)
    assert out["units_sufficient"] == 0
    assert all(u["sufficient"] is False and u["conclusion"] is None and "样本不足" in u["note"] and "corrected_rate" not in u for u in out["units"])
    enough = e.effectiveness(e.load_injections(rdir), e.load_signals(db), min_n=3)
    unit = {u["id"]: u for u in enough["units"]}["a"]
    assert unit["conclusion"] is None and "corrected_rate" in unit and "不能解释" in unit["note"]  # 样本够也只给描述性比率
    assert unit["always_on"] is True and "note_always_on" in unit


def test_missing_inputs_degrade_to_empty(tmp_path):
    out = e.effectiveness(e.load_injections(tmp_path / "nope"), e.load_signals(tmp_path / "nope.sqlite"))
    assert out["injection_turns"] == 0 and out["units"] == [] and out["paired_replay"]["pairs"] == 0


def test_cli_writes_the_full_result(tmp_path, capsys):
    rdir, db = fixture(tmp_path)
    out_file = tmp_path / "out.json"
    assert e.main(["--receipts-dir", str(rdir), "--signals-db", str(db), "--traces-dir", str(tmp_path / "t"), "--json", str(out_file)]) == 0
    assert json.loads(out_file.read_text())["schema"] == e.SCHEMA and "top_units" in capsys.readouterr().out
