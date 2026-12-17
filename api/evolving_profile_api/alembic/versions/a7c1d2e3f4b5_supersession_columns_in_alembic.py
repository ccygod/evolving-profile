"""Bring the 6.2.3 supersession columns into the alembic chain.

Revision ID: a7c1d2e3f4b5
Revises: f3a4b5c6d7e8
Create Date: 2026-12-17

6.2.3 added ``memory_units.superseded_by_id`` / ``supersession_scope`` (and the same pair on
``invalidated_memory_units``, plus ``superseded_claim_tombstones``) through a stand-alone SQL
script (``scripts/migrate_6_2_3_supersession.sql``), not through alembic. Installs that ran the
script have them; a fresh install or a test database built from alembic does not, and the
curation reads and the EP 7.0 lifecycle filter both reference them.

Idempotent (``IF NOT EXISTS``): on a database that already ran the 6.2.3 script this changes
nothing. Downgrade is deliberately a no-op — the columns may predate this revision and hold
data, so dropping them here would destroy what the script created.
"""

from collections.abc import Sequence

from alembic import context, op

from evolving_profile_api.alembic._dialect import run_for_dialect

revision: str = "a7c1d2e3f4b5"
down_revision: str | Sequence[str] | None = "f3a4b5c6d7e8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _schema_prefix() -> str:
    schema = context.config.get_main_option("target_schema")
    return f'"{schema}".' if schema else ""


def _pg_upgrade() -> None:
    schema = _schema_prefix()
    for table in ("memory_units", "invalidated_memory_units"):
        op.execute(
            f"ALTER TABLE IF EXISTS {schema}{table} "
            f"ADD COLUMN IF NOT EXISTS superseded_by_id UUID, "
            f"ADD COLUMN IF NOT EXISTS supersession_scope TEXT"
        )
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {schema}superseded_claim_tombstones (
          id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
          bank_id TEXT NOT NULL,
          old_memory_id UUID,
          superseded_by_id UUID,
          scope_key TEXT NOT NULL,
          old_claim_text TEXT NOT NULL,
          reason TEXT,
          effective_from TIMESTAMPTZ NOT NULL DEFAULT now(),
          created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        f"CREATE INDEX IF NOT EXISTS idx_superseded_tombstones_bank_scope "
        f"ON {schema}superseded_claim_tombstones (bank_id, scope_key)"
    )


def _noop() -> None:
    return None


def _oracle_upgrade() -> None:
    op.execute("ALTER TABLE memory_units ADD (superseded_by_id VARCHAR2(36), supersession_scope VARCHAR2(256))")


def upgrade() -> None:
    run_for_dialect(pg=_pg_upgrade, oracle=_oracle_upgrade)


def downgrade() -> None:
    run_for_dialect(pg=_noop, oracle=_noop)
