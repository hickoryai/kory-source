-- Planning fields a source tracker keeps on a ticket, mirrored onto its imported
-- work record and read-only there: the priority number and label (Linear: 0 no
-- priority, 1 urgent .. 4 low), the due date as an ISO date, and the exact
-- workflow status name (such as "In Review") beside the coarse delivery_state.
ALTER TABLE registry_objects ADD COLUMN priority INTEGER NOT NULL DEFAULT 0;
ALTER TABLE registry_objects ADD COLUMN priority_label TEXT NOT NULL DEFAULT '';
ALTER TABLE registry_objects ADD COLUMN due_date TEXT NOT NULL DEFAULT '';
ALTER TABLE registry_objects ADD COLUMN status_name TEXT NOT NULL DEFAULT '';
