-- What each Jev call did and what it changed, for comparing Jev with the
-- code-only answer. These tables hold ids, counts, scores and timings only:
-- never decision wording, query text or a caller's name.
--
-- One row per call. `mode` is search or conflict; `outcome` is ok, timeout,
-- busy, error or skipped. `word_ids` and `jev_only_ids` are JSON id lists, and
-- `jev_only_scores` is the JSON score of each jev_only id, in the same order.
-- `reader` is a one-way hash that pairs a search with the same caller's reads.
CREATE TABLE IF NOT EXISTS registry_jev_calls (
    id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    outcome TEXT NOT NULL,
    latency_ms DOUBLE PRECISION NOT NULL DEFAULT 0,
    search_ms DOUBLE PRECISION NOT NULL DEFAULT 0,
    pool_size BIGINT NOT NULL DEFAULT 0,
    flagged BIGINT NOT NULL DEFAULT 0,
    promoted BIGINT NOT NULL DEFAULT 0,
    word_count BIGINT NOT NULL DEFAULT 0,
    word_ids TEXT NOT NULL DEFAULT '[]',
    jev_only_ids TEXT NOT NULL DEFAULT '[]',
    jev_only_scores TEXT NOT NULL DEFAULT '[]',
    reader TEXT NOT NULL DEFAULT '',
    object_id TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS registry_jev_calls_at ON registry_jev_calls (created_at);

-- One row per read by id while Jev is on.
CREATE TABLE IF NOT EXISTS registry_jev_reads (
    id TEXT PRIMARY KEY,
    reader TEXT NOT NULL,
    decision_ids TEXT NOT NULL DEFAULT '[]',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS registry_jev_reads_at ON registry_jev_reads (created_at);

-- One row per conflict judge turn that gave a verdict. `source` says how the
-- candidate was found: anchor, concept, word, org_rule or jev. `relation` is
-- the verdict, none when the two decisions are compatible.
CREATE TABLE IF NOT EXISTS registry_conflict_judgments (
    id TEXT PRIMARY KEY,
    object_id TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    source TEXT NOT NULL,
    relation TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS registry_conflict_judgments_at ON registry_conflict_judgments (created_at);
