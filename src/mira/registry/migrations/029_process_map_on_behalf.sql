-- The person who told an agent to place a ticket, kept next to the agent's own
-- identity in map_work_links.actor. Empty when a person placed it themselves.
ALTER TABLE map_work_links ADD COLUMN on_behalf_of TEXT NOT NULL DEFAULT '';
