-- Decisions, work, concepts, verification evidence and mirrored documents each
-- get their own table with only the columns that kind uses. Decision ids are
-- dec_ ids; a work item's id is its ticket key in lower case. Concepts, evidence
-- and documents use cpt_, evd_ and doc_ ids.
--
-- This file only creates the tables, so startup does not wait on the data. The
-- registry jobs (mira.registry.split) then copy every registry_objects row into
-- its table under its new id in short committed batches, outside the migration
-- lock, move every table that names an object to the new ids, and record each
-- old id in registry_id_aliases. registry_objects itself is left as it was:
-- nothing is deleted.

-- Decisions: the live set, branch and session realization, ticket and corpus reads.
CREATE TABLE IF NOT EXISTS registry_decisions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT 'repo',
    repo TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'recorded',
    status_reason TEXT NOT NULL DEFAULT '',
    confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
    author_kind TEXT NOT NULL DEFAULT 'agent',
    author TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    decided_by TEXT NOT NULL DEFAULT '',
    decided_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    authority_tier TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    source_system TEXT NOT NULL DEFAULT '',
    source_id TEXT NOT NULL DEFAULT '',
    source_version BIGINT NOT NULL DEFAULT 0,
    sync_status TEXT NOT NULL DEFAULT '',
    synced_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    source_created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    source_updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    source_archived_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    source_refs TEXT NOT NULL DEFAULT '',
    corpus_id TEXT NOT NULL DEFAULT '',
    policy_version TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    restored_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    ticket TEXT NOT NULL DEFAULT '',
    session TEXT NOT NULL DEFAULT '',
    branch TEXT NOT NULL DEFAULT '',
    pr TEXT NOT NULL DEFAULT '',
    merge_commit TEXT NOT NULL DEFAULT '',
    basis TEXT NOT NULL DEFAULT 'statement',
    rationale TEXT NOT NULL DEFAULT '',
    alternatives TEXT NOT NULL DEFAULT '',
    realization TEXT NOT NULL DEFAULT 'stated',
    conflict_check TEXT NOT NULL DEFAULT 'none',
    decision_revision BIGINT NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS registry_decisions_source ON registry_decisions (source_system, source_id) WHERE source_system <> '';
