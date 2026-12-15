-- Person records by tier, for the write-time conflict check.
--
-- A new decision with no shared anchor or concept is compared with live
-- explicit_human records that share its words. This index lets that lookup
-- read only explicit_human records instead of the whole decisions table.
-- session follows the tier so the ticket and plan text checks, which read one
-- person's records in a few sessions, stay a keyed lookup too.
CREATE INDEX IF NOT EXISTS registry_decisions_tier ON registry_decisions (authority_tier, session, id);
