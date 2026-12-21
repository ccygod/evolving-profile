"""Side table for a second dense recall arm (EmbeddingGemma vectors next to the E5 ones).

Revision ID: c9e3f5a7b2d4
Revises: b8d2e4f6a1c3
Create Date: 2026-12-21

The second dense arm (``engine/search/dense_v2.py``, switch ``EVOLVING_PROFILE_API_RECALL_DENSE_V2``)
adds candidates from a stronger multilingual embedding model to fusion without touching the E5
column every similarity threshold was tuned on. Its vectors live in their own table so that
``memory_units`` keeps its shape, the warm tier keeps working unchanged, and turning the arm off
(or downgrading) loses nothing but the side table.

``text_sha`` records which text the vector was made from, so the sync loop re-embeds a unit whose
text changed (consolidation rewrites observations). Rows cascade away with their unit.
Idempotent; downgrade drops the side table (its vectors can always be rebuilt from the text).
"""

from collections.abc import Sequence

from alembic import context, op

from evolving_profile_api.alembic._dialect import run_for_dialect

revision: str = "c9e3f5a7b2d4"
down_revision: str | Sequence[str] | None = "b8d2e4f6a1c3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "memory_unit_dense_v2"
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
          embedding vector(768) NOT NULL,
          updated_at timestamptz NOT NULL DEFAULT now())
        """
    )
    op.execute(f"CREATE INDEX IF NOT EXISTS idx_{TABLE}_bank_type ON {p}{TABLE}(bank_id, fact_type)")
    # One partial HNSW index per fact type, like the E5 arm's (idx_mu_emb_*): the arm asks each fact
    # type for its own top N, and the pooled connections carry hnsw.iterative_scan so a filtered
    # scan keeps going until the LIMIT is met. Without them the arm is an exact scan (~150-280 ms
    # per fact type at 67k rows).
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
