# Decision provenance, authority, and corpus access (HAI-12825)

The registry keeps the original evidence behind each decision, who said it,
who ran or directed the agent that said it, who approved it, and who copied
and interpreted it. This page is the contract. The import commands are in
[decision-history-import.md](decision-history-import.md).

## Tables (migration `001_provenance`)

Migrations live in `src/mira/registry/migrations/NNN_name.sql`, apply once in
order, and are recorded in `registry_schema_migrations` with their SHA-256.
They are additive. A ledger row the code does not know, or an edited released
file, stops startup. Concurrent startups serialize (SQLite `BEGIN IMMEDIATE`,
PostgreSQL advisory lock).

| Table | Holds |
|---|---|
| `registry_source_revisions` | One immutable row per (source system, type, id, observation SHA-256). The observation hash covers the text plus base/head/commit SHA, source version, labels (account) and availability, so a new PR head with an unchanged body is a new revision; an identical replay is not. `content_sha256` is the text hash quotes validate against. |
| `registry_decision_evidence` | Exact quote and offsets into a revision, with role (statement, directive, approval, correction, realization, support) and stated/inferred. Quotes are validated against the stored text. |
| `registry_attributions` | One row per role per evidence: original labels, normalized values, per-field state (`stated` / `inferred` / `unknown`) with evidence pointer. |
| `registry_decision_versions` | Append-only claim versions: scope, basis, approval status and evidence, realization, authority tier and policy version. |
| `registry_relationship_evidence` | One record per relationship submission, with its stance and clauses. |
| `registry_anchor_evidence` | Historical anchors: repository, observed commit, path, symbol, lines or Markdown heading, resolution status. Never overwritten when code moves. |
| `registry_import_runs` | Importer/extractor identity and version, frozen scope, checkpoint, coverage and error manifests with hashes. |
| `registry_corpus_policy`, `registry_corpus_members` | Audit copies of the deployment policy. Not authoritative. |

`registry_objects`, `registry_relationships`, `registry_comments` and
`registry_anchors` gain `corpus_id` (and objects `policy_version`,
`authority_tier`, `decision_revision`). The current projection is one table
per kind of record (`registry_decisions`, `registry_work`, `registry_concepts`,
`registry_evidence`, `registry_documents`, from migration `016`);
`registry_id_aliases` maps each record's earlier `reg_` id to its id now.

## Attribution roles

`decision_author`, `source_account`, `invoking_actor`, `director`, `reviewer`,
`approver`, `importer`, `extractor`. Each row keeps `original_identity`,
`original_provider`, `original_bot`, `original_model`, `original_client`,
`original_environment` verbatim, and `normalized_identity`, `provider_family`,
`model_family`, `model_version`, `client_interface`, `execution_environment`
only where `attribution-normalize/1` has a mapping.

Rules:

- Unknown stays unknown: `NULL` with a reason in `field_states`, never `''`.
- A bot display name or account never yields a model, a version, or a human
  invoker. `Claude Code` names no single client interface.
- A GitHub account of type `User` is a person's account; the text it posted
  may be agent-authored, so authorship from the account alone is `inferred`.
- `Co-Authored-By:`, `Model:`, `Client:`, `Environment:`, `Session:`, `Run:`,
  `Invoked-By:`, `Directed-By:` and "Generated with" lines are self-reported
  statements by the text. They are `stated` (the source says so), not verified.
- Two more opening markers name an agent author: `🤖 Bot note:` and the relay
  stamp `Kory Code provenance: agent-authored, not human-approved.`
  Text that carries either is agent-authored whichever account posted it, so it
  is `agent_authored`. A person quoting such a line inside their own text is
  still the author of that text.
- An imported ticket, document or mirrored comment takes its author the same
  way: its own markers first, then its posting account. One a person wrote is
  theirs. One an agent wrote, or one with no person's account behind it, is an
  agent's record (tier `agent_authored`). The importer is never the author.
