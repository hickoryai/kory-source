-- A session listed without a mailbox. When a caller already holds the most
-- session addresses it may, a request for a new server-issued address still
-- registers the session so it appears in the directory, under an id in the
-- server's reserved namespace that never receives messages. Such rows do not
-- count toward the address limit, reserve nothing, and are deleted a week
-- after they end. 0 for every existing row.
ALTER TABLE registry_agent_sessions ADD COLUMN listed_only BIGINT NOT NULL DEFAULT 0;
-- moved_to names the address a listed-only session moved to once a slot came
-- free. A retry with the old address (say, after a lost answer) re-registers
-- that address instead of allocating another, so one session is one live row.
ALTER TABLE registry_agent_sessions ADD COLUMN moved_to TEXT NOT NULL DEFAULT '';
