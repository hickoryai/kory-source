-- What a reload of a roadmap file needs to leave in-place changes alone.

-- The file's own "proposed" flag at the last load, so a mark cleared in place
-- stays cleared until the file's flag changes. -1 = loaded before this column:
-- a load may then clear a mark but never set one.
ALTER TABLE roadmap_items ADD COLUMN file_proposed BIGINT NOT NULL DEFAULT -1;
ALTER TABLE roadmap_milestones ADD COLUMN file_proposed BIGINT NOT NULL DEFAULT -1;

-- When a load changes a milestone's question, the answer to the old one is moved
-- out of decision_result to here, with its question. It moves back if a load
-- brings that question back. '' in decided_result = nothing set aside.
ALTER TABLE roadmap_milestones ADD COLUMN decided_question TEXT NOT NULL DEFAULT '';
ALTER TABLE roadmap_milestones ADD COLUMN decided_result TEXT NOT NULL DEFAULT '';