CREATE INDEX IF NOT EXISTS registry_decisions_corpus ON registry_decisions (corpus_id, source_system, id);
CREATE INDEX IF NOT EXISTS registry_decisions_status ON registry_decisions (status, repo);
CREATE INDEX IF NOT EXISTS registry_decisions_branch ON registry_decisions (repo, branch);
CREATE INDEX IF NOT EXISTS registry_decisions_session ON registry_decisions (session);
CREATE INDEX IF NOT EXISTS registry_decisions_ticket ON registry_decisions (ticket, corpus_id, id);
-- Work, keyed by ticket: the Work page filters by status, owner and update time.
CREATE TABLE IF NOT EXISTS registry_work (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT 'repo',
    repo TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'recorded',
    status_reason TEXT NOT NULL DEFAULT '',
    confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
    author_kind TEXT NOT NULL DEFAULT 'agent',
    author TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    decided_by TEXT NOT NULL DEFAULT '',
    decided_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    authority_tier TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    source_system TEXT NOT NULL DEFAULT '',
    source_id TEXT NOT NULL DEFAULT '',
    source_version BIGINT NOT NULL DEFAULT 0,
    sync_status TEXT NOT NULL DEFAULT '',
    synced_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    source_created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    source_updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    source_archived_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    source_refs TEXT NOT NULL DEFAULT '',
    corpus_id TEXT NOT NULL DEFAULT '',
    policy_version TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    restored_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    ticket TEXT NOT NULL DEFAULT '',
    goal TEXT NOT NULL DEFAULT '',
    work_scope TEXT NOT NULL DEFAULT '',
    plan TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '',
    delivery_state TEXT NOT NULL DEFAULT '',
    status_name TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 0,
    priority_label TEXT NOT NULL DEFAULT '',
    due_date TEXT NOT NULL DEFAULT '',
    session TEXT NOT NULL DEFAULT '',
    branch TEXT NOT NULL DEFAULT '',
    merge_commit TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS registry_work_source ON registry_work (source_system, source_id) WHERE source_system <> '';
CREATE INDEX IF NOT EXISTS registry_work_corpus ON registry_work (corpus_id, source_system, id);
CREATE INDEX IF NOT EXISTS registry_work_updated ON registry_work (updated_at);
CREATE INDEX IF NOT EXISTS registry_work_owner ON registry_work (owner);
CREATE INDEX IF NOT EXISTS registry_work_session ON registry_work (session);
-- Concepts group decisions by name; reviews and search read them.
CREATE TABLE IF NOT EXISTS registry_concepts (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT 'repo',
    repo TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'recorded',
    status_reason TEXT NOT NULL DEFAULT '',
    confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
    author_kind TEXT NOT NULL DEFAULT 'agent',
    author TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    decided_by TEXT NOT NULL DEFAULT '',
    decided_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    authority_tier TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    source_system TEXT NOT NULL DEFAULT '',
    source_id TEXT NOT NULL DEFAULT '',
    source_version BIGINT NOT NULL DEFAULT 0,
    sync_status TEXT NOT NULL DEFAULT '',
    synced_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    source_created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    source_updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    source_archived_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    source_refs TEXT NOT NULL DEFAULT '',
    corpus_id TEXT NOT NULL DEFAULT '',
    policy_version TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    restored_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS registry_concepts_source ON registry_concepts (source_system, source_id) WHERE source_system <> '';
CREATE INDEX IF NOT EXISTS registry_concepts_corpus ON registry_concepts (corpus_id, source_system, id);
-- Verification evidence: a result at a revision for one or more decisions.
CREATE TABLE IF NOT EXISTS registry_evidence (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT 'repo',
    repo TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'recorded',
    status_reason TEXT NOT NULL DEFAULT '',
    confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
    author_kind TEXT NOT NULL DEFAULT 'agent',
    author TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    decided_by TEXT NOT NULL DEFAULT '',
    decided_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    authority_tier TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    source_system TEXT NOT NULL DEFAULT '',
    source_id TEXT NOT NULL DEFAULT '',
    source_version BIGINT NOT NULL DEFAULT 0,
    sync_status TEXT NOT NULL DEFAULT '',
    synced_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    source_created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    source_updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    source_archived_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    source_refs TEXT NOT NULL DEFAULT '',
    corpus_id TEXT NOT NULL DEFAULT '',
    policy_version TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    restored_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    ticket TEXT NOT NULL DEFAULT '',
    session TEXT NOT NULL DEFAULT '',
    tested_revision TEXT NOT NULL DEFAULT '',
    method TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '',
    artifact_url TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS registry_evidence_source ON registry_evidence (source_system, source_id) WHERE source_system <> '';
CREATE INDEX IF NOT EXISTS registry_evidence_corpus ON registry_evidence (corpus_id, source_system, id);
CREATE INDEX IF NOT EXISTS registry_evidence_session ON registry_evidence (session);
-- Mirrored source documents, linked to their work.
CREATE TABLE IF NOT EXISTS registry_documents (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT 'repo',
    repo TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'recorded',
    status_reason TEXT NOT NULL DEFAULT '',
    confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
    author_kind TEXT NOT NULL DEFAULT 'agent',
    author TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    decided_by TEXT NOT NULL DEFAULT '',
    decided_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    authority_tier TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    source_system TEXT NOT NULL DEFAULT '',
    source_id TEXT NOT NULL DEFAULT '',
    source_version BIGINT NOT NULL DEFAULT 0,
    sync_status TEXT NOT NULL DEFAULT '',
    synced_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    source_created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    source_updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    source_archived_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    source_refs TEXT NOT NULL DEFAULT '',
    corpus_id TEXT NOT NULL DEFAULT '',
    policy_version TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    restored_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS registry_documents_source ON registry_documents (source_system, source_id) WHERE source_system <> '';
CREATE INDEX IF NOT EXISTS registry_documents_corpus ON registry_documents (corpus_id, source_system, id);
-- Every id a record had before: a reg_ id from before the split, or a ticket key
-- the work had before its ticket moved. Reads resolve an old id through here.
CREATE TABLE IF NOT EXISTS registry_id_aliases (
    old_id TEXT PRIMARY KEY,
    new_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS registry_id_aliases_new ON registry_id_aliases (new_id);
-- The batched copy's progress: when its first complete pass committed, and how
-- many aliases its last reference pass covered.
CREATE TABLE IF NOT EXISTS registry_split_state (
    name TEXT PRIMARY KEY,
    value DOUBLE PRECISION NOT NULL DEFAULT 0
);
-- A mirrored comment names the record it sits on. parent_source_id stays, so a
-- comment that arrives before its parent still attaches when the parent does.
ALTER TABLE registry_comments ADD COLUMN parent_id TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS registry_comments_parent_id ON registry_comments (parent_id);
