-- The process map: what a company does, as processes, activities and jobs, who
-- answers for each job, and which roles and brand variations a map has. A map
-- arrives as imported data; nothing here holds organization names.
CREATE TABLE IF NOT EXISTS map_maps (
    id TEXT PRIMARY KEY,
    map_key TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'business',
    system_name TEXT NOT NULL DEFAULT '',
    corpus_id TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

-- A process, an activity or a job. ext_id is the row id in the import file: the
-- job id, or a name path for a process or an activity.
CREATE TABLE IF NOT EXISTS map_nodes (
    id TEXT PRIMARY KEY,
    map_id TEXT NOT NULL,
    parent_id TEXT NOT NULL DEFAULT '',
    node_kind TEXT NOT NULL,
    ext_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    sort_order BIGINT NOT NULL DEFAULT 0,
    group_name TEXT NOT NULL DEFAULT '',
    group_note TEXT NOT NULL DEFAULT '',
    group_order BIGINT NOT NULL DEFAULT 0,
    said_by TEXT NOT NULL DEFAULT 'person',
    confirmed_by TEXT NOT NULL DEFAULT '',
    confirmed_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    system_state TEXT NOT NULL DEFAULT '',
    system_name TEXT NOT NULL DEFAULT '',
    corpus_id TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    UNIQUE (map_id, node_kind, ext_id)
);
CREATE INDEX IF NOT EXISTS map_nodes_tree ON map_nodes (map_id, parent_id, sort_order);

CREATE TABLE IF NOT EXISTS map_roles (
    id TEXT PRIMARY KEY,
    map_id TEXT NOT NULL,
    name TEXT NOT NULL,
    group_name TEXT NOT NULL DEFAULT '',
    people BIGINT NOT NULL DEFAULT 0,
    sort_order BIGINT NOT NULL DEFAULT 0,
    corpus_id TEXT NOT NULL DEFAULT '',
    UNIQUE (map_id, name)
);

-- A named variation of a map, for example a brand. The slot a later release can
-- use to scope sign-in.
CREATE TABLE IF NOT EXISTS map_variants (
    id TEXT PRIMARY KEY,
    map_id TEXT NOT NULL,
    name TEXT NOT NULL,
    sort_order BIGINT NOT NULL DEFAULT 0,
    corpus_id TEXT NOT NULL DEFAULT '',
    UNIQUE (map_id, name)
);
