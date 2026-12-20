-- A verified machine may recover exactly one workstation in this registry.
-- Keep the binding across disconnects and rotations. Machine IDs and
-- one-time values are stored as digests.
CREATE TABLE IF NOT EXISTS registry_workstation_recovery_bindings (
    workstation_id TEXT PRIMARY KEY,
    machine_sha256 TEXT NOT NULL UNIQUE,
    credential_version BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS registry_workstation_recovery_challenges (
    challenge_sha256 TEXT PRIMARY KEY,
    workstation_id TEXT NOT NULL,
    principal_sha256 TEXT NOT NULL,
    credential_version BIGINT NOT NULL,
    expires_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS registry_workstation_recovery_challenges_box
    ON registry_workstation_recovery_challenges (workstation_id);
CREATE INDEX IF NOT EXISTS registry_workstation_recovery_challenges_expiry
    ON registry_workstation_recovery_challenges (expires_at);

CREATE TABLE IF NOT EXISTS registry_workstation_recovery_assertions (
    jti_sha256 TEXT PRIMARY KEY,
    expires_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS registry_workstation_recovery_assertions_expiry
    ON registry_workstation_recovery_assertions (expires_at);
