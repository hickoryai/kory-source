-- Why a decision's write-time conflict check did not finish.
--
-- conflict_check_reason is set together with conflict_check. It is empty when
-- the check finished, and otherwise one of capacity_exhausted, disabled,
-- timeout, no_model_available, judge_error, unreadable_answer or
-- candidate_limit. The background conflict recheck reads it to pick which
-- unfinished checks to run again. Rows saved before this column read as empty.
ALTER TABLE registry_decisions ADD COLUMN conflict_check_reason TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS registry_decisions_conflict_check ON registry_decisions (conflict_check, created_at, id);
