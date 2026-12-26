-- What a server needs to match decision words in its own memory
-- (mira.registry.search_postings).
--
-- registry_search_copies: one row for each copy of the word index a server
-- published. The rest is for PostgreSQL only, so this migration's data step
-- creates it:
--
-- registry_search_changes: which decisions' index rows each transaction changed.
-- Statement triggers on registry_search_words write it. The registry jobs delete
-- rows after a day.
-- registry_search_memory: one row. pruned is the highest transaction deleted from
-- the table above, and generation changes when the word index is truncated.
--
-- The step also sets search_memory_enabled to 1 in registry_split_state. Set it to
-- 0 to match in the database again, with no release. SQLite and MySQL always do.
CREATE TABLE IF NOT EXISTS registry_search_copies (
    id TEXT PRIMARY KEY,
    made_at DOUBLE PRECISION NOT NULL
);
