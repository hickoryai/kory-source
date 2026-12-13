-- Who may read a decision's original wording, and its plain-language text.
--
-- plain_title and plain_summary say what the decision is in plain words, for
-- everyone who can read the record. They start empty; a later job writes them.
--
-- wording_source says whose words the stored title, summary and body are:
--   hand_typed     a person typed them; only that person (typed_by) reads them
--   prompt_answer  a person picked an offered option in answer to a bot's question
--   bot_steering   an LLM wrote them
-- An empty value means not classified yet and reads as hand_typed. The registry
-- jobs (mira.registry.wording) classify existing rows in short committed
-- batches after startup, so this file only adds the columns.
ALTER TABLE registry_decisions ADD COLUMN plain_title TEXT NOT NULL DEFAULT '';
ALTER TABLE registry_decisions ADD COLUMN plain_summary TEXT NOT NULL DEFAULT '';
ALTER TABLE registry_decisions ADD COLUMN wording_source TEXT NOT NULL DEFAULT '';
ALTER TABLE registry_decisions ADD COLUMN typed_by TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS registry_decisions_wording ON registry_decisions (wording_source, id);
