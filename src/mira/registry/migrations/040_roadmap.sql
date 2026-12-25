-- The Roadmap: company initiatives and the dated work under them, the facts each
-- state is worked out from, and weekly and daily snapshots. A roadmap arrives as
-- loaded data; nothing here holds organization names. Calendar days are ISO
-- 'YYYY-MM-DD' text ('' = none). Times are epoch seconds (0 = none). Persons are
-- dashboard usernames. No state or verdict is stored outside a snapshot.

-- One per company product. It rolls: it has a first day and no last one.
CREATE TABLE IF NOT EXISTS roadmap_roadmaps (
    id TEXT PRIMARY KEY,
    roadmap_key TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL DEFAULT '',
    starts_on TEXT NOT NULL DEFAULT '',
    timezone TEXT NOT NULL DEFAULT 'UTC',
    people_json TEXT NOT NULL,
    leader TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

-- Initiatives nest. parent_id '' is a company initiative; its owner is the
-- sponsor. An empty measure_name means no measure.
CREATE TABLE IF NOT EXISTS roadmap_initiatives (
    id TEXT PRIMARY KEY,
    roadmap_id TEXT NOT NULL,
    parent_id TEXT NOT NULL DEFAULT '',
    initiative_key TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    goal TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '',
    file_owner TEXT NOT NULL DEFAULT '',
    starts_on TEXT NOT NULL DEFAULT '',
    ends_on TEXT NOT NULL DEFAULT '',
    measure_name TEXT NOT NULL DEFAULT '',
    measure_unit TEXT NOT NULL DEFAULT '',
    measure_start DOUBLE PRECISION NOT NULL DEFAULT 0,
    measure_target DOUBLE PRECISION NOT NULL DEFAULT 0,
    measure_source TEXT NOT NULL DEFAULT '',
    sort_order BIGINT NOT NULL DEFAULT 0,
    -- 1 = the file no longer lists it: kept for its history, off the plan.
    dropped BIGINT NOT NULL DEFAULT 0,
    UNIQUE (roadmap_id, initiative_key)
);

CREATE TABLE IF NOT EXISTS roadmap_measure_values (
    id TEXT PRIMARY KEY,
    initiative_id TEXT NOT NULL,
    measured_on TEXT NOT NULL,
    measured_value DOUBLE PRECISION NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT '',
    recorded_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    origin TEXT NOT NULL DEFAULT 'file',
    UNIQUE (initiative_id, measured_on)
);

-- subject_id is an initiative or an item.
CREATE TABLE IF NOT EXISTS roadmap_owner_history (
    id TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL,
    previous_owner TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '',
    changed_by TEXT NOT NULL DEFAULT '',
    changed_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS roadmap_owner_history_subject ON roadmap_owner_history (subject_id);

CREATE TABLE IF NOT EXISTS roadmap_milestones (
    id TEXT PRIMARY KEY,
    roadmap_id TEXT NOT NULL,
    milestone_key TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    due_on TEXT NOT NULL DEFAULT '',
    file_on TEXT NOT NULL DEFAULT '',
    proposed BIGINT NOT NULL DEFAULT 0,
    journey_json TEXT NOT NULL,
    decision_question TEXT NOT NULL DEFAULT '',
    decision_owner TEXT NOT NULL DEFAULT '',
    decision_result TEXT NOT NULL DEFAULT '',
    decided_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    sort_order BIGINT NOT NULL DEFAULT 0,
    -- 1 = the file no longer lists it: kept for its history, off the plan.
    dropped BIGINT NOT NULL DEFAULT 0,
    UNIQUE (roadmap_id, milestone_key)
);

-- A checkpoint or a deliverable. plan_on is the first date and never changes;
-- due_on is the current one; file_on and file_owner are what the last load said,
-- so a reload changes due_on or owner only when the file itself changed. An empty owner is the
-- initiative's owner.
CREATE TABLE IF NOT EXISTS roadmap_items (
    id TEXT PRIMARY KEY,
    roadmap_id TEXT NOT NULL,
    initiative_id TEXT NOT NULL,
    item_key TEXT NOT NULL,
    item_kind TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    exit_sentence TEXT NOT NULL DEFAULT '',
    milestone_key TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '',
    file_owner TEXT NOT NULL DEFAULT '',
    plan_on TEXT NOT NULL,
    due_on TEXT NOT NULL,
    file_on TEXT NOT NULL,
    proposed BIGINT NOT NULL DEFAULT 0,
    shipped_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    sort_order BIGINT NOT NULL DEFAULT 0,
    -- 1 = the file no longer lists it: kept for its history, off the plan.
    dropped BIGINT NOT NULL DEFAULT 0,
    UNIQUE (roadmap_id, item_key)
);
CREATE INDEX IF NOT EXISTS roadmap_items_initiative ON roadmap_items (initiative_id);

-- subject_id is an item or a milestone.
CREATE TABLE IF NOT EXISTS roadmap_date_moves (
    id TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL,
    from_on TEXT NOT NULL,
    to_on TEXT NOT NULL,
    moved_by TEXT NOT NULL DEFAULT '',
    moved_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS roadmap_date_moves_subject ON roadmap_date_moves (subject_id);

-- source gives a result to target (link_work's "blocks" direction). The two may
-- be in different roadmaps.
CREATE TABLE IF NOT EXISTS roadmap_needs (
    id TEXT PRIMARY KEY,
    source_item_id TEXT NOT NULL,
    target_item_id TEXT NOT NULL,
    result TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL DEFAULT 'file',
    UNIQUE (source_item_id, target_item_id)
);
CREATE INDEX IF NOT EXISTS roadmap_needs_target ON roadmap_needs (target_item_id);

-- A link from an initiative or an item to a Map job, by map key and job id, so it
-- survives a reload of the map.
CREATE TABLE IF NOT EXISTS roadmap_map_links (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    map_key TEXT NOT NULL,
    job_ext_id TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'file',
    UNIQUE (owner_id, map_key, job_ext_id)
);

-- A load manages only its own rows (origin 'file').
-- A link from an item to registry work, by ticket key. The work may arrive later.
CREATE TABLE IF NOT EXISTS roadmap_work_links (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'file',
    UNIQUE (item_id, work_id)
);

-- status: waiting (sent for approval), new_system (proposes something new) or
-- approved. No row means no brief.
CREATE TABLE IF NOT EXISTS roadmap_briefs (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,
    result TEXT NOT NULL DEFAULT '',
    journey TEXT NOT NULL DEFAULT '',
    proof_check TEXT NOT NULL DEFAULT '',
    proof_level TEXT NOT NULL DEFAULT '',
    outcome_check TEXT NOT NULL DEFAULT '',
    builds_on TEXT NOT NULL DEFAULT '',
    lives_at TEXT NOT NULL DEFAULT '',
    look TEXT NOT NULL DEFAULT '',
    proposes TEXT NOT NULL DEFAULT '',
    drafted_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    approved_by TEXT NOT NULL DEFAULT '',
    approved_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

-- One proof that staff use an item. met = the usage passed the brief's level.
CREATE TABLE IF NOT EXISTS roadmap_proofs (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    seen_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    used_by TEXT NOT NULL DEFAULT '',
    met BIGINT NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS roadmap_proofs_item ON roadmap_proofs (item_id);

CREATE TABLE IF NOT EXISTS roadmap_user_tests (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    tester TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    tested_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS roadmap_user_tests_item ON roadmap_user_tests (item_id);

-- Written content of work packet parts 1 (conversations), 2 (requirements) and
-- 5 (agent setup). The other parts come from the brief, state, tests and proof.
CREATE TABLE IF NOT EXISTS roadmap_packet_parts (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    part BIGINT NOT NULL,
    content_json TEXT NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    UNIQUE (item_id, part)
);

-- A date conflict written by a person, shown until until_on or until it ships.
CREATE TABLE IF NOT EXISTS roadmap_conflict_notes (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL UNIQUE,
    note TEXT NOT NULL DEFAULT '',
    until_on TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL DEFAULT 'file'
);

-- State counts, verdicts and item states of one day or one ISO week (as_of is its
-- Monday). "What changed since" compares with these.
CREATE TABLE IF NOT EXISTS roadmap_snapshots (
    id TEXT PRIMARY KEY,
    roadmap_id TEXT NOT NULL,
    period TEXT NOT NULL,
    as_of TEXT NOT NULL,
    data_json TEXT NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    UNIQUE (roadmap_id, period, as_of)
);

CREATE TABLE IF NOT EXISTS roadmap_imports (
    id TEXT PRIMARY KEY,
    roadmap_id TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    file_sha256 TEXT NOT NULL DEFAULT '',
    counts TEXT NOT NULL DEFAULT '{}',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
