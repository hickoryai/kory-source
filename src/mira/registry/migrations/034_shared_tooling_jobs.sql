-- One update job per repository and version of the shared hooks and rules.
-- `version` is the digest of the originals that installed.json records as `source`.
-- `state` is needs_ticket, ticketed, current, not_installed or superseded. Once
-- ticketed, the linked ticket assignment holds the progress. `issue_id` is
-- chosen before the ticket is created, so a retry finds the same ticket.
-- `ticket_closed` is 1 once the ticket of an ended job is closed in Linear.
CREATE TABLE IF NOT EXISTS registry_shared_tooling_jobs (
    id TEXT PRIMARY KEY,
    repository TEXT NOT NULL,
    version TEXT NOT NULL,
    source_repository TEXT NOT NULL,
    state TEXT NOT NULL,
    issue_id TEXT NOT NULL,
    assignment_id TEXT NOT NULL DEFAULT '',
    checked_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    ticket_closed INTEGER NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    UNIQUE (repository, version)
);
CREATE INDEX IF NOT EXISTS registry_shared_tooling_job_assignment
    ON registry_shared_tooling_jobs (assignment_id);
