-- RACI lines, references, work placement and the import audit trail for the
-- process map. variant_id '' is the standard; a variant row overrides the
-- standard for one role, and letter '-' means the role has no line there.
CREATE TABLE IF NOT EXISTS map_raci (
    id TEXT PRIMARY KEY,
    map_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    letter TEXT NOT NULL,
    variant_id TEXT NOT NULL DEFAULT '',
    corpus_id TEXT NOT NULL DEFAULT '',
    UNIQUE (node_id, role_id, variant_id)
);
CREATE INDEX IF NOT EXISTS map_raci_map ON map_raci (map_id, node_id);

CREATE TABLE IF NOT EXISTS map_refs (
    id TEXT PRIMARY KEY,
    map_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    ref_kind TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    sort_order BIGINT NOT NULL DEFAULT 0,
    corpus_id TEXT NOT NULL DEFAULT '',
    UNIQUE (node_id, ref_kind, title)
);
CREATE INDEX IF NOT EXISTS map_refs_map ON map_refs (map_id, node_id);

-- One row per work item per map. state: placed, suggested or none.
CREATE TABLE IF NOT EXISTS map_work_links (
    id TEXT PRIMARY KEY,
    map_id TEXT NOT NULL,
    node_id TEXT NOT NULL DEFAULT '',
    work_id TEXT NOT NULL,
    state TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    corpus_id TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    UNIQUE (map_id, work_id)
);
CREATE INDEX IF NOT EXISTS map_work_links_node ON map_work_links (map_id, node_id, state);
CREATE INDEX IF NOT EXISTS map_work_links_work ON map_work_links (work_id);

CREATE TABLE IF NOT EXISTS map_imports (
    id TEXT PRIMARY KEY,
    map_id TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    file_sha256 TEXT NOT NULL DEFAULT '',
    counts TEXT NOT NULL DEFAULT '{}',
    corpus_id TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS map_imports_map ON map_imports (map_id, created_at);
