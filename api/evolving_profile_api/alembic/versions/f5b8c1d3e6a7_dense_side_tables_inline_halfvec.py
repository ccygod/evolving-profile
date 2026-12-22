"""Keep the extra dense arms' vectors at half precision inside the row, without vector indexes.

Revision ID: f5b8c1d3e6a7
Revises: e2a5b7c9d4f6
Create Date: 2026-12-21

The side tables held full-precision vectors out of line plus one HNSW index per fact type, and all of
it had to stay in the database cache to be fast. Half precision, stored in the row, lets one
sequential pass compute every distance, so the search becomes exact and the indexes go away.

``ALTER COLUMN TYPE`` resets the column's storage mode, so the storage change comes after it and
``CLUSTER`` then rewrites the rows with the vectors inline, grouped by fact type. The tables are
locked for the length of the rewrite. Vectors are derived data: the sync loop can rebuild them.
"""

from collections.abc import Sequence

from alembic import context, op

from evolving_profile_api.alembic._dialect import run_for_dialect

revision: str = "f5b8c1d3e6a7"
down_revision: str | Sequence[str] | None = "e2a5b7c9d4f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = (("memory_unit_dense_v2", 768), ("memory_unit_dense_v3", 1024))
FACT_TYPES = ("world", "experience", "observation")


def _prefix() -> str:
    schema = context.config.get_main_option("target_schema") or None
    return f'"{schema}".' if schema else ""


def _pg_upgrade() -> None:
    p = _prefix()
    for table, dims in TABLES:
        for ft in FACT_TYPES:
            op.execute(f"DROP INDEX IF EXISTS {p}idx_{table}_emb_{ft}")
        op.execute(
            f"ALTER TABLE {p}{table} ALTER COLUMN embedding TYPE halfvec({dims}) USING embedding::halfvec({dims})"
        )
        op.execute(f"ALTER TABLE {p}{table} ALTER COLUMN embedding SET STORAGE PLAIN")
        # Without this a row above 2 kB would push its short text columns out of line instead.
        op.execute(f"ALTER TABLE {p}{table} SET (toast_tuple_target = 8160)")
        op.execute(f"CLUSTER {p}{table} USING idx_{table}_bank_type")
        op.execute(f"ALTER TABLE {p}{table} SET WITHOUT CLUSTER")
        op.execute(f"ANALYZE {p}{table}")


def _pg_downgrade() -> None:
    p = _prefix()
    for table, dims in TABLES:
        op.execute(f"ALTER TABLE {p}{table} RESET (toast_tuple_target)")
        op.execute(
            f"ALTER TABLE {p}{table} ALTER COLUMN embedding TYPE vector({dims}) USING embedding::vector({dims})"
        )
        for ft in FACT_TYPES:
            op.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{table}_emb_{ft} ON {p}{table} "
                f"USING hnsw (embedding vector_cosine_ops) WHERE fact_type = '{ft}'"
            )


def _noop() -> None:
    return None


def upgrade() -> None:
    run_for_dialect(pg=_pg_upgrade, oracle=_noop)


def downgrade() -> None:
    run_for_dialect(pg=_pg_downgrade, oracle=_noop)
