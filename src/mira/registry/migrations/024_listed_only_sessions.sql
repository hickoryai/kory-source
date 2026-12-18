-- A session listed without a mailbox. When a caller already holds the most
-- session addresses it may, a request for a new server-issued address still
-- registers the session so it appears in the directory, under an id in the
-- server's reserved namespace that never receives messages. Such rows do not
-- count toward the address limit, reserve nothing, and are deleted a week
-- after they end. 0 for every existing row.
ALTER TABLE registry_agent_sessions ADD COLUMN listed_only BIGINT NOT NULL DEFAULT 0;
