"""Bring the warm tier's table into the alembic chain and stop it leaving orphans.

Revision ID: b8d2e4f6a1c3
Revises: a7c1d2e3f4b5
Create Date: 2026-12-17

``memory_unit_warm`` was created by the tiering job (``v6/memory_tiering.py``) with
``CREATE TABLE IF NOT EXISTS`` and no foreign key, so a unit deleted by retain re-ingest,
document delete or consolidation left its warm record behind (61 orphans on one install). This
revision creates the table when absent (same shape as the job's: the embedding column has the type
of ``memory_units.embedding``) and adds ``memory_unit_warm.unit_id -> memory_units.id ON DELETE
CASCADE`` as ``NOT VALID``: new deletes cascade, rows already orphaned are tolerated until
``tools/clean_warm_tier.py --apply`` has marked them (then ``VALIDATE CONSTRAINT`` can be run).

Idempotent: on an install that already has the table nothing is recreated. Downgrade drops only the
constraint, never the table (it may hold the only copy of a warm unit's vector).
"""

from collections.abc import Sequence

from alembic import context, op

from evolving_profile_api.alembic._dialect import run_for_dialect

revision: str = "b8d2e4f6a1c3"
down_revision: str | Sequence[str] | None = "a7c1d2e3f4b5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CONSTRAINT = "memory_unit_warm_unit_fk"


def _schema() -> str | None:
    return context.config.get_main_option("target_schema") or None


def _pg_upgrade() -> None:
    schema = _schema()
    prefix = f'"{schema}".' if schema else ""
    units = f"{prefix}memory_units"
    warm = f"{prefix}memory_unit_warm"
    op.execute(
        f"""
        DO $mig$
        DECLARE emb_type text;
        BEGIN
          SELECT format_type(atttypid, atttypmod) INTO emb_type
            FROM pg_attribute WHERE attrelid = '{units}'::regclass AND attname = 'embedding';
          EXECUTE format(
            'CREATE TABLE IF NOT EXISTS {warm} (
               unit_id uuid PRIMARY KEY,
               bank_id text NOT NULL,
               embedding %s,
               reason text NOT NULL,
               merged_into uuid,
               moved_at timestamptz NOT NULL DEFAULT now(),
               links_removed integer NOT NULL DEFAULT 0)', COALESCE(emb_type, 'vector(384)'));
          EXECUTE 'CREATE INDEX IF NOT EXISTS idx_memory_unit_warm_reason ON {warm}(reason)';
          IF NOT EXISTS (SELECT 1 FROM pg_constraint
                          WHERE conname = '{CONSTRAINT}' AND conrelid = '{warm}'::regclass) THEN
            EXECUTE 'ALTER TABLE {warm} ADD CONSTRAINT {CONSTRAINT}
                     FOREIGN KEY (unit_id) REFERENCES {units}(id) ON DELETE CASCADE NOT VALID';
          END IF;
        END
        $mig$
        """
    )


def _pg_downgrade() -> None:
    schema = _schema()
    prefix = f'"{schema}".' if schema else ""
    op.execute(f"ALTER TABLE IF EXISTS {prefix}memory_unit_warm DROP CONSTRAINT IF EXISTS {CONSTRAINT}")


def _noop() -> None:
    return None


def upgrade() -> None:
    run_for_dialect(pg=_pg_upgrade, oracle=_noop)


def downgrade() -> None:
    run_for_dialect(pg=_pg_downgrade, oracle=_noop)
