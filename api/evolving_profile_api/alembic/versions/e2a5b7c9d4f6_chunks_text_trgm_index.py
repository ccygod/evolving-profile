"""Trigram index for literal search over retained source text (chunks).

``POST /sources/search`` answers "which original passage contains these words" with
``LOWER(chunk_text) LIKE '%term%'``. Without an index every call read and lower-cased the
whole table: 1.1 s for two terms on 30k chunks, 2-7 s under load, and the largest single
share of database time on a live bank. With this index the same query takes about 15 ms.

A term shorter than three characters has no trigram, so those still scan the table.

PostgreSQL only, built CONCURRENTLY so retains are not blocked; see ``c4e8a1b7d2f6`` for
why an invalid leftover is dropped first. Skipped when ``pg_trgm`` is not installed.

Revision ID: e2a5b7c9d4f6
Revises: d1f4a6b8c3e5
Create Date: 2026-12-21
"""

from collections.abc import Sequence

from alembic import context, op
from sqlalchemy import text

from evolving_profile_api.alembic._dialect import run_for_dialect

revision: str = "e2a5b7c9d4f6"
down_revision: str | Sequence[str] | None = "d1f4a6b8c3e5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX_NAME = "idx_chunks_text_trgm"


def _pg_schema_prefix() -> str:
    schema = context.config.get_main_option("target_schema")
    return f'"{schema}".' if schema else ""


def _pg_upgrade() -> None:
    bind = op.get_bind()
    schema = _pg_schema_prefix()
    trgm_schema = bind.execute(
        text("SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace WHERE e.extname = 'pg_trgm'")
    ).scalar()
    if not trgm_schema:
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
            f'ON {schema}chunks USING gin (lower(chunk_text) "{trgm_schema}".gin_trgm_ops)'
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
