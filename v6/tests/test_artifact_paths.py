"""Deliverables under folders with blanks in their names must be found. All paths are invented."""
from v6.artifact_index import extract_deliverable_paths, ledger_deliverable


def paths(text):
    return [row[0] for row in extract_deliverable_paths(text)]


def test_paths_with_blanks_are_read_where_something_encloses_them():
    want = "/Volumes/disk/new projects/方案 终稿.docx"
    for text in (f"在 `{want}`，请看", f'路径："{want}"', f"[方案](<{want}>)", f"见「{want}」", f"文件：\n{want}\n完成",
                 "[方案](/Volumes/disk/new%20projects/方案%20终稿.docx)"):
        assert paths(text) == [want], text
    assert extract_deliverable_paths(f"`{want}`")[0][1:3] == ("方案 终稿.docx", "docx")


def test_plain_paths_and_running_text_stay_as_they_were():
    assert paths("见 /Users/me/a.pdf 和 /Users/me/b.md。") == ["/Users/me/a.pdf", "/Users/me/b.md"]
    assert paths("`cp /Users/me/a.pdf /Users/me/b.pdf`") == ["/Users/me/a.pdf", "/Users/me/b.pdf"]
    assert paths("`/Users/me/a.pdf`") == ["/Users/me/a.pdf"]


def test_files_of_the_ledger():
    assert ledger_deliverable("/Volumes/disk/new projects/a b.pptx") == ("/Volumes/disk/new projects/a b.pptx", "a b.pptx", "pptx")
    for skipped in ("/Users/me/work/tool.py", "notes.md", "/private/tmp/x/out.html", "/Users/me/x/node_modules/r.md", "/Users/me/noext", ""):
        assert ledger_deliverable(skipped) is None, skipped


def test_a_ledger_row_without_a_turn_key_still_gets_a_source():
    from v6.artifact_index import LEDGER_FILES_SQL

    assert "COALESCE(w.turn_key" in LEDGER_FILES_SQL  # source_id is NOT NULL; 2,152 old rows have no key
