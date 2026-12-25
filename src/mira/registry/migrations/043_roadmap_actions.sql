-- What the Roadmap's write actions need: an audit trail, the brief's send-back
-- note and new-system approval, and the file's own measure.

-- One row per change made in place. subject_id is an initiative, item or
-- milestone. person is who the change is recorded for, from the agent token's
-- verified owner claim; agent and session_id say which agent session made it.
CREATE TABLE IF NOT EXISTS roadmap_events (
    id TEXT PRIMARY KEY,
    roadmap_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    action TEXT NOT NULL,
    person TEXT NOT NULL,
    agent TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    via TEXT NOT NULL DEFAULT 'agent',
    reason TEXT NOT NULL DEFAULT '',
    decision_id TEXT NOT NULL DEFAULT '',
    before_json TEXT NOT NULL,
    after_json TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS roadmap_events_subject ON roadmap_events (subject_id);

-- status also takes 'sent_back': shown as no brief, with note.
ALTER TABLE roadmap_briefs ADD COLUMN note TEXT NOT NULL DEFAULT '';
ALTER TABLE roadmap_briefs ADD COLUMN system_approved_by TEXT NOT NULL DEFAULT '';
ALTER TABLE roadmap_briefs ADD COLUMN system_approved_at DOUBLE PRECISION NOT NULL DEFAULT 0;

-- The file's measure at the last load, so a reload keeps one set in place until
-- the file's own measure changes. '' = not recorded yet.
ALTER TABLE roadmap_initiatives ADD COLUMN file_measure_json TEXT NOT NULL DEFAULT '';

-- Who recorded a user test's result. The tester is the person part 7 names.
ALTER TABLE roadmap_user_tests ADD COLUMN recorded_by TEXT NOT NULL DEFAULT '';
