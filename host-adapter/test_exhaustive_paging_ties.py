"""复审 B3：同一时间值的多行在翻页时不漏不重；盘点通道与 ep_exhaustive_search 同匹配、同排序，next_offset 可互通。

集成部分只连独立测试库（端口 5556，库名 hindsight），连不上就跳过；所有改动在一个事务里做，结束时回滚，
不留下任何行或表。数据全部虚构。
"""
import os
import sys
import uuid
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from lib import exhaustive_query as eq  # noqa: E402
from lib import inventory_reconcile as ir  # noqa: E402

TEST_DSN = os.environ.get("EP_TEST_PG_DSN", "postgresql://hindsight:hindsight@127.0.0.1:5556/hindsight")


def test_order_has_unique_tiebreaker():
    for mode, col in eq.MU_TIME_COLS.items():
        assert eq.mu_order_by(col).endswith(", mu.id"), mode
    src_eq = (HERE / "lib" / "exhaustive_query.py").read_text(encoding="utf-8")
    src_ir = (HERE / "lib" / "inventory_reconcile.py").read_text(encoding="utf-8")
    assert "ORDER BY {mu_order_by(time_col)}" in src_eq
    assert "ORDER BY {mu_order_by(time_col)}" in src_ir
    assert 'MU_TIME_COLS["either"]' in src_ir


class _Shared:
    """同一个连接给两条通道用：close/rollback 不真关，测试结束统一回滚。"""

    def __init__(self, conn):
        self._conn = conn

    def cursor(self, *a, **k):
        return self._conn.cursor(*a, **k)

    def close(self):
        pass

    def rollback(self):
        pass

    def commit(self):
        pass


@pytest.fixture
def tie_db(monkeypatch):
    psycopg2 = pytest.importorskip("psycopg2")
    try:
        conn = psycopg2.connect(TEST_DSN, connect_timeout=3)
    except Exception as error:  # noqa: BLE001
        pytest.skip(f"测试库不可用：{type(error).__name__}")
    cur = conn.cursor()
    cur.execute("SELECT current_database(), inet_server_port()")
    db, port = cur.fetchone()
    if (db, port) != ("hindsight", 5556):
        conn.close()
        pytest.skip("不是独立测试库，不在这里写")
    bank = "test-b3-" + uuid.uuid4().hex[:8]
    cur.execute("SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name='memory_units' "
                "AND column_name='search_vector_cjk_v1'")
    if not cur.fetchone():
        cur.execute("ALTER TABLE public.memory_units ADD COLUMN search_vector_cjk_v1 tsvector")
    cur.execute("SELECT 1 FROM information_schema.tables WHERE table_schema='ep_events' AND table_name='work_ledger'")
    if not cur.fetchone():
        cur.execute("CREATE SCHEMA IF NOT EXISTS ep_events")
        cur.execute("CREATE TABLE ep_events.work_ledger (host text, session_id text, turn_seq int, started_at timestamptz, "
                    "status text, user_request text, summary_line text, final_answer text, project_key text, "
                    "project_path text, other_paths text[], is_automated boolean DEFAULT false, tools_used text[])")
    cur.execute("SELECT 1 FROM information_schema.tables WHERE table_schema='ep_events' AND table_name='summaries'")
    if not cur.fetchone():
        cur.execute("CREATE TABLE ep_events.summaries (level text, key text, path text, period_start timestamptz, "
                    "period_end timestamptz, project_keys text[], status text)")
    cur.execute("INSERT INTO public.banks (bank_id) VALUES (%s) ON CONFLICT DO NOTHING", (bank,))
    # 37 行：三个时间值，每个时间值十多行，正文都含虚构对象词
    stamps = ["2026-01-03T10:00:00+08:00", "2026-01-02T10:00:00+08:00", "2026-01-01T10:00:00+08:00"]
    for i in range(37):
        cur.execute("INSERT INTO public.memory_units (id, bank_id, text, fact_type, event_date) VALUES (%s,%s,%s,'world',%s)",
                    (str(uuid.uuid4()), bank, f"虚构对象甲第{i}条记录", stamps[i % 3]))
    shared = _Shared(conn)
    monkeypatch.setattr(ir, "_connect", lambda: shared)
    monkeypatch.setattr(eq, "_connect", lambda: shared)
    try:
        yield bank, cur
    finally:
        conn.rollback()
        conn.close()


def _page_ids(fetch, page):
    ids, offset = [], 0
    while offset is not None:
        got = fetch(offset, page)
        ids.extend(i["id"] for i in got["items"])
        offset = got["next_offset"]
    return ids


def test_paging_with_tied_timestamps_has_no_gaps_or_repeats(tie_db):
    bank, cur = tie_db
    cur.execute("SELECT id::text FROM public.memory_units WHERE bank_id=%s", (bank,))
    expected = {r[0] for r in cur.fetchall()}
    assert len(expected) == 37

    def inv(offset, page):
        return ir.sql_units_page(bank, ["虚构对象甲"], offset=offset, limit=page)

    def exh(offset, page):
        return eq.exhaustive_search(bank_id=bank, keywords=["虚构对象甲"], sections=["memory_units"],
                                    include_summaries=False, limit=page, offset=offset,
                                    max_output_chars=eq.MAX_OUTPUT_CHARS_CAP)["memory_units"]

    for page in (5, 7, 10):
        a = _page_ids(inv, page)
        b = _page_ids(exh, page)
        assert len(a) == len(set(a)) == 37 and set(a) == expected
        assert a == b  # 同匹配同排序：盘点通道的 next_offset 交给 ep_exhaustive_search 续读逐条一致
    # 混合翻页：前一页盘点通道、后面全部 ep_exhaustive_search
    first = inv(0, 10)
    mixed = [i["id"] for i in first["items"]]
    offset = first["next_offset"]
    while offset is not None:
        got = exh(offset, 9)
        mixed.extend(i["id"] for i in got["items"])
        offset = got["next_offset"]
    assert mixed == _page_ids(inv, 10)


def test_like_pattern_escapes_wildcards():
    """复审三级 7：字面的 % 与 _ 不再当通配符。"""
    assert eq.like_pattern("50%_a") == "%50\\%\\_a%"
    assert eq.like_pattern("a\\b") == "%a\\\\b%"


def test_terms_with_wildcard_characters_skip_the_word_index():
    """分词会丢掉 % 和 _，走全文索引就成了找"对象"。"""
    for term, indexed in (("对象", True), ("对象_", False), ("100%", False)):
        clause, _ = eq._keyword_clause(["mu.text"], [term], cjk_vector_col="mu.v")
        assert ("tsquery" in clause) is indexed and "ILIKE" in clause, term


def test_literal_wildcards_do_not_match_everything(tie_db):
    bank, _ = tie_db
    assert ir.sql_units_page(bank, ["%"], limit=50)["total_matched"] == 0
    assert ir.sql_units_page(bank, ["对象_"], limit=50)["total_matched"] == 0
    assert ir.sql_count_term(bank)("%") == 0
    assert ir.sql_entity_rollup(bank, ["_"], [], False)["total"] == 0
    assert ir.sql_units_page(bank, ["虚构对象甲"], limit=50)["total_matched"] == 37
