-- One row per workstation with a saved reserve or a headroom report.
-- reserve_percent is the share of its accounts the owner keeps for their own
-- use. report_json is the last good report from a check-in ('' when none), and
-- never holds a credential. read_at is the workstation's clock when it read the
-- numbers; received_at is this server's clock when the report arrived.
CREATE TABLE IF NOT EXISTS registry_workstation_pools (
    workstation_id TEXT PRIMARY KEY,
    reserve_percent INTEGER NOT NULL DEFAULT 50,
    report_json TEXT NOT NULL,
    read_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    received_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
