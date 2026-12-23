-- Milliseconds from the end of a search's first read to its answer: the Jev
-- call plus the second read. NULL for conflict calls and for rows written
-- before this column.
ALTER TABLE registry_jev_calls ADD COLUMN after_first_ms DOUBLE PRECISION;