- Git author and committer are source accounts with `actor_kind` unknown.
- Importer and extractor identities are their own roles and never fill source
  model fields.

The labels in the ticket (`claude`, `opus`, `5.5`, `cli`, `dev-workstation`,
`zclaes@hickory.ai`, `automated-review`) are examples, not asserted
attributions.

## Authority policy `authority/1` (ratified 2026-11-05)

1. `explicit_human`: a person's attributable statement, or a person's
   confirmation naming the decision.
2. `human_directed_agent`: agent author with source-backed bounded human
   direction.
3. `agent_authored`: autonomous suggestions, automated reviews, summaries,
   and unknown authors. (The old name `bot_proposal` is still accepted on
   input for one release.)
4. `inference`: code-derived or similarity. Never confirmation or supersession.

- Every decision is a record of what happened, with its provenance. Statuses
  are `recorded` (live), `superseded` and `retired`. There is no proposed,
  pending or expired state, and records do not expire with age. The old names
  `proposed` and `approved` are read as `recorded`, and `rejected` as
  `retired`, on input for one release.
- Confirm (`POST /api/registry/objects/{id}/confirm`, admins only) moves an
  agent's record to the person confirming it: `author_kind` `human`, tier
  `explicit_human`. Nothing else changes.
- A merge is realization only. It never makes an agent's record a person's.
  (See `test_clean_merge_records_realization...`.)
- A PR approval review is approval of that PR revision, not of decisions in it.
- A `supersedes` or `corrects` link is active when it is written, and the
  older record and its evidence stay visible. A person may supersede any
  record. An agent's record never supersedes a person's decision: unless the
  owner's verified words authorise it, the attempt writes an active
  `conflicts_with` link for a person to answer instead.
- Confidence is evidence certainty (high/medium/low/unknown with reasons),
  not authority, and does not decay with age.
