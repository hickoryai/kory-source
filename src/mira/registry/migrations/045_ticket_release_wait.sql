-- A workstation that could not start a ticket is not offered it again until
-- retry_at. released_by is that workstation, and release_count is how many of
-- its launches of this ticket failed in a row.
ALTER TABLE registry_ticket_assignments ADD COLUMN released_by TEXT NOT NULL DEFAULT '';
ALTER TABLE registry_ticket_assignments ADD COLUMN release_count BIGINT NOT NULL DEFAULT 0;
ALTER TABLE registry_ticket_assignments ADD COLUMN retry_at DOUBLE PRECISION NOT NULL DEFAULT 0;
