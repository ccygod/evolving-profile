"""Two-character index for literal search over retained source text (chunks).

The trigram index (``e2a5b7c9d4f6``) cannot serve a two-character term, and most Chinese words
have two characters, so one such term sent the whole search back to a table scan: 1.05 s for two
terms on 31k chunks. ``hindsight_cjk_bigrams_v1`` already splits CJK runs into every adjacent
pair, so indexing its output answers those terms exactly; the same search takes about 90 ms.

PostgreSQL only, built CONCURRENTLY, and skipped where that function is not installed;
``source_search.source_predicate`` checks that the index exists before relying on it.

Revision ID: b7d1f3a5c8e2
Revises: a6c9d2e4f7b8
Create Date: 2026-12-22
"""

from collections.abc import Sequence

from alembic import context, op
from sqlalchemy import text

from evolving_profile_api.alembic._dialect import run_for_dialect

revision: str = "b7d1f3a5c8e2"
down_revision: str | Sequence[str] | None = "a6c9d2e4f7b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX_NAME = "idx_chunks_text_cjk2"


def _pg_schema_prefix() -> str:
    schema = context.config.get_main_option("target_schema")
    return f'"{schema}".' if schema else ""


def _pg_upgrade() -> None:
    bind = op.get_bind()
    schema = _pg_schema_prefix()
    fn_schema = bind.execute(
        text("SELECT n.nspname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
             "WHERE p.proname = 'hindsight_cjk_bigrams_v1' AND p.provolatile = 'i' "
             "ORDER BY n.nspname = COALESCE(:target_schema, current_schema()) DESC LIMIT 1"),
        {"target_schema": context.config.get_main_option("target_schema") or None},
    ).scalar()
    if not fn_schema:
        return
    with op.get_context().autocommit_block():
        invalid = bind.execute(
            text(
                "SELECT NOT i.indisvalid FROM pg_class c "
                "JOIN pg_index i ON c.oid = i.indexrelid "
                "JOIN pg_namespace n ON c.relnamespace = n.oid "
                "WHERE c.relname = :index_name AND n.nspname = COALESCE(:target_schema, current_schema())"
            ),
            {"index_name": _INDEX_NAME, "target_schema": context.config.get_main_option("target_schema") or None},
        ).scalar()
        if invalid:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {schema}{_INDEX_NAME}")
        op.execute(
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX_NAME} "
            f"ON {schema}chunks USING gin (to_tsvector('simple'::regconfig, "
            f'"{fn_schema}".hindsight_cjk_bigrams_v1(chunk_text)))'
        )


def _pg_downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_pg_schema_prefix()}{_INDEX_NAME}")


def _noop() -> None:
    return None


def upgrade() -> None:
    run_for_dialect(pg=_pg_upgrade, oracle=_noop)


def downgrade() -> None:
    run_for_dialect(pg=_pg_downgrade, oracle=_noop)
