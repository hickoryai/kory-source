-- put_decision checks an explicit Linear or GitHub source by its URL.
-- Without this index each check scans every stored source revision.
CREATE INDEX IF NOT EXISTS registry_source_rev_url
    ON registry_source_revisions (source_url);
