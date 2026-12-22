"""Store memory_units.embedding inside the row instead of out of line.

Revision ID: a6c9d2e4f7b8
Revises: f5b8c1d3e6a7
Create Date: 2026-12-21

An exact scan over out-of-line vectors looks every one of them up through the TOAST index, touching
many times the table's own size in cached pages. Inline, the same scan reads each heap page once.
The row still meets the usual size target, because PostgreSQL moves longer text columns out instead.

Only for halfvec columns of at most 768 dimensions: a wider inline vector would leave too little room
in the row (and a very wide one would not fit a page at all). ``CLUSTER`` rewrites the table and its
indexes, grouped by bank and fact type; memory_units is locked meanwhile. Idempotent.
"""

from collections.abc import Sequence

from alembic import context, op
from sqlalchemy import text

from evolving_profile_api.alembic._dialect import run_for_dialect

revision: str = "a6c9d2e4f7b8"
down_revision: str | Sequence[str] | None = "f5b8c1d3e6a7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MAX_INLINE_DIMENSIONS = 768
ORDER_INDEX = "idx_memory_units_bank_fact_type"


def _schema() -> str:
    return context.config.get_main_option("target_schema") or "public"


def _set_storage(mode: str, current: str) -> None:
    bind = op.get_bind()
    schema = _schema()
    row = bind.execute(
        text(
            "SELECT format_type(a.atttypid, a.atttypmod), a.atttypmod, a.attstorage::text FROM pg_attribute a "
            "JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :s AND c.relname = 'memory_units' AND a.attname = 'embedding' AND NOT a.attisdropped"
        ),
        {"s": schema},
    ).first()
    if row is None or not row[0].startswith("halfvec(") or row[1] > MAX_INLINE_DIMENSIONS or row[2] != current:
        return
    op.execute(f'ALTER TABLE "{schema}".memory_units ALTER COLUMN embedding SET STORAGE {mode}')
    has_index = bind.execute(
        text("SELECT 1 FROM pg_indexes WHERE schemaname = :s AND tablename = 'memory_units' AND indexname = :i"),
        {"s": schema, "i": ORDER_INDEX},
    ).scalar()
    if has_index:
        op.execute(f'CLUSTER "{schema}".memory_units USING {ORDER_INDEX}')
        op.execute(f'ALTER TABLE "{schema}".memory_units SET WITHOUT CLUSTER')
    op.execute(f'ANALYZE "{schema}".memory_units')


def _pg_upgrade() -> None:
    _set_storage("PLAIN", "e")


def _pg_downgrade() -> None:
    _set_storage("EXTERNAL", "p")


def _noop() -> None:
    return None


def upgrade() -> None:
    run_for_dialect(pg=_pg_upgrade, oracle=_noop)


def downgrade() -> None:
    run_for_dialect(pg=_pg_downgrade, oracle=_noop)