- Every lifecycle change to a claim (confirm, retire, a conflict answer,
  supersession, expiry recovery, push/PR realization) appends a
  `registry_lifecycle_event` source revision and a new decision version citing
  it, plus an `approver` (a person's confirmation or supersession choice) or
  `reviewer` attribution for a person. A supersedes/corrects edge a person
  chose records relationship evidence whose `approving_evidence_id` is that
  event. The per-kind record tables stay
  the mutable current projection.
- A source revision is refused, whole, to a caller who may not read a Personal
  decision linked to it, also when a shared decision cites it. See
  `docs/decision-scope.md`.
- Legacy rows keep their status; `evidence_for` returns a legacy projection
  that marks quote, invoker and approval evidence unknown.

### Relation-specific cycles

- `supersedes` and `corrects` are directed ancestry (newer -> older). Their
  union must be a DAG. Active edges count; rejected, withdrawn and
  kept-existing edges are audit-only. Reactivating one re-validates.
  Validation and write are serialized (advisory lock / `BEGIN IMMEDIATE`), so
  concurrent inverse inserts admit exactly one.
- `compatible_with` and `conflicts_with` are symmetric. `Registry.relate`
  merges a B->A submission into an existing A->B pair; each submission keeps
  its own `registry_relationship_evidence` record. A self-pair is refused as
  meaningless input.
- `constrains`, `derived_from`, `relates`, and the narrows/widens conflict
  classifications are cross-links. Mixed cycles are valid; traversal uses
  visited sets.

## Corpus access boundary

Imported history (GitHub repositories and every Linear team in the manifest,
private teams included) is one corpus with one explicitly approved audience.
Engineering role, dashboard admin, `kory.source`, `kind=human`, or a model
header grant nothing.

`REGISTRY_CORPUS_ACCESS_POLICY` (deployment-owned JSON):

```json
{
  "schema": "kory-source-corpus-policy/1",
  "corpus_id": "hickory-complete-history",
  "policy_version": "2026-11-05.1",
  "enabled": true,
  "approval": {
    "reference": "<data-owner approval URL>",
    "approved_by": "<namespaced id>",
    "approved_at": "2026-11-05T00:00:00Z",
    "expires_at": "2027-02-01T00:00:00Z"
  },
  "repositories": [{"id": "<GitHub node id>", "full_name": "hickoryai/kory-source"}],
  "linear_teams": [{"id": "<Linear team id>", "key": "HAI"}],
  "readers": [{"namespace": "registry-jwt", "id": "<user UUID>", "approval_reference": "..."}],
  "import_operators": [{"namespace": "operator", "id": "<job identity>"}],
  "legacy_reviewer_sources": []
}
```

- Missing, invalid, disabled or expired policy denies all protected imports and
  reads. Wildcards are refused; every repository and team is enumerated.
- Reader namespaces: `registry-jwt` (verified JWT `sub`; the gateway signs the
  resolved owner UUID there) and `dashboard-account` (numeric account id).
  Display names and usernames are never keys.
- `readers_all_dashboard_accounts` (optional, default `false`): when `true`,
  every account with a valid dashboard session reads the corpus, whether or not
  `readers` lists its id. Listed `dashboard-account` readers keep working either
  way. It changes nothing for `registry-jwt` readers, import operators or the
  PR reviewer, and an account's admin flag still grants nothing by itself.
  Anyone the deployment lets sign in to the dashboard then sees every imported
  ticket and decision, so set it only where that audience is approved.
- `github_write_access_repository` (optional, one of `repositories`): see
  [GitHub write access](#github-write-access).
- One call needs no membership: a recovered shared machine's own account may read
  [review status](review-pipeline.md#see-where-a-review-stands) for a repository
  in the manifest. It reads nothing in the corpus.
- The policy is read per request: removing a member denies their next call even
  with an unexpired token.
- Every service read and mutation takes an `access` context. Without
  membership a protected object is `NotFound` with the same message as an
  absent one; counts, concepts, anchors, chains, relationships, queues and sync
  status exclude it.
- Unclassified imported rows (an imported source with no `corpus_id`) are denied
  to everyone, readers included, until `ProvenanceStore.classify_legacy` assigns
  manifest teams. `mira_learned_rule` mirrors and direct registry objects keep
  their prior visibility.
- The PR reviewer (prompt block, `search_decisions`, contradiction findings,
  uncited advisories) reads with no corpus context. Linear ticket mirrors reach
  an uncited advisory only if `legacy_reviewer_sources` lists `linear`.
- The write-time conflict judge compares claims the caller can read.

### GitHub write access

Anyone who can write to any repository in the policy's `repositories` reads the
corpus, once the gateway names their GitHub account. The optional
`"github_write_access_repository": "example/service"` narrows this to that one
repository. It must match exactly one entry; any other value makes the policy
invalid, and so does listing that repository twice.
Kory Source can check only a repository where the GitHub App is installed.

The gateway names the caller's GitHub account in its RS256 token:

| Claim | Type | Meaning |
|-------|------|---------|
| `github_id` | positive integer | The account's numeric user id. |
| `github_login` | string | Its username. Sent together with `github_id`. |
| `github_access_required` | boolean | `true`: this caller has no other grant and needs write access for every call. |

The claims are ignored in an HS256 token. A malformed one makes the token
invalid. Kory Source asks GitHub for the username's permission and trusts it
only when GitHub returns the same numeric id.

| Caller | Write access | No write access, or no account | GitHub could not be checked |
|--------|--------------|--------------------------------|-----------------------------|
| `github_access_required: true` | Tools and corpus | Refused | Refused, "try again" |
| Any other | Tools and corpus | Tools; corpus only for a listed reader | Same as no write access |

One yes is enough. A caller has no write access only when every repository said
no. When none said yes and one could not be checked, GitHub could not be checked.

- A refusal covers every tool, `/mcp/agent-stream`, `/mcp/workstation-stream`
  and the merge, deploy and roadmap reports, before any other work. `initialize`,
  `ping` and `tools/list` still answer. With the policy missing or expired, or
  without a repository in it, a marked caller is refused.
- Each server process keeps an answer, yes or no, for 10 minutes. After 5 minutes the
  next call of that account, such as a session renewal, asks GitHub again in the
  background, so an agent at work does not wait for it. If that early question fails,
  the answer still ends after its 10 minutes and the next call that needs it asks. When GitHub
  fails, the last answer holds until it is one hour old, and GitHub is asked
  again at most every 15 seconds for that account. Answers are kept for each
  repository. Up to eight are asked at the same time.
- A caller who can go on without the answer waits at most 3 seconds in total. A
  marked caller waits at most 20 seconds in total.
- Access ends when the policy no longer covers the repository that gave it. A new
  `id` under the same name is a different repository.
- A stream is checked when it opens. It then stays open until its token expires,
  also when the caller loses write access. Tool calls are checked each time.
- After a repository is renamed or moved, update the policy. Until then it counts
  as not checked. So does a repository whose GitHub id is not the policy's `id`,
  which may be its node id or its number. When GitHub shows another id under the
  name, every remembered answer about that repository is forgotten at once, and a
  lookup that was still running does not count.
- Tools with their own rule keep it: the wording backfill tools still need a
  listed import operator, and a merge report still needs a `repos` claim.

Outside a review job, `MIRA_REGISTRY_WORKER_CONFLICT_CHECKS=1` sends decision
conflict checks to the existing automatic review seat workers. The deployment
needs `KORY_SOURCE_AUTO_REVIEW=1` and a running, authenticated seat worker. A
standalone judgment uses the review router route and creates no pull request
review. The worker receives only public decision wording.

Deployments that use a local server seat can enable
`MIRA_REGISTRY_SERVER_CONFLICT_CHECKS=1` alongside
`MIRA_REVIEW_API_SERVER_EXECUTION=1`. Worker mode takes precedence when enabled.
A decision write never waits on a seat model turn. When the worker or a
reachable server seat is the judge, the write does not call it: it saves
`conflict_check: pending` with reason `queued` and wakes the background
recheck, which judges the record within seconds and records any conflict on
it. With Jev on, every such record waits for the recheck, so the write does
not look up candidates first. Without Jev, a record with no candidates is `done`
at once, so it does. A judge that runs in-process (a configured review provider other than
Kory, or a running review job's seat) gets 1.5 seconds in total; what it does
not finish is queued the same way. A write is queued only when the recheck can
reach a model. Otherwise a timed-out write saves `partial` or `failed` with
`timeout`, as before, and a seat that is switched off or not configured fails
at once with its reason. The whole write-time check, including
candidate lookup and the save, ends within two seconds. Each check covers up to
eight candidates, one at a time. With [Jev](../FORK.md#optional-jev-decision-screening)
on, the background recheck may judge up to two more after them. The write-time
judge admits up to two simultaneous calls per process and skips additional calls
immediately. Standalone seat calls have no retries. Service logs record call count, outcome
and duration.
Decision writes and their conflict-check database work run on two dedicated
threads, leaving the HTTP event loop and the shared thread pool available
to unrelated requests while a write waits for the database. The candidate lookup of a
write and of the recheck reads on a pooled connection, so other writes and
session renewals do not wait for it.

`put_decision` stores the decision and returns at once with any completed
judgments. A caller that needs the verdict reads the decision again (its
`conflicts`, which holds only the conflicts worth a person's time, and `conflict_check`) or calls `session_conflicts`, whose
`pending_checks` lists the session's records still being judged.
Capacity skips return `capacity_exhausted`, and the server-seat switch returns
`disabled` when it prevents a check. A skip before the first judgment saves
`conflict_check: not_run` and leaves merge realization at `merged` when no
other conflict is open. A skip after a completed judgment saves `partial`
and leaves merge realization at `merged_with_conflict`. Running out of the
write's budget returns `pending` with `queued`. Reaching the per-write
candidate limit returns `partial` with `candidate_limit`.
Checks that stop on a failure return `no_model_available`, `timeout`,
`unreadable_answer` or `judge_error` in `conflict_check_reason`. A check that
already returned judgments before a failure is `partial`.

The reason is stored with the record in `registry_decisions.conflict_check_reason`
(migration `018_conflict_check_reason`). It is empty for a finished check.

### Background conflict recheck

A background pass runs every 5 minutes, starting after the registry jobs' startup
delay, as soon as a write queues its check, 5 seconds after a pass that yielded,
and a minute after one that stopped because the seat did not answer. It judges the
live decisions whose check is `pending` with `queued`, then those whose check is
`not_run`, `partial` or `failed` for `capacity_exhausted`, `timeout`,
`no_model_available`, `judge_error` or `unreadable_answer`, oldest first within each
group, up to 20 per pass. It also takes a `pending` record with an empty reason that
has not changed for a minute: a write whose own save failed. It never retries
`disabled` or `candidate_limit`, because those would end the same way again. Rows
saved before reasons were stored have an empty reason and are retried too.

- It runs only on a writable registry with judging enabled: the worker flag
  `MIRA_REGISTRY_WORKER_CONFLICT_CHECKS=1`, server execution with server conflict
  checks on, or a configured review provider other than Kory. Otherwise it does
  nothing.
- It compares a record only with candidates that the record's own corpus may read,
  and records the links it adds as made by `conflict-recheck`.
- **Each verdict is saved as it lands**, with its conflict link in the same
  transaction. A candidate that times out or gets an unusable answer costs only
  itself: the pass goes on, and a later pass asks only what has no verdict yet. That
  retry comes after 5 minutes, then every hour. The check is `done` once every
  candidate has a verdict.
- **A kept verdict counts while the judge would read the same text.** It is stored
  under a digest of the judge's instructions and both statements. An edit to either
  record asks again; a merge or another status-only change does not. A candidate that
  is no longer live leaves the list. A verdict that is used again never touches its
  link, so a conflict a person answered stays answered.
- **One pass runs at a time across all servers**, with one judgment open. It holds a
  3-minute lease in `registry_sync_state` and renews it before each candidate, so a
  crashed server's lease runs out. The database's clock times it, so a server whose
  own clock is wrong cannot take it early. Every save and cleanup renews it in the
  same transaction: a pass that lost its lease changes nothing and ends as
  `lease_lost`. The lease, the limit, both records and foreground work are checked
  once more in the transaction that records a call, right before the judge is asked.
- **A verdict is saved only about the text it was given.** Both records' rows stay
  locked from that check until the verdict, or the finished check, is saved. The pass
  does not wait for a save that is in the way: it leaves the record for the next pass.
- **It starts no judgment once all servers together made 300 calls in the last hour**
  (`RECHECK_CALLS_PER_HOUR`), timed by the database's clock too. A record whose
  verdicts are all saved still finishes. One with no saved verdict waits without a
  candidate search. The calls of a write's own in-process judge count, but the limit
  never holds a write back.
- Before every candidate it checks whether a decision write is judging or a decision
  search is reading, and yields if so. Nothing already judged is lost. The record goes
  on in the next pass, unless one of its candidates already failed in this one: then
  it waits for its retry time like any other failure.
- Each judgment may take 45 seconds, about twice the measured worker p99. The seat
  call stays open 15 seconds longer to be claimed, and 60 seconds from its claim. A
  worker answer that arrives in that window is kept for two hours, and the retry
  reuses it instead of asking again.
- A record that changed while it was being judged is left as it is for the next pass.

A pass that finds work, due or not, logs one line:

```
Registry conflict recheck picked=20 finished=3 over_cap=15 unfinished=2 waiting=41 stopped=no
```

| Field | Meaning |
|---|---|
| `picked` | Records this pass started. |
| `finished` | Every candidate has a verdict; the check is `done`. |
| `over_cap` | Every candidate (8, and up to 2 more from Jev) has a verdict and more records matched. The check stays `partial` with `candidate_limit` and leaves the queue. |
| `unfinished` | A candidate got no verdict. |
| `waiting` | Every record still in the queue after the pass, including those waiting for their retry time. |
| `stopped` | `no`, or why the pass ended early: `foreground`, `hourly_limit`, `repeated_timeout` (three candidates in a row; `repeated_` with another reason for other failures), `no_model_available`, `disabled`, `lease_lost`, or `other_pass` (another server's pass is running). |

Migration `039_conflict_rechecks` adds `registry_conflict_verdicts` and
`registry_conflict_rechecks`. They hold ids, digests, relations and times, never
decision wording. A record's rows go when its check finishes. Every pass first
deletes the rows of records that are no longer live and unfinished, which covers a
record that was superseded, retired or answered by a person.

### Owner corrections

An optional `owner_corrections` block names one owner's verified ids:

```json
"owner_corrections": {
  "mode": "preview",
  "identities": {
    "session": ["owner@example.com"],
    "linear": ["<Linear user id>"],
    "github": ["<GitHub node id>"]
  }
}
```

`mode` is `off` (the default when the block is absent), `preview` or `apply`.
An id is compared with the importer's stated account id (`linear-user:<id>`,
`github:<node id>`) or, for sessions, the admitted `session:<email>` stream.
A display name, an email in text or an account with no stated id never maps to
the owner. Text an agent wrote, through any account, is never the owner's.

`python -m mira.registry.owner_corrections run --apply` runs in the import job,
not the serving process. It pages the corpus's imported Linear, GitHub and
session records by id. A record is the owner's only when every one of its
statements comes from an owner identity. Each live owner record is judged
against every earlier live claim that shares an anchor, ticket or concept, with
no cap: ticket and concept members are keyset-paged in the database with the
live filter applied, 200 ids per query. "Earlier" is the time the source said
the text, never when a person acted on it. An imported record with no source
time has no known order, so a pair that needs it is never judged; it is counted
as `pairs_undated`. A record written in the registry itself is dated by when it
was stored. The judge is the write-time judge, on a worker-answered seat of
an admitted `owner_corrections:<corpus>` run. A run resumes only under the same
manifest, operator and judge model. A reversal at confidence 0.8 or more
supersedes the owner's own earlier record or an agent record (`apply` only). A
teammate's record gets an active `conflicts_with` link for a person to answer.
Narrowing, widening and low-confidence verdicts change nothing. Before writing a
judged batch, the pass checks that the policy's mode and owner ids are those the
run started with, and stops if not. A supersede or conflict link rechecks both
records under lock: if either stopped holding, nothing is written; if either
changed revision or author while the judge ran, nothing is written and the pair
is judged again. Every judged pair, in either mode, is a
`registry_owner_corrections` row. A judge failure or a changed pair keeps the
run's checkpoint before that page, so the pair is judged again next run, and an
incomplete run exits nonzero. `report` prints the outcome counts per mode, and
the count of each relation (narrows and widens apart) at and below 0.8.
Superseded and retired records stay stored and stay in chains and history; they
are no longer read as decisions that hold.

The SQL reader (`pg_read_all_data`) sees the whole database. It is not row
isolation and needs its own approval for every accessible table; this policy
neither grants nor implies it.

### Rollout note

Until a policy is deployed and `classify_legacy` has run with `--apply`, Linear
work mirrored by HAI-11606 is invisible to `get_context(ticket=...)` and the
dashboard. That is the intended fail-closed default, not a regression to fix
by widening access.
