-- How each possible conflict between two records ended, notes included. Ids only, no wording.
CREATE TABLE IF NOT EXISTS registry_conflict_screens (
    object_id TEXT NOT NULL,
    existing_id TEXT NOT NULL,
    action TEXT NOT NULL,
    step TEXT NOT NULL,
    screened_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (object_id, existing_id)
);
-- What a person answered to a conflict, so that it is never asked again. `id` is a digest
-- of the decision, `person` and the words that conflict with it. `person` is whose work it is
-- about: an answer covers no one else's. `relation` says when it is work nobody asked for.
-- `choice` is empty until answered.
CREATE TABLE IF NOT EXISTS registry_conflict_settlements (
    id TEXT PRIMARY KEY,
    existing_id TEXT NOT NULL,
    ticket TEXT NOT NULL,
    person TEXT NOT NULL,
    relation TEXT NOT NULL,
    choice TEXT NOT NULL,
    answered_by TEXT NOT NULL,
    answered_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS registry_conflict_settlements_existing
    ON registry_conflict_settlements (existing_id);
-- Each person's switch that lets their own work past the decision checks, and every use.
CREATE TABLE IF NOT EXISTS registry_check_overrides (
    person TEXT PRIMARY KEY,
    active BIGINT NOT NULL DEFAULT 0,
    source TEXT NOT NULL,
    set_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    expires_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS registry_check_override_uses (
    id TEXT PRIMARY KEY,
    person TEXT NOT NULL,
    gate TEXT NOT NULL,
    subject TEXT NOT NULL,
    used_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS registry_check_override_uses_person
    ON registry_check_override_uses (person, used_at);
-- Open conflicts from an earlier release were never screened. The background recheck does it.
UPDATE registry_decisions SET conflict_check = 'partial', conflict_check_reason = 'timeout'
WHERE status = 'recorded' AND (
    conflict_check = 'done'
    OR (conflict_check = 'partial' AND conflict_check_reason = 'candidate_limit')
) AND id IN (
    SELECT source_id FROM registry_relationships WHERE type = 'conflicts_with' AND status = 'active'
);
