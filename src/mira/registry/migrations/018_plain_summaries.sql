-- A retry checkpoint for one wording hash at one prompt version. No text is stored.
CREATE TABLE IF NOT EXISTS registry_plain_summary_attempts (
    decision_id TEXT NOT NULL,
    text_sha256 TEXT NOT NULL,
    prompt_version BIGINT NOT NULL,
    attempts BIGINT NOT NULL,
    last_error_code TEXT NOT NULL,
    last_at DOUBLE PRECISION NOT NULL,
    run_id TEXT NOT NULL,
    PRIMARY KEY (decision_id, text_sha256, prompt_version)
);
CREATE INDEX IF NOT EXISTS registry_plain_summary_attempts_run
    ON registry_plain_summary_attempts (run_id);
