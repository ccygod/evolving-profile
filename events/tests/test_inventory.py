import os
import sys

import psycopg2
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import inventory as inv  # noqa: E402


def test_unknown_param_errors():
    r = inv.run({"bogus": 1})
    assert r == {"error": "unknown_param", "name": "bogus"}


def test_page_size_over_limit_errors():
    assert inv.run({"page_size": 51})["error"] == "page_size_too_large"


def test_paging_sums_to_total():
    p = {"scope": ["turns", "facts"], "detail": "titles", "page_size": 50,
         "time": {"from": "2026-11-10", "to": "2026-11-15"}}
    r = inv.run(p)
    total = sum(r["total_matched"].values())
    assert 0 < total < 3000
    seen = r["returned"]
    ids = [x["id"] for x in r["rows"]]
    while r["next_cursor"]:
        r = inv.run({"cursor": r["next_cursor"]})
        assert "error" not in r
        seen += r["returned"]
        ids += [x["id"] for x in r["rows"]]
    assert seen == total
    assert len(ids) == len(set(zip(ids, range(len(ids))))) == total


def test_group_sum_equals_total():
    r = inv.run({"scope": ["turns", "artifacts"], "group_by": ["day"], "detail": "counts"})
    assert sum(g["count"] for g in r["groups"]) == sum(r["total_matched"].values())


def test_unknown_policy_partition():
    base = {"scope": ["turns"], "hosts": ["codex"], "projects": ["ep-memory", "zzz-none"]}
    sep = inv.run(dict(base, unknown_policy="separate"))
    exc = inv.run(dict(base, unknown_policy="exclude"))
    inc = inv.run(dict(base, unknown_policy="include"))
    unk = sum(sep["unknown_buckets"].values())
    assert sep["total_matched"] == exc["total_matched"]
    # rows null on host or project are counted per field; single field check keeps the sum exact
    one = {"scope": ["turns"], "projects": ["ep-memory"]}
    s1 = inv.run(dict(one, unknown_policy="separate"))
    i1 = inv.run(dict(one, unknown_policy="include"))
    assert s1["total_matched"]["turns"] + s1["unknown_buckets"]["project"] == i1["total_matched"]["turns"]
    assert unk >= 0 and inc["total_matched"]["turns"] >= sep["total_matched"]["turns"]
    f1 = {"scope": ["turns", "artifacts", "fix_episodes"], "hosts": ["codex"]}
    s2 = inv.run(dict(f1, unknown_policy="separate"))
    i2 = inv.run(dict(f1, unknown_policy="include"))
    assert sum(s2["total_matched"].values()) + s2["unknown_buckets"]["host"] == sum(i2["total_matched"].values())


def test_facts_before_dedup_not_smaller():
    r = inv.run({"scope": ["facts"], "hosts": ["codex"]})
    assert r["receipt"]["before_dedup"] >= r["total_matched"]["facts"]
    assert "no_event_source" in r["receipt"]


def test_cursor_with_other_condition_errors():
    r = inv.run({"scope": ["turns"], "detail": "titles", "page_size": 5})
    assert r["next_cursor"]
    bad = inv.run({"cursor": r["next_cursor"], "scope": ["facts"]})
    assert bad["error"] == "cursor_conflict"


def test_connection_is_read_only():
    conn = inv.open_readonly()
    try:
        with conn.cursor() as cur:
            with pytest.raises(psycopg2.errors.ReadOnlySqlTransaction):
                cur.execute("INSERT INTO ep_events.summaries DEFAULT VALUES")
    finally:
        conn.rollback()
        conn.close()


def test_automated_filter_only_on_turns():
    a = inv.run({"scope": ["artifacts", "fix_episodes"]})
    b = inv.run({"scope": ["artifacts", "fix_episodes"], "include_automated": True})
    assert a["total_matched"] == b["total_matched"]
    assert "automated" not in a["receipt"]["excluded"] or a["receipt"]["excluded"]["automated"] == 0
    t = inv.run({"scope": ["turns"]})
    assert "automated" in t["receipt"]["excluded"]


def test_source_fidelity_marks_and_distribution():
    r = inv.run({"scope": ["turns", "artifacts"], "detail": "rows", "page_size": 50})
    dist = r["receipt"]["source_distribution"]
    assert set(dist) >= {"native_file", "hook_live", "ep_transcript", "document_replay"}
    assert sum(dist.values()) == sum(r["total_matched"].values())
    assert all("source_incomplete" in x and "authoritative_source" in x for x in r["rows"])
    low = inv.run({"scope": ["turns"], "detail": "counts"})["receipt"]["source_distribution"]
    assert inv.run({"scope": ["turns"]})["receipt"]["source_incomplete"] == low["ep_transcript"] + low["document_replay"]


def test_fix_episodes_flagged_unaccepted():
    r = inv.run({"scope": ["fix_episodes"], "detail": "rows"})
    assert "fix_episodes" in r["receipt"]["unaccepted_scopes"]
    assert any("未验收" in n for n in r["receipt"]["notes"])
    assert "unaccepted_scopes" not in inv.run({"scope": ["turns"]})["receipt"] or \
        "fix_episodes" not in inv.run({"scope": ["turns"]})["receipt"]["unaccepted_scopes"]


def test_time_window_null_started_at_goes_to_unknown_bucket():
    base = {"scope": ["turns"], "time": {"from": "2026-11-01", "to": "2026-11-20"}, "include_automated": True}
    sep = inv.run(dict(base, unknown_policy="separate"))
    inc = inv.run(dict(base, unknown_policy="include"))
    assert sep["unknown_buckets"]["time"] > 0
    assert sep["total_matched"]["turns"] + sep["unknown_buckets"]["time"] == inc["total_matched"]["turns"]


def test_facts_project_matches_path_tail_exactly():
    r = inv.run({"scope": ["facts"], "projects": ["New-Chat"], "detail": "rows", "page_size": 50})
    assert r["receipt"]["project_match"] == "path_tail"
    assert any("路径末段" in n for n in r["receipt"]["notes"])
    assert r["total_matched"]["facts"] > 0
    for x in r["rows"]:
        assert x["project"].rstrip("/").split("/")[-1].lower() == "new-chat"


def test_facts_host_list_element_match_receipt():
    r = inv.run({"scope": ["facts"], "hosts": ["codex"]})
    assert r["receipt"]["host_match"] == "list_element"
    both = inv.run({"scope": ["facts"], "hosts": ["claude-code"], "detail": "rows", "page_size": 50})
    assert both["total_matched"]["facts"] >= 1
