-- Workstation directory, presence and remote start requests. Additive: three
-- new tables and two columns on registry_agent_sessions.
-- One row per registered workstation. The id is issued by the server; two
-- workstations with one display name are two rows. owner_claim is the person
-- the registering token named, as signed; owner is that person resolved for
-- display, and is resolved again against the current accounts when read.
-- secret_sha256 is the SHA-256 (hex) of the per-workstation secret, which is
-- returned once and never stored. association_key signs the short-lived
-- tokens a session presents to be grouped under this workstation.
-- connection_id names the one live stream connection ('' when none), and
-- last_seen_at is this server's clock at the last check-in.
CREATE TABLE IF NOT EXISTS registry_workstations (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    owner_claim TEXT NOT NULL DEFAULT '',
    owner_key TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '',
    secret_sha256 TEXT NOT NULL,
    association_key TEXT NOT NULL,
    client TEXT NOT NULL DEFAULT '',
    connection_id TEXT NOT NULL DEFAULT '',
    connected_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    last_seen_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    repositories_json TEXT NOT NULL,
    capacity_free BIGINT NOT NULL DEFAULT -1,
    capacity_total BIGINT NOT NULL DEFAULT -1,
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    registered_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS registry_workstations_owner
    ON registry_workstations (owner_key);
-- One row per remote start request. client_request_id is the requester's
-- idempotency key; requester_key is the SHA-256 (hex) of requester, the
-- fixed-size key the unique index uses. connection_id is the one workstation
-- connection the request is bound to. message holds the first message only
-- until the request finishes, and is then cleared; content_sha256 lets a
-- repeated request be recognized after that.
CREATE TABLE IF NOT EXISTS registry_workstation_starts (
    id TEXT PRIMARY KEY,
    client_request_id TEXT NOT NULL,
    requester TEXT NOT NULL,
    requester_key TEXT NOT NULL,
    workstation_id TEXT NOT NULL,
    connection_id TEXT NOT NULL,
    repository TEXT NOT NULL,
    message TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    code TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    claimed_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    finished_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    expires_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS registry_workstation_starts_client
    ON registry_workstation_starts (requester_key, client_request_id);
CREATE INDEX IF NOT EXISTS registry_workstation_starts_box
    ON registry_workstation_starts (workstation_id, status);
-- Append-only audit of remote starts: who asked, whose workstation, which
-- repository, what happened and the resulting session. Never the message.
CREATE TABLE IF NOT EXISTS registry_workstation_audit (
    id TEXT PRIMARY KEY,
    at DOUBLE PRECISION NOT NULL DEFAULT 0,
    event TEXT NOT NULL,
    request_id TEXT NOT NULL DEFAULT '',
    requester TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '',
    workstation_id TEXT NOT NULL DEFAULT '',
    workstation_name TEXT NOT NULL DEFAULT '',
    repository TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT '',
    code TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS registry_workstation_audit_at
    ON registry_workstation_audit (at);
-- The verified workstation a session registered under ('' for a session that
-- sent no association, which is every client before this migration), and the
-- start request that launched it ('' when none).
ALTER TABLE registry_agent_sessions ADD COLUMN workstation_id TEXT NOT NULL DEFAULT '';
ALTER TABLE registry_agent_sessions ADD COLUMN launch_request TEXT NOT NULL DEFAULT '';
