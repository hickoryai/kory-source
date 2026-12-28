-- A shared decision that would change another author's area, held while its
-- writer's agent compares it and the writer answers (mira.registry.challenges).
-- It is no decision: nothing else reads it, and it is deleted when it is
-- answered or when deadline_at passes. digest is the same for the same save sent
-- again, which gets the one question there is.
CREATE TABLE IF NOT EXISTS registry_challenges (
    id TEXT PRIMARY KEY,
    digest TEXT NOT NULL,
    principal TEXT NOT NULL,
    person TEXT NOT NULL,
    state TEXT NOT NULL,
    deadline_at DOUBLE PRECISION NOT NULL,
    payload TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS registry_challenges_digest ON registry_challenges (digest);
CREATE INDEX IF NOT EXISTS registry_challenges_deadline ON registry_challenges (deadline_at);
-- What an earlier author is told about a confirmed change: on the Decisions page
-- until seen_at is set, and once at the start of an agent session
-- (mira.registry.decision_notices). id is a digest of person, new_id and old_id.
CREATE TABLE IF NOT EXISTS registry_decision_notices (
    id TEXT PRIMARY KEY,
    person TEXT NOT NULL,
    new_id TEXT NOT NULL,
    old_id TEXT NOT NULL,
    relation TEXT NOT NULL,
    changed_by TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL,
    told_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    seen_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS registry_decision_notices_person ON registry_decision_notices (person);
-- Who owns the pages or the monitors of a repository, as its importer last sent
-- them: one JSON list of {path, person} per source and repository, so that a new
-- list replaces the last one whole (mira.registry.area_authors).
CREATE TABLE IF NOT EXISTS registry_area_owners (
    source TEXT NOT NULL,
    repo TEXT NOT NULL,
    owners TEXT NOT NULL,
    set_by TEXT NOT NULL,
    set_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (source, repo)
);
