import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import midtask


def test_failure_query_is_plain_text_without_hash_or_json(tmp_path, monkeypatch):
    monkeypatch.setattr(midtask, "JOURNAL_ROOT", tmp_path, raising=False)
    q = midtask._error_recall_query(
        {"tool_input": {"command": "git add console/[locale]/page.tsx"},
         "tool_response": {"is_error": True, "error": "Exit code 1\nzsh: no matches found: console/[locale]/page.tsx"}},
        "Bash", 1, "ignored detail")
    assert q.startswith("Bash 报错，过去怎么修：exit 1 ")
    assert "no matches found" in q and "命令：git add" in q
    assert "{" not in q and "is_error" not in q


def test_falls_back_to_detail_when_no_error_text():
    q = midtask._error_recall_query({"tool_response": {"exit_code": 2}}, "Bash", 2, "make test")
    assert q == "Bash 报错，过去怎么修：make test"


def test_home_and_project_prefix_is_dropped_but_relative_path_kept():
    import os
    home = os.path.expanduser("~")
    q = midtask._error_recall_query(
        {"tool_input": {"command": f"ls {home}/Projects/ep-v6/console/[locale]/page.tsx"},
         "tool_response": {"error": f"no matches found: {home}/Projects/ep-v6/console/[locale]/page.tsx"}},
        "Bash", 1, "")
    assert home not in q and "ep-v6" not in q
    assert "console/[locale]/page.tsx" in q


def test_bare_exit_code_is_not_worth_a_search():
    def hook(error):
        return {"tool_response": {"error": error}}
    assert not midtask.error_text_is_searchable(hook("Exit code 1"))
    assert not midtask.error_text_is_searchable(hook("Exit code 1\n12\n/tmp/a/b.py"))
    assert midtask.error_text_is_searchable(hook("Exit code 1\n(eval):22: no matches found: /tmp/*.x"))
    assert midtask.error_text_is_searchable(hook("Exit code 1\n数据库连接失败，请检查端口"))


def test_only_one_error_search_at_a_time_and_with_a_gap(tmp_path, monkeypatch):
    monkeypatch.setattr(midtask.Path, "home", classmethod(lambda cls: tmp_path))
    clock = [1000.0]
    monkeypatch.setattr(midtask.time, "time", lambda: clock[0])
    with midtask.error_recall_slot() as first:
        assert first
        clock[0] += 60
        with midtask.error_recall_slot() as second:
            assert not second  # still held by the first
    clock[0] = 1010.0
    with midtask.error_recall_slot() as soon:
        assert not soon
    clock[0] = 1021.0
    with midtask.error_recall_slot() as later:
        assert later
    (tmp_path / ".evolving-profile/state/error-recall.slot").write_text("broken", encoding="utf-8")
    with midtask.error_recall_slot() as repaired:
        assert repaired
