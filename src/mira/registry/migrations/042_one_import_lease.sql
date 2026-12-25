-- One import item is leased at a time. The claim's lock held that until the
-- claim got its own lock key; an index also holds it against a release that
-- still claims under the old key.

-- Any extra lease goes back to pending first. Running this again changes nothing.
UPDATE registry_import_work SET state = 'pending', lease_until = 0
WHERE state = 'leased' AND id <> (
    SELECT kept_id FROM (
        SELECT MIN(id) AS kept_id FROM registry_import_work WHERE state = 'leased'
    ) AS kept
);

CREATE UNIQUE INDEX IF NOT EXISTS registry_import_work_one_lease
    ON registry_import_work (state) WHERE state = 'leased';
