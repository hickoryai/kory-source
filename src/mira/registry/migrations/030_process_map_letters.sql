-- A role may hold more than one RACI letter on a job (for example A and R).
-- `letters` holds every letter, strongest first (A, R, C, I). `letter` keeps
-- the strongest one, so an older release that reads the same database still
-- works. A row with empty `letters` was written before this column and reads
-- as `letter`, so no backfill is needed.
ALTER TABLE map_raci ADD COLUMN letters TEXT NOT NULL DEFAULT '';
