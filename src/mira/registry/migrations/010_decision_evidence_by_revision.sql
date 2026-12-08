-- follow_source reads the records one source revision cites, once per stored revision.
-- Without this index each read scans every evidence row.
CREATE INDEX IF NOT EXISTS registry_decision_evidence_rev
    ON registry_decision_evidence (evidence_id);
-- The comments of one pull request, to find the ones its listing no longer returns.
CREATE INDEX IF NOT EXISTS registry_source_rev_parent
    ON registry_source_revisions (source_system, parent_source_id);
