-- What the background conflict recheck has done so far on unfinished checks.
-- Ids, hashes and times only: never decision wording.
--
-- One row per answered pair. `input_hash` is the digest of the exact messages
-- the judge read, so an edit to either record makes the row stop matching.
-- `relation` is none when the two are compatible. A conflict's quoted clauses
-- are on its conflicts_with link, written in the same transaction.
CREATE TABLE IF NOT EXISTS registry_conflict_verdicts (
    object_id TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    relation TEXT NOT NULL,
    judged_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (object_id, candidate_id)
);
-- One row per record whose last pass left a candidate unanswered.
CREATE TABLE IF NOT EXISTS registry_conflict_rechecks (
    object_id TEXT PRIMARY KEY,
    attempts BIGINT NOT NULL DEFAULT 0,
    retry_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
-- The recheck counts the last hour's judge calls before each new one.
CREATE INDEX IF NOT EXISTS registry_conflict_prompts_at ON registry_conflict_prompts (created_at);
