CREATE TABLE IF NOT EXISTS registry_pair_comparisons (
    access_key TEXT NOT NULL,
    first_id TEXT NOT NULL,
    first_revision TEXT NOT NULL,
    second_id TEXT NOT NULL,
    second_revision TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    verdict TEXT NOT NULL,
    reason TEXT NOT NULL,
    model TEXT NOT NULL,
    compared_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (access_key, first_id, first_revision, second_id, second_revision)
);
