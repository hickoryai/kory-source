-- What the operator's scope backfill (mira.registry.scope_backfill) decided about
-- each older shared decision: one row per preview run, decision and wording. Ids, codes and
-- a digest only, no wording. ``words`` is a digest of the decision's text as it was
-- sorted, and ``shown`` one of its public copy, which was classified: other words,
-- another revision or another public copy need a new sorting.
-- ``outcome`` is 'candidate' (a clear preference of ``owner``), 'product',
-- 'no_known_owner' or 'unclear', and ``reason`` a fixed code. ``state`` is empty until
-- a candidate is applied: 'applied', 'skipped_changed', 'refused' or 'undone'.
-- A preview's rows are deleted when it was applied, discarded or left for 30 days. Only
-- 'applied' ones stay, as the receipts that an undo needs. This changes no decision.
CREATE TABLE IF NOT EXISTS registry_scope_backfill (
    id TEXT PRIMARY KEY,
    corpus_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    decision_id TEXT NOT NULL,
    revision BIGINT NOT NULL DEFAULT 0,
    words TEXT NOT NULL,
    shown TEXT NOT NULL,
    outcome TEXT NOT NULL,
    reason TEXT NOT NULL,
    owner TEXT NOT NULL DEFAULT '',
    scope_before TEXT NOT NULL,
    confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
    model TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT '',
    applied_revision BIGINT NOT NULL DEFAULT 0,
    applied_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    undone_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    UNIQUE (run_id, decision_id, revision, words, shown)
);
-- Finds what was written since a moment, without reading every decision.
CREATE INDEX IF NOT EXISTS registry_decisions_updated ON registry_decisions (updated_at);
CREATE INDEX IF NOT EXISTS registry_scope_backfill_decision
    ON registry_scope_backfill (decision_id);
