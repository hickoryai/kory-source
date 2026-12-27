-- What sets Building and Shipped: pull requests as the webhook and merge reports
-- tell them, what each belongs to, the commits reported as released, and the
-- roadmap item a session names. Times are epoch seconds (0 = none). No state is
-- stored here: roadmap_state works it out from these facts.

-- One pull request. repo is owner/name in lower case. state: open, merged, closed,
-- or fork (from another repository: never counted). refs_at is the GitHub revision
-- its branch and body links were read from. confirmed: the webhook showed its head
-- is this repository. A merge report alone does not count.
CREATE TABLE IF NOT EXISTS roadmap_pull_requests (
    repo TEXT NOT NULL,
    pr_number BIGINT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'open',
    merge_sha TEXT NOT NULL DEFAULT '',
    merged_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    deployed_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    refs_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    confirmed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (repo, pr_number)
);

-- What a pull request belongs to: a work item (kind 'work', ref its id) or a
-- roadmap item (kind 'item', ref 'roadmap/item'). origin: branch, body, session.
-- A row may arrive before its pull request.
CREATE TABLE IF NOT EXISTS roadmap_pr_refs (
    repo TEXT NOT NULL,
    pr_number BIGINT NOT NULL,
    kind TEXT NOT NULL,
    ref TEXT NOT NULL,
    origin TEXT NOT NULL,
    PRIMARY KEY (repo, pr_number, kind, ref, origin)
);
CREATE INDEX IF NOT EXISTS roadmap_pr_refs_ref ON roadmap_pr_refs (kind, ref);

-- A commit reported as part of a production release.
CREATE TABLE IF NOT EXISTS roadmap_deploys (
    repo TEXT NOT NULL,
    sha TEXT NOT NULL,
    deployed_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (repo, sha)
);

-- What a session reported while another writer held the roadmap lock. The next
-- locked writer links it and removes the row.
CREATE TABLE IF NOT EXISTS roadmap_pending_links (
    id TEXT PRIMARY KEY,
    item TEXT NOT NULL,
    ticket TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr TEXT NOT NULL,
    linked_at DOUBLE PRECISION NOT NULL
);

ALTER TABLE registry_agent_sessions ADD COLUMN roadmap_item TEXT NOT NULL DEFAULT '';
