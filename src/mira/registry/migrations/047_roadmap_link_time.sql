-- When a Roadmap item was linked to a ticket, in epoch seconds. A child ticket
-- created later is marked as added later. 0 = linked before this was recorded.
ALTER TABLE roadmap_work_links ADD COLUMN linked_at DOUBLE PRECISION NOT NULL DEFAULT 0;
