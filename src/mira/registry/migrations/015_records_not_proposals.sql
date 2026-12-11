-- Records, not proposals. A decision is a record of what happened, with its
-- provenance (author_kind, authority_tier and the source quote). Nothing is
-- proposed and nothing awaits approval.
--
-- Authorship and tier stay as they were, so provenance stays truthful. The old
-- code set approved without a person in several paths (merged_pr auto-approval,
-- review-learning rules, non-claim imports, source restores), so approved alone
-- does not mean a person stands behind a row. Approved claim rows are marked
-- here; the registry's settle_approved_tiers job gives the explicit_human tier
-- only to those a person approved through the registry (an approved lifecycle
-- event whose actor is a person), then clears the mark.
-- Then live rows, proposed or approved, become recorded.
UPDATE registry_objects SET status_reason = 'approved_before_records' WHERE status = 'approved' AND kind IN ('decision', 'rule', 'constraint', 'requirement');
UPDATE registry_objects SET status = 'recorded' WHERE status IN ('proposed', 'approved');
-- An agent-authored marker on a status reason described the old proposal state.
UPDATE registry_objects SET status_reason = '' WHERE status = 'recorded' AND status_reason = 'agent_authored';
-- Rows the former 14-day expiry rejected stay as they are here. No person
-- rejected them: the registry's recover_expired job gives each the state it
-- would have had without the expiry, with its own lifecycle version.
-- A row a person rejected stays out of the live set, as retired, reason kept.
UPDATE registry_objects SET status = 'retired', status_reason = 'conflicts_with_existing' WHERE status = 'rejected' AND status_reason = 'conflicts_with_approved';
UPDATE registry_objects SET status = 'retired' WHERE status = 'rejected' AND status_reason <> 'expired';
-- The agent tier is named for what it is, an agent's own record.
UPDATE registry_objects SET authority_tier = 'agent_authored' WHERE authority_tier = 'bot_proposal';
-- Links have no pending state. A conflict finding is active until a person
-- answers it. An ancestry link that waited for approval leaves the operative
-- graph here, marked; the registry's settle_waiting_links job then applies it
-- when the older record is an agent's, or records an open conflict finding
-- when it is a person's, so an agent never silently replaces a person's record.
UPDATE registry_relationships SET status = 'active' WHERE status = 'proposed' AND type = 'conflicts_with';
UPDATE registry_relationships SET status = 'withdrawn', relation = 'awaiting_person' WHERE status = 'proposed' AND type IN ('supersedes', 'corrects');
-- AGENTS.md rule identities remember the status a removed rule had.
UPDATE registry_agent_rule_identities SET prior_status = 'recorded' WHERE prior_status IN ('proposed', 'approved');
