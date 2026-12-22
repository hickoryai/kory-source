-- Private runtime settings. All readers and writers address row 1.
-- The service encrypts tokens before writing them. A NULL records a disable
-- without a wrapping secret and prevents reimport of a legacy key.
CREATE TABLE IF NOT EXISTS registry_jev_settings (
    id INTEGER PRIMARY KEY,
    encrypted_token TEXT,
    revision BIGINT NOT NULL
);
