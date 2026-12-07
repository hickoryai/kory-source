-- follow_source reads the records one source revision cites, once per stored revision.
-- Without this index each read scans every evidence row.
CREATE INDEX IF NOT EXISTS registry_decision_evidence_rev
    ON registry_decision_evidence (evidence_id);
