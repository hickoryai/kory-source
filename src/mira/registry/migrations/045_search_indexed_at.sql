-- Which version of a decision the word index holds, on the decision's own row.
--
-- search_indexed_at equals updated_at when the index rows are current, so a
-- search finds a stale one without joining registry_search_docs. -1 = not
-- recorded yet: the registry jobs fill it in short committed batches after
-- startup, and searches use the join until that is done.
--
-- The two indexes that read it are built in this migration's data step, on
-- PostgreSQL and SQLite only. MySQL keeps the join.
ALTER TABLE registry_decisions ADD COLUMN search_indexed_at DOUBLE PRECISION NOT NULL DEFAULT -1;
