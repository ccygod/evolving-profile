-- Evolving Profile 6.2.3 migration: scoped supersession & tombstone reflux prevention
-- Idempotent and safe to run multiple times on existing Postgres installations.

ALTER TABLE IF EXISTS public.memory_units
  ADD COLUMN IF NOT EXISTS superseded_by_id UUID,
  ADD COLUMN IF NOT EXISTS supersession_scope TEXT;

ALTER TABLE IF EXISTS public.invalidated_memory_units
  ADD COLUMN IF NOT EXISTS superseded_by_id UUID,
  ADD COLUMN IF NOT EXISTS supersession_scope TEXT;

CREATE TABLE IF NOT EXISTS public.superseded_claim_tombstones (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  bank_id TEXT NOT NULL,
  old_memory_id UUID,
  superseded_by_id UUID,
  scope_key TEXT NOT NULL,
  old_claim_text TEXT NOT NULL,
  reason TEXT,
  effective_from TIMESTAMPTZ NOT NULL DEFAULT now(),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_superseded_tombstones_bank_scope
  ON public.superseded_claim_tombstones (bank_id, scope_key);
