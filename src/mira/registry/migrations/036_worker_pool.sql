-- One row per shared job a workstation took from the pool: a review, or a
-- dispatched ticket. A job counts against its workstation's room until the
-- workstation's next account reading. started_at is this server's clock.
CREATE TABLE IF NOT EXISTS registry_pool_starts (
    job TEXT PRIMARY KEY,
    workstation_id TEXT NOT NULL,
    started_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS registry_pool_starts_workstation
    ON registry_pool_starts (workstation_id, started_at);
-- A review a workstation gave back because none of its accounts had room. That
-- workstation is not chosen for the review again until it has a newer reading.
CREATE TABLE IF NOT EXISTS registry_pool_handbacks (
    job TEXT NOT NULL,
    workstation_id TEXT NOT NULL,
    handed_back_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (job, workstation_id)
);
-- The GitHub login an administrator saved for a dashboard account. It keeps a
-- pull request's review off its author's own workstation.
CREATE TABLE IF NOT EXISTS registry_github_logins (
    person TEXT PRIMARY KEY,
    github_login TEXT NOT NULL,
    set_by TEXT NOT NULL DEFAULT '',
    set_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
-- When the ticket's session was confirmed. Until the workstation's next
-- check-in, its reported free checkouts do not count that session.
ALTER TABLE registry_ticket_assignments ADD COLUMN started_at DOUBLE PRECISION NOT NULL DEFAULT 0;
