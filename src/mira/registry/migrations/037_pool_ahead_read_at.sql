-- The latest workstation time (read_at) this server has saved for the row. A
-- report still well ahead of the server's clock and not past this time is an old
-- one sent again. Rows from before this column hold 0, and their read_at counts.
ALTER TABLE registry_workstation_pools
    ADD COLUMN ahead_read_at DOUBLE PRECISION NOT NULL DEFAULT 0;
