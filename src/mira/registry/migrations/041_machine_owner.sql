-- 1 when the workstation's owner has no dashboard account and recovery accepted
-- it as the verified machine's own account. 0 when recovery accepted a dashboard
-- account, which every binding from before this column did.
ALTER TABLE registry_workstation_recovery_bindings
    ADD COLUMN machine_owner BIGINT NOT NULL DEFAULT 0;
-- Dashboard accounts removed since this table was added, by casefolded username.
-- None of them is accepted as a machine's own account.
CREATE TABLE IF NOT EXISTS registry_removed_accounts (
    person TEXT PRIMARY KEY,
    removed_at DOUBLE PRECISION NOT NULL
);
