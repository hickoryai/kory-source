-- 1 when the workstation's owner has no dashboard account and recovery accepted
-- it as the verified machine's own account. 0 when recovery accepted a dashboard
-- account, which every binding from before this column did.
ALTER TABLE registry_workstation_recovery_bindings
    ADD COLUMN machine_owner BIGINT NOT NULL DEFAULT 0;
