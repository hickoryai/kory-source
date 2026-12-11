-- Agent discovery and messaging. Additive: five new tables.
-- One row per session address. A re-registration of the same address keeps the
-- row, raises epoch and replaces lease_sha256, so an older connection is fenced.
-- principal is the registering token's kind, sub and owner claim as signed; it
-- decides who holds the address. principal_key is its SHA-256 (hex), the
-- fixed-size key indexes use: a signed sub has no length limit.
-- server_issued marks an address the server generated (prefix s-, which
-- callers cannot claim); only those rows are deleted by retention. owner is the person resolved for policy and
-- display, and is resolved again against the current accounts when read.
CREATE TABLE IF NOT EXISTS registry_agent_sessions (
    id TEXT PRIMARY KEY,
    principal TEXT NOT NULL,
    principal_key TEXT NOT NULL,
    sub TEXT NOT NULL,
    actor_kind TEXT NOT NULL,
    owner TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    client TEXT NOT NULL DEFAULT '',
    workstation TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    task TEXT NOT NULL DEFAULT '',
    ticket TEXT NOT NULL DEFAULT '',
    pr TEXT NOT NULL DEFAULT '',
    parent_session TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'live',
    epoch BIGINT NOT NULL DEFAULT 0,
    lease_sha256 TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    registered_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    renewed_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    expires_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    ended_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    server_issued BIGINT NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS registry_agent_sessions_live
    ON registry_agent_sessions (status, expires_at);
CREATE INDEX IF NOT EXISTS registry_agent_sessions_principal
    ON registry_agent_sessions (principal_key);
-- The addressed inbox. client_message_id is the sender's idempotency key and
-- is never empty (the server id stands in when the sender gives none).
-- sender_principal is the sending token's kind, sub, owner and session claims
-- as signed; status, history and idempotency keys are scoped to it.
-- sender_key is its SHA-256 (hex), the fixed-size key the indexes use.
CREATE TABLE IF NOT EXISTS registry_agent_messages (
    id TEXT PRIMARY KEY,
    client_message_id TEXT NOT NULL,
    recipient_session TEXT NOT NULL,
    recipient_owner TEXT NOT NULL DEFAULT '',
    sender_principal TEXT NOT NULL,
    sender_key TEXT NOT NULL,
    sender_kind TEXT NOT NULL,
    sender_sub TEXT NOT NULL,
    sender_owner TEXT NOT NULL DEFAULT '',
    sender_model TEXT NOT NULL DEFAULT '',
    sender_session TEXT NOT NULL DEFAULT '',
    sender_client TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    status_reason TEXT NOT NULL DEFAULT '',
    attempts BIGINT NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    last_delivered_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    acked_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    expires_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS registry_agent_messages_client
    ON registry_agent_messages (sender_key, client_message_id);
CREATE INDEX IF NOT EXISTS registry_agent_messages_inbox
    ON registry_agent_messages (recipient_session, status);
-- A person's communication preferences. A missing row means team access on
-- and no grants; an explicit off is a row with allow_team = 0.
CREATE TABLE IF NOT EXISTS registry_agent_comm_prefs (
    person TEXT PRIMARY KEY,
    allow_team BIGINT NOT NULL DEFAULT 1,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS registry_agent_comm_grants (
    person TEXT NOT NULL,
    grantee TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (person, grantee)
);
-- The organization override. One row (id = 1); a missing row means off.
-- It never edits the personal tables above.
CREATE TABLE IF NOT EXISTS registry_agent_comm_org (
    id BIGINT PRIMARY KEY,
    allow_all BIGINT NOT NULL DEFAULT 0,
    updated_by TEXT NOT NULL DEFAULT '',
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
