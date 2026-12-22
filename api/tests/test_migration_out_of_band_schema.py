"""c4e8a1d6b3f9 creates what long-lived installs got by hand, and is a no-op where it exists."""

import asyncio
import re
import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

from evolving_profile_api.alembic.versions import c4e8a1d6b3f9_codify_out_of_band_schema as migration
from evolving_profile_api.engine.search.lexical_channels import cjk_document_bigrams

_REPO = Path(__file__).resolve().parents[2]
_SCRIPTS = str(_REPO / "api" / "evolving_profile_api" / "alembic")
_PRE_REVISION = "b7d1f3a5c8e2"
_TEXT = "数据库迁移需要幂等，EP 备份 𠀀𠀁 正常"

_CATALOG = text(
    "SELECT 'rel', c.oid::bigint, c.relname::text, c.relfilenode::bigint FROM pg_class c "
    "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname IN ('public', 'ep_events') "
    "AND c.relname <> 'alembic_version' "
    "UNION ALL SELECT 'fn', oid::bigint, proname::text, 0 FROM pg_proc WHERE proname LIKE 'hindsight%' "
    "UNION ALL SELECT 'trg', oid::bigint, tgname::text, 0 FROM pg_trigger WHERE NOT tgisinternal ORDER BY 1, 2"
)


def _cfg(url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", _SCRIPTS)
    cfg.set_main_option("sqlalchemy.url", url)
    cfg.set_main_option("path_separator", "os")
    return cfg


@pytest.fixture
def fresh_db_url():
    from evolving_profile_api.pg0 import EmbeddedPostgres

    pg0 = EmbeddedPostgres(name="ep-out-of-band-schema-test", port=None)
    loop = asyncio.new_event_loop()
    admin = None
    name = f"oob_{uuid.uuid4().hex[:12]}"
    try:
        base = loop.run_until_complete(pg0.ensure_running())
        admin = create_engine(base, isolation_level="AUTOCOMMIT")
        with admin.connect() as conn:
            conn.execute(text(f"CREATE DATABASE {name}"))
        yield base.rsplit("/", 1)[0] + f"/{name}"
    finally:
        if admin is not None:
            with admin.connect() as conn:
                conn.execute(text(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))
            admin.dispose()
        loop.run_until_complete(pg0.stop())
        loop.close()


def test_fresh_install_gets_objects_backfill_and_then_noop(fresh_db_url):
    cfg = _cfg(fresh_db_url)
    command.upgrade(cfg, _PRE_REVISION)
    engine = create_engine(fresh_db_url)
    insert = text("INSERT INTO memory_units (id, bank_id, text, fact_type) VALUES (:id, 'b', :t, 'world')")
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO banks (bank_id) VALUES ('b')"))
        conn.execute(insert, {"id": uuid.uuid4(), "t": _TEXT})

    command.upgrade(cfg, "head")
    with engine.begin() as conn:
        conn.execute(insert, {"id": uuid.uuid4(), "t": _TEXT})  # filled by the trigger, not the backfill
        assert conn.execute(text("SELECT hindsight_cjk_bigrams_v1(:t)"), {"t": _TEXT}).scalar() == (
            cjk_document_bigrams(_TEXT)
        )
        vectors = conn.execute(text("SELECT search_vector_cjk_v1::text FROM memory_units")).scalars().all()
        assert len(vectors) == 2 and vectors[0] == vectors[1] and "'迁移'" in vectors[0]
        for relation in (
            "public.idx_memory_units_cjk_v1",
            "public.idx_chunks_text_cjk2",
            "ep_events.work_ledger",
            "ep_events.facts_view",
        ):
            assert conn.execute(text("SELECT to_regclass(:r)"), {"r": relation}).scalar(), relation
        before = conn.execute(_CATALOG).all()

    command.stamp(cfg, _PRE_REVISION)
    command.upgrade(cfg, "head")
    with engine.connect() as conn:
        assert conn.execute(_CATALOG).all() == before
    engine.dispose()


def test_embedded_ledger_ddl_matches_the_events_package():
    source = (_REPO / "events" / "ddl" / "001_init.sql").read_text(encoding="utf-8")
    statements = source.split("SET LOCAL search_path = ep_events;")[1].rsplit("COMMIT;", 1)[0]

    def normal(sql: str) -> str:
        return re.sub(r"\s+", " ", sql.replace("ep_events.", "")).strip()

    assert normal(migration._EP_EVENTS_DDL) == normal(statements)
