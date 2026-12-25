-- What a reload of a roadmap file needs to leave in-place changes alone.

-- The file's own "proposed" flag at the last load, so a mark cleared in place
-- stays cleared until the file's flag changes. -1 = loaded before this column:
-- a load may then clear a mark but never set one.
ALTER TABLE roadmap_items ADD COLUMN file_proposed BIGINT NOT NULL DEFAULT -1;
ALTER TABLE roadmap_milestones ADD COLUMN file_proposed BIGINT NOT NULL DEFAULT -1;

-- The question a stored decision_result answers, kept once a load changes the
-- question; the result counts only while the two match. '' = the current
-- question. Whatever records a result sets this to the question it answers.
ALTER TABLE roadmap_milestones ADD COLUMN decided_question TEXT NOT NULL DEFAULT '';
