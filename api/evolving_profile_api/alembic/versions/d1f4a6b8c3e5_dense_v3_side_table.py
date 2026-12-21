"""Side table for a third dense recall arm (Qwen3-Embedding vectors, 1024 dims).

Revision ID: d1f4a6b8c3e5
Revises: c9e3f5a7b2d4
Create Date: 2026-12-21

Same shape and rules as ``memory_unit_dense_v2`` (see that revision): vectors live beside
``memory_units`` so turning the arm off or downgrading loses nothing but this table, ``text_sha``
lets the sync loop re-embed a unit whose text changed, rows cascade away with their unit. Only the
vector width differs (Qwen3-Embedding-0.6B gives 1024). Idempotent; downgrade drops the table.

The HNSW indexes are created here with ``IF NOT EXISTS``; on a database that already holds many hot
units, build them by hand first with ``CREATE INDEX CONCURRENTLY`` (one statement per session) so
the migration finds them and does not lock the table.
"""

from collections.abc import Sequence

from alembic import context, op

from evolving_profile_api.alembic._dialect import run_for_dialect

revision: str = "d1f4a6b8c3e5"
down_revision: str | Sequence[str] | None = "c9e3f5a7b2d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "memory_unit_dense_v3"
FACT_TYPES = ("world", "experience", "observation")


def _prefix() -> str:
    schema = context.config.get_main_option("target_schema") or None
    return f'"{schema}".' if schema else ""


def _pg_upgrade() -> None:
    p = _prefix()
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {p}{TABLE} (
          unit_id uuid PRIMARY KEY REFERENCES {p}memory_units(id) ON DELETE CASCADE,
          bank_id text NOT NULL,
          fact_type text NOT NULL,
          model text NOT NULL,
          text_sha text NOT NULL,
          embedding vector(1024) NOT NULL,
          updated_at timestamptz NOT NULL DEFAULT now())
        """
    )
    op.execute(f"CREATE INDEX IF NOT EXISTS idx_{TABLE}_bank_type ON {p}{TABLE}(bank_id, fact_type)")
    for ft in FACT_TYPES:
        op.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{TABLE}_emb_{ft} ON {p}{TABLE} "
            f"USING hnsw (embedding vector_cosine_ops) WHERE fact_type = '{ft}'"
        )


def _pg_downgrade() -> None:
    op.execute(f"DROP TABLE IF EXISTS {_prefix()}{TABLE}")


def _noop() -> None:
    return None


def upgrade() -> None:
    run_for_dialect(pg=_pg_upgrade, oracle=_noop)


def downgrade() -> None:
    run_for_dialect(pg=_pg_downgrade, oracle=_noop)
