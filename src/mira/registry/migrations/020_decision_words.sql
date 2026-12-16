-- The words of each decision's title, summary and body, for the conflict check.
--
-- A new decision with no shared anchor or concept is compared with live
-- explicit_human records that share its words. Ranking reads this table by
-- word, so a check reads ids and counts, never every record's text.
-- registry_decision_word_rows says which version (updated_at) of a decision
-- the words were taken from; a row missing there, or at another version, is
-- indexed again before it is ranked.
CREATE TABLE IF NOT EXISTS registry_decision_words (
    decision_id TEXT NOT NULL,
    word TEXT NOT NULL,
    PRIMARY KEY (decision_id, word)
);
CREATE INDEX IF NOT EXISTS registry_decision_words_word ON registry_decision_words (word, decision_id);
CREATE TABLE IF NOT EXISTS registry_decision_word_rows (
    decision_id TEXT PRIMARY KEY,
    updated_at DOUBLE PRECISION NOT NULL
);
