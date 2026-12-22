-- Private runtime settings. All readers and writers address row 1.
-- A NULL token keeps the revision and prevents reimport of a legacy key.
CREATE TABLE IF NOT EXISTS registry_jev_settings (
    id INTEGER PRIMARY KEY,
    token TEXT,
    revision BIGINT NOT NULL
);
