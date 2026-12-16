-- Idempotent decision writes (put_decision).
--
-- One row per claim written with a quote. The key covers the authenticated
-- writer, decision content, destination, attachments and source evidence.
-- A retry returns the stored record only when it is visible to the caller.
-- Older records have no key.
CREATE TABLE IF NOT EXISTS registry_write_keys (
    key_sha256 TEXT PRIMARY KEY,
    object_id TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
