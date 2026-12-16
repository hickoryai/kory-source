-- The word index for decision word searches (mira.registry.search_words).
--
-- One row per decision and word. original says where the word is in the
-- stored wording (2 title, 1 summary or body, 0 absent); plain says the same
-- for the plain-language title and summary. A search reads the words that
-- start with each query stem from the word index instead of scanning every
-- decision's text.
--
-- registry_search_docs records the decision's updated_at when it was indexed,
-- so the registry jobs find rows nothing reindexed. This file only creates
-- the tables; the registry jobs fill them in short committed batches after
-- startup, and searches scan as before until the first full pass completes.
CREATE TABLE IF NOT EXISTS registry_search_words (
    object_id TEXT NOT NULL,
    word TEXT NOT NULL,
    original BIGINT NOT NULL DEFAULT 0,
    plain BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (object_id, word)
);
CREATE INDEX IF NOT EXISTS registry_search_words_word ON registry_search_words (word, object_id);
CREATE TABLE IF NOT EXISTS registry_search_docs (
    object_id TEXT PRIMARY KEY,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
