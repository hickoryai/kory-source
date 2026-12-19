-- Assignments survive lost requests and worker restarts. A claim ID fences
-- reports from a previous seat after a confirmed release.
CREATE TABLE IF NOT EXISTS registry_ticket_assignments (
    id TEXT PRIMARY KEY,
    organization TEXT NOT NULL,
    repository TEXT NOT NULL,
    issue_id TEXT NOT NULL,
    ticket TEXT NOT NULL,
    ticket_url TEXT NOT NULL,
    status TEXT NOT NULL,
    workstation_id TEXT NOT NULL DEFAULT '',
    claim_id TEXT NOT NULL DEFAULT '',
    authorized_owner TEXT NOT NULL DEFAULT '',
    authorization_id TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    pr_number BIGINT NOT NULL DEFAULT 0,
    merge_sha TEXT NOT NULL DEFAULT '',
    report_sequence BIGINT NOT NULL DEFAULT 0,
    progress BIGINT NOT NULL DEFAULT 0,
    progress_state TEXT NOT NULL DEFAULT '',
    report_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    progress_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    wake_progress BIGINT NOT NULL DEFAULT -1,
    wake_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    stall_reason TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    UNIQUE (organization, repository, issue_id)
);
CREATE INDEX IF NOT EXISTS registry_ticket_assignment_queue
    ON registry_ticket_assignments (status, created_at, id);
CREATE INDEX IF NOT EXISTS registry_ticket_assignment_box
    ON registry_ticket_assignments (workstation_id, status);
CREATE INDEX IF NOT EXISTS registry_ticket_assignment_session
    ON registry_ticket_assignments (session_id);

CREATE TABLE IF NOT EXISTS registry_ticket_authorizations (
    workstation_id TEXT NOT NULL,
    repository TEXT NOT NULL,
    owner TEXT NOT NULL,
    id TEXT NOT NULL,
    PRIMARY KEY (workstation_id, repository)
);

CREATE TABLE IF NOT EXISTS registry_ticket_dispatch_switch (
    id INTEGER PRIMARY KEY,
    paused INTEGER NOT NULL
);
