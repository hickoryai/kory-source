-- What a sort of older decisions found (mira.registry.scope_review). Ids, digests and
-- outcomes only: no decision wording. `kind` is `answer` while a run still sorts,
-- `preview` once an owner can read it on the Decisions page, and `pending` for a change
-- that its owner approved and no job has applied yet. Previews go when the last owner with
-- candidates has answered, and a pending row goes when it is applied.
CREATE TABLE IF NOT EXISTS registry_scope_backfill (
    run_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    decision_id TEXT NOT NULL,
    owner TEXT NOT NULL DEFAULT '',
    revision BIGINT NOT NULL DEFAULT 0,
    words TEXT NOT NULL DEFAULT '',
    shown TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    scope_before TEXT NOT NULL DEFAULT '',
    confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT '',
    approval TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, kind, decision_id)
);
CREATE INDEX IF NOT EXISTS registry_scope_backfill_owner ON registry_scope_backfill (owner, kind);
