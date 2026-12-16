-- Idempotent decision writes (put_decision).
--
-- One row per claim written with a quote: the SHA-256 of its kind, session,
-- source and quote, and the record it created. A retry of the same write (a
-- client that timed out and called again) finds the key and gets that record
-- back instead of storing a duplicate. Records written before this table
-- existed have no key; they stay as they are.
CREATE TABLE IF NOT EXISTS registry_write_keys (
    key_sha256 TEXT PRIMARY KEY,
    object_id TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
