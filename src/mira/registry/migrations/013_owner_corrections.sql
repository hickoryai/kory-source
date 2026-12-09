-- Owner corrections: one row per judged pair of a later owner record and an
-- earlier record, at the decision revision of each. A rerun skips a pair it
-- already judged at the same revisions, so the judge runs once per pair edit.
-- ``outcome`` is what the pass did or, in preview mode, would do:
-- 'none' (no contradiction), 'superseded', 'conflict' (a person reviews it),
-- or 'below_threshold'. Rows are never deleted.
CREATE TABLE IF NOT EXISTS registry_owner_corrections (
    id TEXT PRIMARY KEY,
    corpus_id TEXT NOT NULL,
    run_id TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL,
    new_id TEXT NOT NULL,
    new_revision BIGINT NOT NULL DEFAULT 0,
    old_id TEXT NOT NULL,
    old_revision BIGINT NOT NULL DEFAULT 0,
    relation TEXT NOT NULL DEFAULT '',
    new_clause TEXT NOT NULL DEFAULT '',
    existing_clause TEXT NOT NULL DEFAULT '',
    confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    UNIQUE (new_id, old_id, new_revision, old_revision, mode)
);
CREATE INDEX IF NOT EXISTS registry_owner_corrections_run ON registry_owner_corrections (run_id);
-- The pass pages one source system of one corpus by id.
CREATE INDEX IF NOT EXISTS registry_objects_corpus_source ON registry_objects (corpus_id, source_system, id);
-- Earlier records from the same ticket are correction candidates.
CREATE INDEX IF NOT EXISTS registry_objects_ticket ON registry_objects (ticket, corpus_id, id);
