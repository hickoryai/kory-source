-- Whose record a Personal one is. A record's scope is 'repo', 'org' or
-- 'personal'; only a Personal record names a scope_owner, as wording.identity
-- writes a person (trimmed, lower case), and only that person and the
-- dashboard's admins read it (mira.registry.access.personal_sql).
--
-- Every table has the column because one access rule reads all of them. No row
-- changes: every stored record keeps the scope it has. A constant default makes
-- each statement a catalog change on PostgreSQL, with no table rewrite.
--
-- The data step builds the two indexes of migration 046 again, on PostgreSQL and
-- SQLite only, because a search's count now also reads scope_owner.
ALTER TABLE registry_decisions ADD COLUMN scope_owner TEXT NOT NULL DEFAULT '';
ALTER TABLE registry_work ADD COLUMN scope_owner TEXT NOT NULL DEFAULT '';
ALTER TABLE registry_concepts ADD COLUMN scope_owner TEXT NOT NULL DEFAULT '';
ALTER TABLE registry_evidence ADD COLUMN scope_owner TEXT NOT NULL DEFAULT '';
ALTER TABLE registry_documents ADD COLUMN scope_owner TEXT NOT NULL DEFAULT '';
