-- A caller may save a key before its first registration, so that a retry after
-- a lost reply finds the same workstation. The key itself is never stored:
-- key_sha256 digests the owner and the key. closed_at is set when the
-- workstation first connects or is recovered; 0 means neither has happened.
CREATE TABLE IF NOT EXISTS registry_workstation_registration_keys (
    key_sha256 TEXT PRIMARY KEY,
    owner_key TEXT NOT NULL,
    workstation_id TEXT NOT NULL,
    salt TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL,
    closed_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS registry_workstation_registration_keys_box
    ON registry_workstation_registration_keys (workstation_id);
