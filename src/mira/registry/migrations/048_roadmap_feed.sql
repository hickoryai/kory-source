-- Proof of use and measured values sent through the API, and the level a brief
-- sets for proof to count.

-- A JSON list of the brands the roadmap's file names. '' = none listed.
ALTER TABLE roadmap_roadmaps ADD COLUMN brands_json TEXT NOT NULL DEFAULT '';

-- A week passes when proof_brands brands each reach proof_uses uses. 0 = not set.
ALTER TABLE roadmap_briefs ADD COLUMN proof_brands BIGINT NOT NULL DEFAULT 0;
ALTER TABLE roadmap_briefs ADD COLUMN proof_uses BIGINT NOT NULL DEFAULT 0;

-- A weekly record: used_by is the brand, seen_at the time it arrived, week_on its
-- Monday. Whether the week passes is worked out on read, so met stays 0.
-- week_on '' = a record of one day that states its own met.
ALTER TABLE roadmap_proofs ADD COLUMN week_on TEXT NOT NULL DEFAULT '';
ALTER TABLE roadmap_proofs ADD COLUMN uses BIGINT NOT NULL DEFAULT 0;
ALTER TABLE roadmap_proofs ADD COLUMN sender TEXT NOT NULL DEFAULT '';
ALTER TABLE roadmap_proofs ADD COLUMN sender_owner TEXT NOT NULL DEFAULT '';

-- The time a sent value was measured. 0 = a value from a file.
ALTER TABLE roadmap_measure_values ADD COLUMN measured_at DOUBLE PRECISION NOT NULL DEFAULT 0;
ALTER TABLE roadmap_measure_values ADD COLUMN sender TEXT NOT NULL DEFAULT '';
ALTER TABLE roadmap_measure_values ADD COLUMN sender_owner TEXT NOT NULL DEFAULT '';

-- One row for each batch stored, so a retry is not applied a second time.
CREATE TABLE IF NOT EXISTS roadmap_feed_receipts (
    id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
