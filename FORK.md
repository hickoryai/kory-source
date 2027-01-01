# Kory Source fork baseline

`hickoryai/kory-source` is a deliberately narrow fork of
`miracodeai/mira`. Keep upstream behavior intact unless a change falls inside
the policy below.

## Fork-delta policy

Fork-owned product changes are limited to:

- one Hickory LLM provider under `src/mira/llm/`;
- one package named `registry`;
- dashboard pages;
- configuration;
- database migrations.

Everything else should be contributed upstream or kept out of the fork. Do
not edit upstream source merely to make a sync easier.

## Divergent files

The fork was cut at `567ed7e98b0155448e3449477a58f58b453fcc2e`
(`origin/main`). That commit is also the common ancestor with upstream, so the
fork-authored baseline at the fork point is **0 lines**.

This drift snapshot was refreshed after `git fetch upstream`:

- fork baseline: `567ed7e98b0155448e3449477a58f58b453fcc2e`;
- upstream baseline: `dddb6d333cb9f3337a2ff24549df60afecbb12d2`;
- task head measured: `6bfd34b958a3892c1b04fba90ecb2619c2f50f46`.

At the task head, the only fork-authored files are:

- `FORK.md`;
- `tests/benchmarks/fixtures/hickory/README.md`;
- `tests/benchmarks/fixtures/hickory/baseline-codex-cli.json`;
- `tests/benchmarks/fixtures/hickory/baseline-run-1.json`;
- `tests/benchmarks/fixtures/hickory/baseline-run-2.json`;
- `tests/benchmarks/fixtures/hickory/baseline-run-3.json`;
- `tests/benchmarks/fixtures/hickory/manifest.json`;
- `tests/benchmarks/fixtures/hickory/run_baseline.py`.

There are no fork-owned divergent files under `src/`, `tests/` outside that
fixture directory, or `ui/` at the baseline snapshot above. The seven fixture
files account for 8,730 insertions under the drift command's path scope;
`FORK.md` is outside that scope.

The kory seat provider adds these fork-owned files and edits. They are
the intentional delta after the baseline snapshot:

- `src/mira/llm/kory.py` (new provider; prompt in, string out);
- `src/mira/llm/__init__.py` (factory alias `kory`; `router-acp` / `router_acp` are deprecated spellings);
- `src/mira/config.py` (deployment-only relay URL, token, session, timeout,
  retries, and priority);
- `src/mira/error_messages.py` (visible seat, outage, mismatch, empty,
  timeout, tracing, and bad-response codes);
- `src/mira/dashboard/model_catalog.py` and `src/mira/llm/models.json`
  (`router-default`, no provider-key fetch);
- `tests/test_kory_provider.py`;
- `tests/test_config.py` (a repository file cannot retarget the relay);
- `tests/benchmarks/fixtures/hickory/run_kory.py`.

`src/mira/core/engine.py` is unchanged. Ensemble stays off because the
provider reports `supports_temperature = false`. Native tool calling stays
off (`supports_tool_calling = false`). Since HAI-12817 `complete_agentic` is a
JSON tool-call adapter: each hop is one seat completion whose prompt carries
the tool schemas and the call/result history, and whose reply is one
`{"tool", "arguments"}` object checked against those schemas. The engine's
existing loop (`passes.agentic_review_loop`, six hops) and executor run the
tools; a reply that is not one valid call falls back to the forced review.
Rollback is returning no tool calls from `complete_agentic`. Tests:
`tests/test_kory_provider.py`, `tests/test_agentic_tools.py`.

Measure source drift with:

```bash
git diff --stat upstream/main -- src/ tests/ ui/
```

At the revisions above, the command reports **39 paths, 8,858 insertions, and
2,938 deletions**. That total is the sum of the seven fork fixture files and
these 32 upstream-only paths whose newer upstream changes have not yet been
synchronized into the fork:

- `src/mira/core/engine.py`;
- `src/mira/core/passes.py`;
- `src/mira/dashboard/routers/core.py`;
- `src/mira/dashboard/routers/vulnerabilities.py`;
- `src/mira/index/pg_store.py`;
- `src/mira/index/store.py`;
- `src/mira/llm/base.py`;
- `src/mira/llm/bedrock.py`;
- `src/mira/llm/codex_cli.py`;
- `src/mira/llm/provider.py`;
- `src/mira/llm/provider_profiles.py`;
- `src/mira/llm/providers.json`;
- `src/mira/llm/response_parser.py`;
- `src/mira/llm/responses.py`;
- `src/mira/platforms/fetch.py`;
- `src/mira/security/pr_scan.py`;
- `tests/test_activity.py`;
- `tests/test_activity_search_postgres.py`;
- `tests/test_agentic_tools.py`;
- `tests/test_bedrock_provider.py`;
- `tests/test_codex_cli_provider.py`;
- `tests/test_engine.py`;
- `tests/test_index_store.py`;
- `tests/test_llm_provider.py`;
- `tests/test_org_wide_store.py`;
- `tests/test_pr_scan.py`;
- `tests/test_provider_profiles.py`;
- `tests/test_repo_fetcher.py`;
- `tests/test_responses_provider.py`;
- `tests/test_review_history_postgres.py`;
- `tests/test_vulnerability_routes.py`;
- `tests/test_walkthrough.py`.

The upstream-only portion is 32 paths, 128 insertions, and 2,938 deletions
when comparing `upstream/main` to the fork baseline. These are absent upstream
commits, not fork-authored edits. After an upstream-sync PR lands, any
remaining output is the intentional fork delta and must comply with the policy
above.

## Shared agent tooling (HAI-16293, HAI-16294)

New fork-owned files, with no upstream source edited: `.agents/`,
`.claude/settings.json`, `.claude/skills/`, `.codex/hooks.json`,
`.codex/config.toml`, `.mcp.json`,
`scripts/install_shared_tooling.py`, `docs/shared-tooling.md`,
`tests/test_shared_tooling.py`, `tests/test_shared_skills.py` and the marked
section of `AGENTS.md`. `.gitignore` lets `.claude/settings.json` and
`.claude/skills/` through, `pyproject.toml` allows `print` in the hooks and
skills, and `ci.yml` gains the `shared-tooling` and `shared-skills-macos` jobs.

Update jobs (HAI-16295) add `src/mira/registry/shared_tooling_jobs.py`,
migration 033 and `tests/test_shared_tooling_jobs.py`. `pyproject.toml`, the
`Dockerfile` and `.dockerignore` pack `install_state.py` and the `toml_reader.py` it
imports into the wheel, and `scripts/audit_public_image.py` accepts those two
exact paths.

## Parallel CI test parts (HAI-16720)

New fork-owned files: `tests/ci_parts.py`, `tests/ci_part_seconds.json`,
`tests/test_ci_parts.py` and `scripts/check_test_parts.py`. In `ci.yml` the `python`
and `python-mysql` suites run as parallel parts, each with its own database server.
The jobs with the old names join the parts and fail unless every collected test ran
in exactly one of them. The MySQL test server keeps its data folder in memory. `tests/conftest.py` starts each
file without a registry left by another file.

To balance the parts again, download the `test-parts-*` artifacts of one version of
a CI run into a folder. Run `python3 scripts/check_test_parts.py <folder> --seconds`
and use its output to replace only the matching `postgres` or `mysql` entry in
`tests/ci_part_seconds.json`. A file without an entry still runs, on an estimate that
can be far too low.

Runners differ in speed, so the mean of several runs gives a steadier balance. Keep each
run, suite and version in its own folder and run `--seconds` on each folder. Then take
the mean of each file over the outputs of the same suite. Save these means in the
matching `postgres` or `mysql` entry in `tests/ci_part_seconds.json`. One folder with the
reports of two versions is refused, because it holds each part twice.

The number of parts of a suite is in `ci.yml` in three places: the `part` list, the
number after the slash in `--ci-part`, and the two job counts in the joining job. For
MySQL both counts are the number of parts. For Python they are one more, because the
`python-checks` job counts too.

## Review-without-post API (HAI-12286)

`POST /api/reviews` runs the normal engine against one exact PR snapshot and
returns findings without writing to GitHub. The contract is in
`docs/review-api.md`. These files are the intentional delta:

- `src/mira/review_api/__init__.py`, `settings.py`, `tokens.py`,
  `snapshot.py`, `store.py`, `runner.py`, `executor.py`, `service.py`
  (new package: token digests, SHA-pinned GitHub reads with a provider that
  refuses every write, the `review_api_jobs` table, the bounded executor, and
  the `custom_rules_providers` hook for HAI-11605);
- `src/mira/dashboard/routers/reviews.py` (new dashboard routes and the job
  report page) and `src/mira/dashboard/api.py` (one import line);
- `src/mira/dashboard/auth.py` (a bearer token reaches `/api/reviews` only;
  HTTPS unless loopback);
- `src/mira/platforms/server.py` (lifespan starts and stops the review
  service);
- `src/mira/llm/kory.py` (`call_observer` context variable for per-job
  model attribution; unparseable replies are recorded as `bad_response`);
- `src/mira/core/engine.py` (see below);
- `docs/review-api.md`;
- `tests/test_review_api.py` and `tests/test_api_routes.py` (route
  snapshot).

`src/mira/core/engine.py` gains `ReviewEngine.review_snapshot` and an
`extra_custom_rules` argument on `_review_diff_internal`. `review_pr` cannot
be reused: even with `dry_run` it records review history, PR progress, and
the last-reviewed SHA, and it reads the live PR diff. `review_snapshot`
calls the same `_review_diff_internal` pipeline with a caller-supplied diff
and nothing else. No upstream behaviour changes; offer it upstream.

The job table is created idempotently at startup on the application
database, the same way `AppDatabase` creates its own tables. It adds one
table and one index and alters nothing. If HAI-11605 lands schema first,
rebase onto it before merge and re-run the fresh and upgrade database tests.

The executor is off by default (`MIRA_REVIEW_API_ENABLED`). On Cloud Run it
needs CPU between requests, which the `kory_source` module provides whenever
`min_instance_count >= 1`: prod already sets 1; dev sets 0 and must be raised
before the executor is enabled there.

## Requester-run review seats (HAI-12330)

Review-API model calls run on the submitting client's kory seats, not
on a relay Kory Source dials. Each attempt is a `review_api_work` row that
the client reads from `pending_work` and answers through
`POST /api/reviews/{id}/work/{work_id}`. The worker polls the row every
500 ms, so any instance sharing the database can take the answer. Contract:
`docs/review-api.md`. Files changed:

- `src/mira/review_api/store.py` (the `review_api_work` table, created
  idempotently; conditional answer, timeout, and expiry; `finish` and
  `interrupt_expired` expire pending work);
- `src/mira/review_api/runner.py` (`requester_transport`; providers built
  with `relay=False`; `job_llm` set around `review_snapshot`);
- `src/mira/dashboard/routers/reviews.py` (`pending_work` on the job view
  and the work route) and `src/mira/dashboard/auth.py` (bearer regex admits
  `/work/{work_id}`);
- `src/mira/llm/kory.py` (`relay=False`, `job_llm`,
  `UnconfiguredSeatProvider`, `refuse_unrequested_seat`; the HTTP transport
  stays for the benchmark harness), `src/mira/llm/__init__.py` (factory
  returns `UnconfiguredSeatProvider`), `src/mira/error_messages.py`
  (`seat_provider_unconfigured`);
- `src/mira/registry/conflicts.py` (`requester_judge` reads `job_llm`; the
  process-wide `Registry.judge` is never swapped);
- `src/mira/platforms/handlers.py` and `src/mira/platforms/index_handlers.py`
  (fail closed with `seat_provider_unconfigured` before any GitHub write or
  index call when `llm.provider` is `kory`);
- `docs/review-api.md`, `tests/benchmarks/fixtures/hickory/README.md`, and
  the `run_kory.py` docstring;
- `tests/test_review_api.py`, `tests/test_api_routes.py`,
  `tests/test_kory_provider.py`.

`src/mira/core/engine.py` and `src/mira/platforms/server.py` are unchanged.
Webhook reviews, push indexing, PR commands, and the CLI review command have
no requester yet; they fail with `seat_provider_unconfigured` until a
follow-up gives them one.

## Release workflow (HAI-12329)

`.github/workflows/release.yml` gates the image on an inline `tests` job
that runs plain `uv run pytest` on Python 3.12 (installing the `dev`,
`serve`, and `bedrock` extras, as CI does). Pyproject `addopts`
deselects the `eval` and `benchmark` markers, so the gate needs no provider
API key, no `production` environment, and no inherited secrets. A
`vX.Y.Z` tag pushes `ghcr.io/hickoryai/kory-source:X.Y.Z` and `:X.Y`.

`evals.yml` and `release-beta.yml` are unchanged: beta tags (`v*-beta*`)
still call `evals.yml` and still need `OPENROUTER_API_KEY` in the
`production` environment. Run `evals.yml` by hand to check model quality
before a stable tag.

## Local Python boot (SQLite)

Docker is not required. From the repository root:

```bash
uv sync --extra serve
npm --prefix ui/mira ci
npm --prefix ui/mira run build
unset DATABASE_URL
export MIRA_INDEX_DIR=/tmp/kory-source-mira-indexes
uv run uvicorn 'mira.platforms.server:create_app' --factory --host 127.0.0.1 --port 8765
```

Open `http://127.0.0.1:8765/`. With `DATABASE_URL` unset, Mira uses SQLite.
The first boot creates a local admin password file inside `MIRA_INDEX_DIR`;
keep that generated credential out of Git.

The baseline smoke check used `GET http://127.0.0.1:8765/health` and received
`{"status":"ok"}`, then fetched the dashboard HTML from `/`.

## Optional Jev decision screening

Jev starts off. In **Settings → Models**, an admin can verify a TypeSafe API
key to enable Jev, replace it, or disable Jev and remove the key. Validation
uses synthetic text. A failed validation leaves the previous setting intact.

Enabling Jev sends MCP search queries, or the caller's `intent` sentence in
place of the query, or redacted proposals, and up to 24 eligible decision
excerpts per request to TypeSafe. Review your data sharing requirements
before enabling it. Search includes high-confidence decisions
outside the word matches. They alternate with the word matches, so the best
word match stays first, and later pages reuse the first page's results.
Replacing or removing the key invalidates cursors with Jev results.
Writes reserve their judging window for the usual candidates and never call
Jev. When a background judge is available, the check stays pending until the
background recheck screens for additional matches. Otherwise the write follows
the usual path. Flagged human decisions fill the slots of the usual eight that
nothing else uses, and at most two places after them. They are judged last, so
no existing candidate is displaced or moved, and the existing judge decides
them. If scoring fails, the original candidate order applies.
Each call is recorded as ids, counts, scores and timings; see
`docs/decision-search.md`.

Migration 032 stores the Jev key in the existing registry database. The
service derives a wrapping key with HKDF-SHA256 and the fixed
`kory-source/jev-settings/v1` context. It uses the first configured webhook
secret in this order: `MIRA_WEBHOOK_SECRET`, `MIRA_FORGEJO_WEBHOOK_SECRET`,
`MIRA_GITLAB_WEBHOOK_SECRET`. Use a high-entropy webhook secret and keep the
same value across replicas and releases. Only service processes with that
secret can unwrap the saved key. Database readers, writers and backups carry
the authenticated ciphertext. Table writers can still erase or roll back data.

Replicas sharing the database refresh their decrypted in-memory setting every
15 seconds. A replica that saves an update uses it as soon as it commits.
If the wrapping secret changes or the stored value fails authentication, Jev
turns off and the admin sees a prompt to enter the key again. With no webhook
secret configured, Jev stays off and the dashboard explains what to configure.

At startup the server can import a readable legacy `$MIRA_INDEX_DIR/.jev-key`
file if the database has no Jev setting and the service can encrypt it. It
removes the file only after confirming a readable committed setting. A saved
disable prevents a stale file from enabling Jev again.

Migration 054 stores the ticket dispatcher's GitHub token in the same way, in its
own table and with the `kory-source/ticket-github-token/v1` context. It is read from
the database at each use, not from a snapshot. See `docs/ticket-dispatch.md`.

## Upstream sync

Upstream `miracodeai/mira` is merged into this fork with a merge commit.
`main` is never rebased and never force-pushed. A sync is an ordinary pull
request, and that pull request is merged with a merge commit, not a squash or
a rebase, so upstream's commits stay ancestors of `main` and the next merge
starts from the right base.

`scripts/update_dependencies.sh` does the whole refresh on a branch: it merges
upstream `main`, upgrades the Python and UI lockfiles, records the new
upstream baseline above and in the log below, runs lint, the full suite, the
UI build and the audits, and opens a draft PR. It stops at the first failure.
The procedure and what follows the PR are in `AGENTS.md`, "Update to the
latest dependencies".

When the merge conflicts the script stops and lists the files. Resolve them
without broadening the fork-delta policy, commit the merge, and run the
script again with `--continue`. Then re-run the drift command and review
every remaining fork-owned source line:

```bash
git diff --stat <upstream sha> -- src/ tests/ ui/
```

Record the upstream SHA, test results, drift output, and any intentional
divergent files in the PR body. After review and merge, update the
fixture/baseline only when the monthly benchmark policy calls for it; do not
expose golden comments to reviewer prompts or configuration.

Upstream commits merged by the script:

| Date | Upstream `main` |
| --- | --- |
<!-- upstream-sync-log -->

## Symbol anchors and the indexer

The fork keeps Mira's index and adds rename-safe anchors on top of it. These
files are the intentional delta. Extractor changes are general (qualified
Python methods, TypeScript methods, interfaces, type aliases, enums, and
`export default function`) and should be offered upstream.

- `src/mira/index/fingerprint.py`
- `src/mira/index/anchor_model.py`
- `src/mira/index/anchor_rows.py`
- `src/mira/index/anchors.py`
- `src/mira/index/symbols.py`
- `src/mira/index/local.py`
- `src/mira/index/extract.py` (qualified names and TypeScript declarations)
- `src/mira/index/store.py` and `src/mira/index/pg_store.py` (fingerprint columns, `symbol_anchors`, `index_runs`)
- `src/mira/index/indexer.py` (resolve anchors at the end of every index run)
- `src/mira/index/relationships.py` (`github_repo_mentions`)
- `src/mira/platforms/fetch.py` (`head_commit`)
- `src/mira/cli.py` (`mira index-repos`)
- `src/mira/dashboard/api.py` and `src/mira/dashboard/routers/anchors.py`
- `ui/mira/src/pages/anchors.tsx` and the anchors API client
- `tests/test_symbol_anchors.py`

`mira index-repos` is the Cloud Run job command. It reads `DATABASE_URL`.
The database login is IAM: the Cloud SQL Auth Proxy runs with
`--auto-iam-authn`, and the URL has no password. The service account is
`kory-source-{env}`. A workstation uses `kory-source-indexer-{env}` and
passes `owner/repo=/checkout` so `git diff -M` can see renames. The workstation indexes tracked files only, so caches and virtualenvs on disk stay out of the graph. The image
does not contain git, so the Cloud Run job resolves anchors by path and by
fingerprint only.

The relink step is a `RelinkProposer`. The default records a pending
proposal from body similarity and does not call a model. A later provider
can implement the same interface. Pending and dangling rows stay in
`symbol_anchors` until a person confirms or retires them.

## Work and decision registry (HAI-11605)

The registry lives in `src/mira/registry/`. It is the system of record for
work, decisions, rules, constraints, requirements, concepts, and
verification evidence. Mira's own rules code is unchanged: `rules.py`,
`analysis/feedback.py`, the learnings UI, `index/store.py`,
`platforms/github/webhook.py`, `core/passes.py`, and `llm/prompts/review.py`
have no edits.

Upstream files touched, and why:

- `src/mira/core/engine.py`: puts the approved-registry block at
  `custom_rules[0]`, wraps the main review's agentic executor so it can
  answer `search_decisions`, and adds `search_decisions` to
  `AGENTIC_TOOLS`. HAI-12196 calls `apply_registry` from that same block.
  The call inserts the block and stashes contradiction findings, which the
  engine prepends after critique so the noise filter cannot drop the
  blocker. The security pass keeps a plain executor (an upstream test
  asserts its type). If that pass calls the tool, it gets an
  `unknown tool` reply. HAI-12775 turns the post-critique line into
  `finish_registry`, which prepends the blockers and posts the
  uncited-decision comment; it replaces a fork line. A PR with no
  reviewable file returns before that hook, and its description can still
  state a decision, so `review_pr` adds 2 lines that call `finish_registry`
  when `reviewed_files` is 0. The fork-delta cap is `engine.py` < 48 against
  `567ed7e`; the measured total is 47.
- `src/mira/platforms/server.py` (10 lines): `install_registry(app)`
  (mounts `/api/registry` and `/mcp`), `observe_github` on every GitHub
  webhook as a background task, and the hourly registry job in the
  lifespan.
- `ui/mira/src/App.tsx` (the `/registry` route) and
  `ui/mira/src/components/dashboard/layout.tsx` (nav item and breadcrumb
  label; a Work ticket's breadcrumb reads its ticket key in upper case).

These files are new and fork-owned:

- `src/mira/registry/`: `db.py` (one org-wide database, `DATABASE_URL`
  or `$MIRA_INDEX_DIR/registry.db`), `model.py` (vocabulary and
  confidence), `service.py` (lifecycle, realization, conflicts, work,
  evidence, import), `conflicts.py` (seat judge), `learned.py` (read-only
  learned-rule mirror), `prompt.py`, `review_gate.py` (review-time
  contradiction findings; they are comments only and do not write a
  registry object), `uncited.py` (HAI-12775: advisory findings for
  decisions in the PR body or a mirrored Linear ticket that cite no registry
  ID; the review API runner appends them as findings, and a review that
  posts to GitHub gets them as one general PR comment, edited in place on
  re-review, because an inline comment needs a diff line),
  `realization.py`, `auth.py` (registry JWT), `mcp.py`, and `api.py`.
- `ui/mira/src/pages/registry.tsx` and `ui/mira/src/lib/api/registry.ts`.
- `ui/mira/src/pages/decisions.tsx` and `ui/mira/src/lib/decision-links.ts`
  (the Decisions page and its `/decisions/<id>` links).
- `ui/mira/src/components/dashboard/decision-detail.tsx` and
  `ui/mira/src/lib/decision-format.ts` (the one decision detail panel and its
  labels: the Decisions page shows it beside its list, and the Work page
  slides it in over a ticket).
- `ui/mira/src/pages/work.tsx` and `ui/mira/src/lib/who.ts` (the Work page,
  each ticket's page at `/work/<ticket>`, and who wrote a record, shared with
  Decisions).
- `docs/registry-conflict-gate.md` (the client contract the hickory-ai
  push hook calls).
- `tests/test_decision_registry.py`, `tests/test_contradiction_gate.py`, and
  `tests/test_uncited_decisions.py`.
  The registry test asserts the `engine.py` (<48) and `server.py` (<25)
  caps against the fork base. The engine cap moved from 40 to 47 when
  HAI-12286 added `review_snapshot` (28 lines) beside the registry block.
  HAI-12196 fits the contradiction check into that block; the measured
  total is 45, so the cap is the next integer, 46. HAI-12775 adds 2 lines
  for PRs with no reviewable file (measured 47), and the cap moves by
  exactly those 2, to 48.

MCP is streamable HTTP at `POST /mcp` and returns JSON responses with no
SSE. Bearer JWT claims are `kind` (human|agent), `sub`, `model` (required
for agents), and `exp`. HS256 verifies against `REGISTRY_JWT_SECRET`, and
RS256 against `REGISTRY_JWT_PUBLIC_KEY`. A dashboard username and a human
JWT `sub` must use the same identity, because `resolve_conflict` refuses
the proposal's author.

The HAI-11606 import seam is `Registry.import_items()`, exposed to admins
at `POST /api/registry/import`. `/api/*` requires a dashboard session, so
an out-of-process sync job calls the Python seam or uses an admin session.

The same exit needs three consecutive UTC days with no agent Linear calls.
`python -m mira.registry.agent_calls ingest --url <relay /api/linear/agent-calls>`
copies that relay report into `registry_agent_call_snapshot`. It does not
call Linear. The command is a dry run unless `--apply` is given. An
unhealthy ledger is stored as not meeting the exit, and it does not replace
the days already stored.

### Linear import (HAI-11606)

Fork-owned, with no upstream drift:

- **`src/mira/registry/linear.py`** is the read-only Linear client, the
  inventory, and the resumable importer.
  - The client uses its own key, `LINEAR_SYNC_API_KEY`, so it is never counted
    as an agent Linear call. It refuses GraphQL mutations. There are two
    writes. `LinearIssueWriter` (HAI-15569) is a person's edit of a ticket's
    title and description on the Work page; see "Work page speed, markdown and
    editing". `LinearIssueCreator` (HAI-16295) creates the ticket of a shared
    files update job, with its own key.
  - Commands: `python -m mira.registry.linear inventory` and
    `python -m mira.registry.linear import [--apply]`. Both cover every team in
    the workspace and every state, archived and trashed included. `--team KEY`
    (repeatable) narrows them to the named teams.
  - The inventory also counts the workspace's teams and its documents (by
    parent, archived and trashed), lists the documents linked to issues, and
    counts every relation and the issues holding more than 50.
- **Each Linear document becomes a `document` record (HAI-14727)**, linked to
  its issue by a `relates` link the document owns, with its parents in
  `source_refs` (migration `007`). Documents are import-only.
- **Every relation imports.** An issue with more than 50 relations is paged to
  the end before its page is written.
- **Reconciliation sweeps** (`document_reconcile`, `relation_reconcile`) run in
  the same `import` command every 6 hours, resumable and budgeted, and retire a
  document only after Linear confirms by id that it is gone.
- **Each Linear issue becomes a `work` object** with source id = issue UUID
  and `ticket` = the identifier.
  - Delivery state follows Linear's state type (`duplicate` maps to
    `canceled`), or `archived`.
  - A trashed issue becomes `retired` with reason `source_deleted`, and
    untrashing restores it.
  - Priority (number and label), due date and the exact workflow status name
    are kept on the work record (HAI-14791, migration `008`). Work imported
    before importer 6 is filled by the operator-run
    `import --apply --fill-work-fields`, which makes no AI calls.
- **Comments go in `registry_comments`.** `get_context` returns them and also
  accepts `ticket`.
- **Walk cursors are saved in `registry_sync_state`.**
- **Linear is authoritative.** `update_work` refuses to change `title`,
  `owner`, `delivery_state`, or the planning fields below on a Linear-mirrored
  work object. `link_work`
  refuses `parent_of`, `blocks`, and `relates` between two Linear tickets.
  Registry-only fields and links are still allowed: `plan`, `goal`,
  `records`, and `addresses`.
- **Seam fixes:**
  - An import item with links is written as `pending_links` and only marked
    `synced` after its links commit, so a crash between the two passes is
    retried rather than skipped.
  - Each item is one transaction (`RegistryDB.transaction()`).
  - Imported links are owned per item (`origin = import:{system}#{source_id}`),
    so a reversed parent link is replaced when the child is re-parented.
  - A concurrent insert of the same source row retries the item against the
    winner's row instead of failing the batch.
- **Pending links resolve on the next issue walk.** Linear does not resend an
  issue when its parent or blocker arrives, so each issue walk re-reads the
  issues still `pending_links` (`id: {in: [...]}`, same team filter). This
  also covers a crash between pages.
- **`--team` walks filter on team.** Comments are filtered by `issue.team`, and
  the client-side team check is kept as a backstop. Without `--team` no team
  filter is sent. A cursor is restarted only when
  Linear rejects it on the first page of a resumed walk; retries running out
  keep the saved cursor.
- **Query shapes are checked against Linear's schema.**
  `tests/fixtures/linear_schema.graphql.gz` is Linear's published SDL (from
  `github.com/linear/linear`, `packages/sdk/src/schema.graphql` at `3ce13b6`).
  The tests validate every query and every filter the importer sends against
  it. Refresh the fixture when Linear's schema changes.
- **CI runs the Postgres registry tests** against a `postgres:16` service
  (`REGISTRY_TEST_POSTGRES_URL`).

Drift, measured with `git diff --stat upstream/main -- src tests ui` at
upstream `e01f1e062c49536c7e12b6b7fa383e2dd28da14b`: **100 paths, 17,840
insertions, 5,856 deletions**. The total includes upstream commits that
have not been synced. Compared with this branch's base `b238ff1`, the
registry adds 18 paths and 4,107 insertions, all listed above.

## Greptile parity harness (HAI-11607)

These files are fork-owned and new. No upstream file is edited.
`tests/benchmarks/runner.py`, `judge.py`, and `scripts/run_benchmark.py`
are unchanged. The harness reuses `judge.prf1` and builds its own matched-
snapshot runner and blind pooled judge beside them.

- `tests/benchmarks/parity_snapshot.py`: units at the commits Greptile
  reviewed, neutral comment text, `PinnedGitHubProvider`, and the
  later-fix and revert evidence.
- `tests/benchmarks/parity_judge.py`: the blind pooled judge and pure
  scoring.
- `tests/benchmarks/parity_stats.py`: the parity verdict (cluster
  bootstrap), the registry A/B 2σ rule, and model families.
- `tests/benchmarks/parity_runner.py`: arms × runs × units, the registry
  arm switch (it swaps `mira.registry.prompt.registry_rule`), the artifact,
  `summarize`, and the Markdown report.
- `tests/benchmarks/parity_export.py`: exports a merged-PR window to the
  manifest shape, for the nightly run.
- `tests/benchmarks/fixtures/hickory/run_parity.py`: the CLI (`plan`,
  `run`, `rescore`, `export`). HAI-11608 depends on this interface.
- `tests/benchmarks/test_parity_unit.py`.

HAI-12817 edits `parity_snapshot.py` (reviewer source, tree, and history
reads pinned to the unit commit; fixture title; no live description) and
`parity_runner.py` (`search_decisions` answers nothing in both arms; the
review's audit trail and reviewed/skipped paths are recorded; the artifact
carries a `harness` marker). Scoring is unchanged.

The design, the rules, and the commands are in
`tests/benchmarks/fixtures/hickory/README.md`.

## Bundled router tracing

`src/mira/tracing/` provides a generic OTLP/HTTP adapter for the router provider.
The `serve` extra includes the SDK and exporter. `src/mira/llm/kory.py`
keeps its shared default unset. Individual boxes explicitly opt in with
`MIRA_TRACING_MODULE=mira.tracing.otlp` in their runtime environment; existing
adapters, the required runtime endpoint, and the explicit untraced opt-out remain
unchanged. No collector address or
credential is bundled. `tests/test_otlp_tracing.py` exercises exported spans and
setup failures; router and public-image tests cover the integration contract.


HAI-14000 extends fork-owned registry history import:

- `src/mira/registry/repository_history.py`: SQL, structured rationale and template
  history, shared inventory and Git blame provenance.
- `src/mira/registry/source_importers.py`: runtime source interface and registry.
- `src/mira/registry/imports.py`, `linear.py`, `coverage.py`: deterministic
  extraction, provenance replay and shared coverage inventory.
- `tests/test_extra_repository_decisions.py`, `test_import_provenance.py`,
  `test_source_importers.py` and `tests/fixtures/extra_decisions/`: synthetic tests.
- `docs/decision-history-import.md`: importer contracts and plugin usage.


HAI-14000 extraction correction adds `src/mira/registry/decision_passages.py`
(high-recall nomination), `decision_llm.py` (mandatory traced router classification,
strict support validation and replay cache), and
`migrations/002_decision_classifications.sql` (additive classification cache).
`tests/test_decision_passages.py`, `test_decision_llm.py` and
`tests/history_classifier.py` cover fake-provider extraction and legacy fixtures;
`tests/conftest.py` exposes the explicit offline fixture, and migration tests now
verify every packaged migration and the older-binary refusal for schema 002.


The HAI-14000 cost gate makes nomination selective for every source, skips
boilerplate, packs and deduplicates across source files/revisions, and adds a
runtime-configurable low concurrency limit. `tests/test_decision_llm_concurrency.py`
verifies the cap, traced calls, partial-batch cache persistence and replay.

Timeout adaptation defaults to configurable 16-passage/12,000-character packs.
Timed-out packs split under the existing concurrency cap; completed halves are
cached immediately. Singleton timeouts remain auditable skips in import
coverage, while execution-budget expiry leaves unfinished work resumable.
`tests/test_decision_llm_timeouts.py` covers splitting, singleton skip replay,
partial success, configuration and budget expiry.

## Review feedback provenance

The review-feedback correction changes `src/mira/config.py`, `models.py`,
`providers/{base,github,gitlab,forgejo,review_classification}.py`,
`platforms/handlers.py`, `analysis/{feedback,repair_review_feedback}.py`,
`index/{store,pg_store}.py`, the feedback synthesis template, and
`registry/{db,learned,service}.py`. Synthetic tests in
`test_review_classification.py`, `test_review_feedback_learning.py`,
`test_review_feedback_storage.py`, `test_merge_learning.py` and
`test_decision_registry.py` cover the contract. These generic provider and
learning fixes are candidates for upstream contribution.

Human and external-bot comments remain separate audit signals. Learned rules
retain source event IDs, confidence and suppression independently of admin
approval. Default weights are human 1.0, bot with verified human action 0.5,
and ignored bot 0.1, configurable under `feedback`. Own comments are audit-only.
Historical rules without lineage retain original confidence and carry an
explicit uncertainty flag when repaired. See `docs/review-feedback-repair.md`
for the post-merge dev-only operation; no repair runs during startup.

## In-service reviewer and work claims (HAI-14441)

The service can answer its own seat calls when the host holds a router
configuration with at least one account, beside any outside seat worker. The
first worker to claim a call runs it. The operator contract is in `README.md`,
"Reviewing inside the service". No upstream file is edited; the review
passes, prompts, and requested model are unchanged.

Fork-owned files:

- `src/mira/auto_review/local_seat.py` (new: speaks ACP to `kory router serve`
  and returns the relay's status and payload; kept conversations; the
  activation test);
- `src/mira/auto_review/reviewer_info.py` (new: what the image was built
  from);
- `src/mira/auto_review/store.py` (`claim_work`, the claim columns on
  `auto_review_work`, and the `auto_review_workers` and
  `auto_review_seat_owners` tables, all created idempotently; `answer_work`
  takes the answering worker);
- `src/mira/auto_review/routes.py` (the `X-Kory-Source-Worker` header and the
  renew-only poll);
- `src/mira/auto_review/worker.py` (the completion seam, the worker id, and
  `start_local_reviewer`) and `src/mira/auto_review/runner.py` (starts and
  stops it with the executor);
- `Dockerfile`, `bundled/kory/` and `scripts/bundled_kory.py` (the agent CLI
  executable), `scripts/resolve_reviewer_deps.py`,
  `scripts/build_reviewer_image.sh`, `scripts/smoke_reviewer_image.sh`,
  `scripts/update_dependencies.sh`, `scripts/audit_public_image.py` (the
  reviewed-string exception for the two rebuilt programs), and the release
  and reviewer-image workflows;
- `tests/test_local_reviewer.py`, `tests/smoke/local_reviewer_smoke.py`,
  `tests/fixtures/local_reviewer/stub_router.py`, `tests/test_bundled_kory.py`,
  and additions to
  `tests/test_public_image.py`.

`src/mira/platforms/server.py` and `src/mira/core/engine.py` are unchanged.
The routing overlay in `local_seat.py` is a copy of the relay's completion
overlay. A routing change has to be made in both until they share one source.

## AGENTS.md rule mirror (HAI-14726)

Fork-owned, inside the `registry` package, with no upstream file edits:

- `src/mira/registry/agent_rules.py` (new): parser, matcher, GitHub REST
  reader, dry-run report and apply;
- `src/mira/registry/migrations/006_agent_rule_sources.sql` (new): identity,
  version and run tables;
- `src/mira/registry/__init__.py`: the hourly job calls `sync_configured`;
- `src/mira/registry/realization.py`: `observe_github`, which `server.py`
  already calls on every GitHub webhook, starts the same sync on a
  default-branch push. `platforms/github/webhook.py` is unchanged;
- `src/mira/registry/api.py`: `POST /api/registry/agent-rules/sync` and
  `GET /api/registry/agent-rules/report`;
- `tests/test_registry_agent_rules.py` and `tests/fixtures/agent_rules/`
  (synthetic repository);
- `docs/decision-history-import.md`.

Configuration is runtime only (`REGISTRY_AGENT_RULES_REPOS`,
`REGISTRY_AGENT_RULES_HOOK_DIR`, `REGISTRY_AGENT_RULES_MODE`); with the first
two unset the mirror is off.

## Registry tokens without a gateway (HAI-15192)

A deployment with no gateway can reach `/mcp` with an agent API key or a
token an operator mints. The contract is in `docs/mcp-standalone.md`. These
files are the intentional delta:

- `src/mira/registry/auth.py` (`mint_token`, under the same claim rules as
  verification);
- `src/mira/registry/agent_keys.py` (new: SHA-256 digests of agent API keys,
  read from `REGISTRY_AGENT_API_KEYS_FILE` on each request; agent entries only);
- `src/mira/registry/token_api.py` (new: `POST /api/registry/token`, which
  mints a 15-minute HS256 agent token with `REGISTRY_JWT_SECRET`; 404 unless
  the keys file is set) and `src/mira/registry/__init__.py` (mounts it);
- `src/mira/dashboard/auth.py` (lets `POST /api/registry/token` through to the
  route, which authenticates the key itself; no other route accepts the key);
- `src/mira/cli.py` (`mira registry mint-token`);
- `docs/mcp-standalone.md`, `.env.example`;
- `tests/test_registry_token.py`.

`repos` on a key is validated and kept but is not a token claim, and `/mcp`
does not enforce it.

## Dashboard sign-in and branding

The dashboard's deployment-configured sign-in uses
`src/mira/dashboard/google_auth.py` and, for Identity-Aware Proxy (HAI-15680),
`src/mira/dashboard/iap_auth.py`, with routing, session checks and identity
storage in `src/mira/dashboard/auth.py` and `src/mira/dashboard/db.py`.
`docs/sign-in.md` documents the provider settings and
`tests/test_google_dashboard_auth.py` and `tests/test_iap_dashboard_auth.py`
cover sign-in. Dashboard requests go through `apiFetch` in
`ui/mira/src/lib/api/http.ts`, which handles IAP session expiry. The browser branding
uses the Kory assets in `ui/mira/public/`, visible text and sign-in under
`ui/mira/src/`, and metadata in `ui/mira/index.html`. The OpenAPI titles live
in `src/mira/dashboard/api.py` and `src/mira/platforms/server.py`.
`scripts/audit_public_image.py` lists the Kory assets as build inputs.

## Idle MySQL connections and database-only state (HAI-15193)

Configuration and database code only:

- `src/mira/db/mysql.py` (fork-owned): a statement that finds the connection
  lost outside a transaction reconnects once, applies the session settings
  again and is retried. It raises inside a transaction or while a
  `pg_try_advisory_lock` lock is held.
- `src/mira/db/postgres.py`: a store-level retry does not reconnect after
  the MySQL connection refused to (transaction or session lock).
- `src/mira/db/health.py` (new): the `/health` probe keeps one connection of
  its own and reuses it.
- `src/mira/platforms/server.py` (one line): the health check imports its
  connection from `mira.db.health`. The registry test's `server.py` cap moves
  by exactly those 2 lines, to 31.
- `src/mira/dashboard/db.py`: the `relationship_overrides` and `custom_edges`
  tables and their methods, and the one-time copy of a local file.
- `src/mira/index/relationships.py`: with a server `DATABASE_URL`,
  overrides and custom edges go to the application database and
  `_relationships.db` is not created. An existing file is copied in once,
  while both tables are empty, and is left in place.
- `tests/test_mysql_reconnect.py`, `tests/test_relationship_overrides_db.py`
  and health tests in `tests/test_webhooks.py`.

## PR review progress after a dropped file (HAI-15305)

Reviewed and skipped paths accumulate across review passes, while
`total_paths` is the latest diff. A file a later push removed must not leave
the progress incomplete with nothing left to review.

- `src/mira/dashboard/db.py`: `PRReviewProgress.within_total()` keeps only
  reviewed and skipped paths that are in `total_paths`. A loaded row passes
  through it, so a row stored before this change heals on read, and
  `is_complete` means every path in `total_paths` was reviewed or skipped.
- `src/mira/auto_review/activity.py`: automatic reviews store that progress.
- `src/mira/core/engine.py` (one line): the legacy reviewer stores that
  progress. The registry test's `engine.py` cap moves by exactly those 2
  lines, to 141.
- Regression tests in `tests/test_auto_review_activity.py` and
  `tests/test_engine.py`.

## Agent discovery and messaging (HAI-15309)

A live session registry, an addressed inbox, and an authenticated receive
stream for CLI sessions. The contract is in `docs/agent-network.md`. The
delta stays inside the fork-owned `registry` package, one migration, and
dashboard pages. No upstream file is edited.

- `src/mira/registry/agent_network.py` (new): sessions, leases and fencing,
  expiry, the inbox, idempotent sends and acknowledgements, the recipient
  policy, and the eight MCP tools;
- `src/mira/registry/agent_stream.py` (new): the `/mcp/agent-stream`
  WebSocket;
- `src/mira/registry/agents_api.py` (new): `/api/registry/agents` and
  `/api/registry/agent-settings`;
- `src/mira/registry/migrations/013_agent_network.sql` (new): five additive
  tables;
- `src/mira/registry/mcp.py` (tool list and dispatch) and
  `src/mira/registry/__init__.py` (mounts the two routers);
- `ui/mira/src/pages/agents.tsx`, `ui/mira/src/pages/agent-settings.tsx` and
  `ui/mira/src/lib/api/agents.ts` (new); `ui/mira/src/App.tsx` (two routes)
  and `ui/mira/src/components/dashboard/layout.tsx` (the Agents item, and a
  Settings group that members see with only Agent Settings);
- `docs/agent-network.md`;
- `tests/test_agent_network.py` and the tool list in
  `tests/test_decision_registry.py`.

`src/mira/platforms/server.py`, `src/mira/core/engine.py` and
`src/mira/dashboard/auth.py` are unchanged. The stream lives under `/mcp`, so
the dashboard middleware does not see it, and it authenticates the registry
JWT itself.

## MCP decision and work guidance (HAI-16170)

The `/mcp` server tells a client with no repository file or hook how to look
up and record decisions and work. The reviewer and MCP clients share one
versioned package, and the reviewer's prompt is unchanged.

- `src/mira/registry/guidance.py` (new): loads the package and builds the
  `guidance` summary of a repository-scoped `get_context` answer;
- `src/mira/registry/decision_review/v1/`: `approval.md`, `mcp.md` and
  `operations.json` (new); `review.md` includes `approval.md`;
- `src/mira/registry/mcp.py` (instructions, tool descriptions, `get_context`
  and `put_work`), `src/mira/registry/service.py` and
  `src/mira/registry/api.py` (repeated and racing work creates, and links);
- `scripts/audit_public_image.py` (the two new text files);
- `docs/mcp-standalone.md`, `docs/decision-search.md` and
  `tests/test_mcp_guidance.py`.

No table, migration or permission is added.

## Workstation directory and remote starts (HAI-15930)

Registered workstations with presence, start requests an owner or an
administrator sends to a workstation, and the Agents page grouped by
workstation. The contract is in `docs/agent-network.md`, "Workstations and
remote starts". The delta stays inside the fork-owned `registry` package, one
migration, and dashboard pages. No upstream file is edited.

- `src/mira/registry/workstations.py` (new): registration and the
  per-workstation secret, presence, association tokens, start requests,
  their audit, and the `register_workstation` MCP tool;
- `src/mira/registry/workstation_stream.py` (new): the
  `/mcp/workstation-stream` WebSocket;
- `src/mira/registry/migrations/023_workstations.sql` (new): three additive
  tables and two columns on `registry_agent_sessions`;
- `src/mira/registry/agent_network.py`: the optional `workstation_association`
  and `launch_request` on registration and renewal, and `workstation_id` on
  each listed session;
- `src/mira/registry/agents_api.py`: `workstations` in the directory, and the
  two start-request routes;
- `src/mira/registry/mcp.py` (tool list and dispatch) and
  `src/mira/registry/__init__.py` (mounts the router);
- `ui/mira/src/pages/agents.tsx`, `ui/mira/src/pages/agents-model.ts` (new)
  and `ui/mira/src/lib/api/agents.ts`;
- `tests/test_workstations.py`, `ui/mira/src/pages/agents.test.tsx`, and the
  tool lists in `tests/test_decision_registry.py` and
  `tests/test_decision_wording.py`.

Every new field is optional: a client that sends none of them registers and
is listed as before.

### Account headroom and personal reserve (HAI-16421)

An optional account report on the check-in and a personal reserve, shown to the
owner and administrators. The contract is in `docs/worker-pool-headroom.md`. No
upstream file is edited.

- `src/mira/registry/workstation_pool.py` (new): report validation, storage,
  the reserve and who may read them;
- `src/mira/registry/migrations/035_workstation_pools.sql` (new): one additive
  table;
- `src/mira/registry/workstations.py`, `workstation_stream.py` and
  `agents_api.py`: the check-in field, two directory flags and two routes;
- `ui/mira/src/pages/agents-pool.tsx` (new), `agents.tsx`, `agents-model.ts` and
  `ui/mira/src/lib/api/agents.ts`;
- `tests/test_workstation_pool.py` (new) and `ui/mira/src/pages/agents.test.tsx`.

### One worker pool (HAI-16422)

Reviews and dispatched tickets go to the workstation with the most account room.
The contract is in `docs/worker-pool.md`. One upstream file is edited.

- `src/mira/registry/worker_pool.py` (new): the choice, the rules for personal
  workstations and the saved GitHub logins;
- `src/mira/registry/migrations/036_worker_pool.sql` (new): two additive tables
  and one column;
- `src/mira/auto_review/store.py`, `routes.py`, `runner.py` and
  `reviewer_routing.py`: claims by workstation, the hand-back route, the saved
  pull request author and the model choices;
- `src/mira/registry/ticket_dispatch.py`, `ticket_api.py` and `agents_api.py`:
  dispatch through the pool and the login routes;
- `src/mira/dashboard/auth.py` (upstream): a workstation token opens the review
  work routes;
- `tests/test_worker_pool.py` (new), `tests/test_ticket_dispatch.py`,
  `tests/test_auto_review.py` and `tests/test_registry_migrations.py`.

## Personal decisions (HAI-16644)

A Personal decision is read only by its owner and by dashboard admins. The
contract is in `docs/decision-scope.md`. The change stays inside the fork-owned
`registry` package, one migration, and fork-owned dashboard files. No upstream
file is edited.

- `src/mira/registry/access.py`: the one rule, in SQL and in Python.
- `src/mira/registry/migrations/051_personal_scope.sql` (new): one additive
  column per record table.
- `src/mira/registry/service.py`: writes set the owner, conflict checks keep
  Personal and shared decisions apart, and `set_scope` corrects a scope.
- `src/mira/registry/api.py`: the `scope` filter and the correction route.
- `ui/mira/src/pages/decisions.tsx` and
  `ui/mira/src/components/dashboard/decision-detail.tsx`: the label, the filter
  and the correction control.
- `tests/test_registry_personal_scope.py` (new): one privacy test per read path.

Older decisions (HAI-16649) are marked by an operator command that nothing else imports.
The contract is in `docs/personal-scope-backfill.md`. No upstream file is edited.

- `src/mira/registry/scope_backfill.py` (new): questions, preview, report, apply and undo.
- `src/mira/registry/scope_report.py` (new): what a report says, for the command and the page.
- `src/mira/registry/scope_review.py` and `migrations/056_scope_backfill.sql` (new): the stored
  preview, and an owner's answer to it (HAI-16990).
- `src/mira/registry/import_work.py`: admits that sort, and hands a prompt out only while its
  decisions are shared and read the same.
- `src/mira/registry/api.py` and `ui/mira/src/pages/decision-scope-review.tsx` (new): the
  owner's review above the filters of the Decisions page.
- `src/mira/registry/scope_approval.py` (new): the texts that an owner's approval must say.
- `src/mira/registry/service.py`: `set_scope`, `backfill_scope` and `undo_backfill_scope`
  share one write. The last two need the owner's recorded approval.
- `tests/test_scope_backfill.py` and `tests/test_scope_review.py` (new).

## Decision wording privacy (HAI-15390)

A decision's hand-typed wording reaches only the person who typed it. Each
decision shows a plain title and summary, then one original wording. The
contract is in `docs/decision-wording.md`. The change stays inside the
fork-owned `registry` package, one migration, and fork-owned dashboard files.
No upstream file is edited.

- `src/mira/registry/wording.py` (new):
  - classification;
  - who reads what;
  - scrubbing a bot's quotes of a person;
  - `Redactor`, which presents any registry payload to one reader.
- `src/mira/registry/migrations/017_decision_wording.sql` (new): four additive
  columns.
- `src/mira/registry/tables.py`: the columns.
- `src/mira/registry/split.py`: copied rows start unclassified.
- `src/mira/registry/__init__.py`: the jobs classify in batches.
- `src/mira/registry/api.py`: `PresentedRoute`.
- `src/mira/registry/mcp.py`: every tool result.
- `src/mira/registry/service.py`:
  - writes are classified;
  - search matches only readable text;
  - review hits quote no hand-typed words.
- `src/mira/registry/imports.py` and `session_history.py`: classification, and
  offered-option answers.
- `src/mira/registry/prompt.py`, `conflicts.py`, `owner_corrections.py`,
  `review_decisions.py` and `questions.py`: text that leaves the service.
- `ui/mira/src/components/dashboard/decision-detail.tsx`,
  `ui/mira/src/lib/decision-format.ts`, `ui/mira/src/lib/api/registry.ts`,
  `ui/mira/src/pages/decisions.tsx`, `ui/mira/src/pages/work.tsx` and
  `ui/mira/src/pages/registry.tsx`: the page sections.
- `tests/test_decision_wording.py` (new) and the existing tests that read a
  person's record as someone else.

HAI-15470 keeps opening a decision fast at registry scale, with the same
privacy rules:

- `wording.py`: the six-word index updates row by row, and `scrub` looks runs
  up without copying the index.
- `wording.py`: the index holds runs as hashes in one dict of numbers (HAI-16787), so
  full garbage collections do not visit them.
- `__init__.py`: the index is built at startup.
- `ui/mira/src/lib/decision-format.ts` (`previewOf`): the decision panel shows a
  clicked row's plain title and summary while the full record loads. The page
  that read the row passes it in, for the signed-in account only, with every
  original-wording field removed.
- The UI files above mark an unwritten plain title or summary as a
  placeholder.

## One review route (HAI-15612)

The owner ruled on the two review routes, in the owner's words: "The fact
that there are two paths to post a review is a major problem. This could
never possibly work correctly." Every pull request review is now finished by
`mira.core.review_finish.finish_review` and posted by
`mira.review_publish.publish_review`; see `docs/review-pipeline.md`. One route
means `review_pr` loses its own body and post code, so the fork delta in
upstream files grows. The registry test's `engine.py` cap moves to 633, one
past the measured 632 (238 insertions, 394 deletions). The gate review then
asked `_walkthrough_extras` to close the relationship store in a `finally`;
`engine.py` measures 633 (239 insertions, 394 deletions) and the cap moves to
634.

Upstream code removed or emptied, where the next upstream refresh should
expect merge conflicts:

- `src/mira/core/engine.py`:
  - `compose_pr_description` moved to `mira.review_publish` (still importable
    from `engine.py`);
  - `_clamp_confidence_to_findings` removed (now
    `review_finish.clamp_confidence`);
  - `_diff_line_map` and `_drop_unanchorable_comments` removed (findings
    outside the diff move into the review body through `finish_review`);
  - `ReviewEngine._post_placeholder_comment` and
    `ReviewEngine._format_failure_notice` removed;
  - `ReviewEngine.review_pr`: the placeholder comment, the in-progress
    walkthrough callback, the failure-notice update, the unanchored-comment
    drop, the confidence clamp, the walkthrough comment post, the PR
    description update and the `provider.post_review` call are replaced by one
    `publish_review` call on the reviewed commit. The blast-radius block moved
    into the new `ReviewEngine._walkthrough_extras`;
  - `ReviewEngine._review_diff_pipeline`: the `on_walkthrough_ready`
    parameter and its notify task are removed;
  - `ReviewEngine.review_diff` runs `finish_review`.
- `src/mira/providers/base.py`, `github.py`, `gitlab.py` and `forgejo.py`:
  `post_review(pr_info, rendered)` only transports a `RenderedReview`. The
  body-building code (summary heading, check-status stripping, key issues,
  model footer) is removed from each. Fallbacks changed too:
  - `github.py`: a rejected batch review no longer posts one comment per
    finding; it posts one body-only review on the same commit with every
    finding, and raises if that fails;
  - `gitlab.py`: discussions take base, start and head SHAs from the one MR
    diff version whose head is the reviewed commit (new
    `_reviewed_diff_refs`); with no such version every finding goes in the
    note. The review note is written before the discussions, and a retry
    skips the token user's own identical notes (new `_posted_marks`). A failed note write,
    or a finding whose plain-note fallback fails, now raises;
  - `forgejo.py`: a rejected review is retried once as a body-only review on
    the same commit, replacing the per-comment conversation fallback;
  - `github.py` gains `get_review_body`, which the gate reads when it adopts
    a review already on the pull request.

Fork-owned: `src/mira/core/review_finish.py` and `src/mira/review_publish.py`
(new), `src/mira/auto_review/poster.py`, `src/mira/review_api/runner.py`,
`src/mira/review_api/snapshot.py`, `src/mira/core/review_entrypoints.py`,
`tests/test_review_route.py` and `tests/review_render.py` (new).

## Work page speed, markdown and editing (HAI-15569)

Fork-owned, with no upstream drift:

- `src/mira/registry/service.py`: a ticket's page reads its links and linked
  records in a fixed number of queries (`_linked_all`, `_get_many`, batched
  `_evidence_for`); related tickets carry the list's row fields; the list's
  status order works out the status group once per row, and its last page
  needs no count query. `edit_work_text` saves a person's edit of a ticket's
  title and description. Work filed here is stored here. A ticket copied from
  Linear is a dual write: checked against Linear's current text, written to
  Linear first, and stored only once Linear accepts it, as Linear stored it.
  Each edit leaves a `registry` / `work_edit` source revision naming the
  editor. Work from any other source is edited at its source.
- `src/mira/registry/linear.py`: `LinearIssueWriter` reads one issue's title
  and description and sends `issueUpdate` with only those two fields, once,
  with no retry. `LinearClient.query` stays read-only.
- `src/mira/registry/model.py`: `EditConflict` and `SourceWriteFailed`.
- `src/mira/registry/api.py`: `PUT /api/registry/work/{id}/text` (409 with
  the current text, 502 when Linear refuses or is not configured).
- `ui/mira/src/components/dashboard/markdown.tsx` (new): sanitized markdown
  with GitHub tables and task lists, and mermaid diagrams loaded on demand
  with `securityLevel: "strict"`.
- `ui/mira/src/components/dashboard/work-row.tsx` and
  `ui/mira/src/lib/work-format.ts` (new): the Work list's row, shared by a
  ticket's Relations.
- `ui/mira/src/pages/work.tsx`: markdown descriptions and comments, the raw
  markdown editor, grouped Relations, and no list read on a ticket's page.
- `ui/mira/vitest.config.ts` and `*.test.tsx` (new): the UI's tests, run by
  `npm test` in CI.
- `scripts/bench_work_page.py` (new): times the Work page reads on a synthetic
  database.
- `tests/test_work_edit_and_speed.py` (new).

## Decision checks have a switch

With the switch on, which is the default, a real, large conflict, unrequested behavior or a
protected rule holds work. A gap never does. With it off, no decision check holds up work a
person asked for. The exceptions are below.

- `src/mira/decision_checks.py` (new): `KORY_SOURCE_DECISION_CHECKS`, on by default. `off`
  turns the checks that hold work into notes, in the server, the hooks and the review printer.
  See `docs/decision-checks-on.md`. The points below describe `off`.

- `src/mira/registry/screening.py` (new): a judge answers fixed steps about each conflict,
  and `screen` turns them into `note`, `ask` or `stop`. Only a rule on production data
  approval, access control or secrets, an explicit prohibition of the exact action, or a
  check the operator listed in `human_decision_checks` stops work. Migration 055 keeps outcomes and answers.
- `src/mira/registry/text_checks.py`: an optional report on at most the 24 closest
  decisions. A conflict that screening makes a note is no retained finding.
- `.agents/hooks/kory-source/`: the guards on installed files, `gh` body files, and questions
  asking for a decision's scope refuse in both switch positions. With `off`, the other hooks
  only write to `notes.jsonl`.
  With the switch on, `text_checks.py` also refuses a plan, a ticket or a coordinator's message to
  a worker while its check has a finding. A message with a gap goes on, with a note and a log
  line. Tests: `tests/test_shared_worker_messages.py` (new).
- `src/mira/registry/review_decisions.py` and both copies of `decisions-summary.mjs`:
  only a stopping row is a Blocker. A major change nobody asked for is a note, a smaller addition is nothing, and a conflict
  that is not real or not large does not print. One line says when a conflict was not screened. `core/attention.py` makes a finding whose
  point is a missing decision a note too. Prompts, rules and skills tell the agent to record
  its assumption and go on.
- `src/mira/registry/review_confirmations.py` (new): what people already said yes to for a
  pull request, which the review reads first.
- `src/mira/registry/decision_carry.py` (new): a settled or open decision finding keeps its
  state on a later version while the text of its lines does not change.
  Test: `tests/test_one_yes_settles.py` (new).

Tests: `tests/test_decision_checks_on.py`, `test_shared_text_checks_on.py` (the default),
`test_conflict_screening.py`,
`test_filing_replay.py` (new) and the tests of each file above.

## Required decisions block the merge

A finding that cannot proceed without a person's decision is a Blocker. The
`decision_required` mark is set only for a check that the operator listed in
`human_decision_checks`, and for a decision row judged `contradicted-without-approval`
whose screening stops work, at the confidence the reviewer gave that
row (none given is shown as "not given", never made up). All take one path: a Blocker never
turned into a HUMAN ATTENTION note and never dropped by the noise filter, the
dedupe or the critic. Its posted text never opens a line with
`HUMAN ATTENTION:`, a legacy decision-row title or the FYI line, and it shows
its finding id and the reviewer's confidence. The reviewer prompt, the
security and repository-check prompts and the tool schema say that
HUMAN ATTENTION is information that does not block. A model can set
`decision_required` only while the decision checks are on. A finding whose only reason is that no
decision exists is then marked `decision_missing` and is a Warning, never a Blocker. With the checks off it is a note.
Only the general and dependency reviews read that mark: a security finding, a defect and a
repository rule keep their severity, and `decision_required` wins over it. It is not for a major change
nobody asked for: the decision review names that in `major_change`, and it is a Blocker while the checks are on. One with no diff line is posted on the nearest changed line of its
file, else the first changed line of the diff, and names its true place.
Informational notes and ordinary findings are unchanged. A check that did
not finish posts only the contradictions it proved. The packaged printer also
writes a stopping row as a Blocker, for a review that posts one body; the automatic
review drops that text and posts it once, inline.

Each required finding has a finding id fixed before anchoring (two findings
on one line stay distinct; an exact duplicate gets a derived id), printed as
`rdf_…@<head commit>` so a citation names one reviewed head and never
carries to another, and a disposition bound to that head: `open`, `needs_owner` or
`resolved_by_decision` with the decision id. Every posted one is recorded,
inline (by comment id) or in the review body (by review id), and so is every
review-API job's. A citation is a reply on the inline comment, or a pull
request comment naming the finding id, that tags the reviewer with a decision
id and a reason. It is judged under the existing standard: a live record a
person made (`authority/1` `explicit_human`; an agent's record never
approves), judged as `changed-with-approval` with human approval (never
guessed), with a literal quote of the record. The record need not name the exact
case: the same choice for a neighbouring case, or its stated reason, settles the
finding too. A record on another choice does not. A refusal names the part that
stays open. If it is accepted, the finding is resolved on that head,
in every role's record of it. Then it is published in order: the finding's
badge (its comment, or its text in the review body), then the gate commit
status. Every write for one head runs under one publication lock (table
`auto_review_publication_locks`, a lease a heartbeat renews), so two writers
never interleave a review-body edit or a status post. Each GitHub call keeps
the hold until it really finishes, even when its writer is cancelled, and
checks the hold before and after. A call that finished after its writer lost
the hold marks the head in the same table; the next holder (a reply or the
sweep) then re-applies every resolution on the head from the stored records.
The mark stays until GitHub confirms both the body and the gate status; a
failed or interrupted repair keeps it (with backoff), and a repair clears only
the mark it read, never a newer one. The sweep posts with the head's stored
GitHub installation, not a review-API record's. The review body is rewritten
from GitHub's current text and read back, and a finding is marked published
only when GitHub shows its resolution. The status counts a finding as cleared
only once its badge shows it, with counts from the head's current gate review
(the one its gate request posted). A failed or locked-out step is retried by
the auto-review worker's sweep (with backoff) and by any later reply on the
finding. The review API applies accepted
resolutions on the exact head when a job is read, and `mira review-gate --job`
re-reads a finished job; a resolved finding stops counting, and any other
Blocker still does.

Storage is one table, `auto_review_dispositions`, plus the publication lock
table, both created idempotently by `AutoReviewStore` like its other tables: `auto_review_requests` keeps one row
per head and role and clears its result on post, `review_api_jobs` is written
once per job, `feedback_events` has no head or decision id, and the registry
takes no review-time records.

Known gaps, outside Kory Source: a diff with no right-side line (deletions
only, binary) leaves the finding in the review body, where a merge gate that
reads inline comments only does not count it; and a resolved finding does not
raise the posted review's confidence score.

Fork-owned: `src/mira/registry/required_decisions.py` (new),
`src/mira/registry/review_decisions.py` (contradicted rows become required
findings; `file_anchor` and `confidence` in the row schema),
`src/mira/core/attention.py`, `src/mira/core/review_finish.py`,
`src/mira/core/repository_checks.py`, `src/mira/auto_review/poster.py`,
`store.py` and `runner.py` (the resolution sweep),
`src/mira/review_api/runner.py` and `gate_client.py`,
`src/mira/dashboard/routers/reviews.py`, `src/mira/cli.py`
(`review-gate --job`), `tests/test_required_decisions.py` (new).

Upstream files touched, and why:

- `src/mira/models.py`: `ReviewComment.decision_required`, `decision_id`,
  `decision_key` and `decision_basis`.
- `src/mira/llm/tool_schemas.py`, `src/mira/llm/prompts/templates/review.jinja2`,
  `security_review.jinja2`, `repository_checks.jinja2`: the reviewer marks a
  finding `decision_required`; HUMAN ATTENTION is information only.
- `src/mira/llm/response_parser.py`: a required finding is kept whatever its
  place; `finish_review` anchors it.
- `src/mira/core/engine.py`: one import and two lines keep required findings
  out of the noise filter, dedupe and critic. The registry test's cap moves to
  651.
- `src/mira/providers/formatting.py`, `src/mira/providers/review_anchors.py`:
  a required finding prints the Blocker badge, its head-bound reference,
  confidence and how to clear it, never the information-note line
  (`format_comment_body` and `unanchored_section` take the reviewed head).
- `src/mira/providers/github.py`: `update_review_comment` and `update_review`.
- `src/mira/platforms/github/webhook.py`: a reply on a recorded required
  finding, or a pull request comment naming a recorded finding id, goes to the
  citation judge instead of reject, free-form reply or a command; a coding
  agent's bot may send one.

## Datadog tracing (HAI-15934)

Opt-in Datadog APM and Database Monitoring propagation. `MIRA_DATADOG_TRACING`
turns it on at run time; unset, `ddtrace` is never imported and every helper
is a no-op. The image carries no Datadog setting. `docs/datadog-tracing.md`
describes what is traced and what leaves the process.

Fork-owned files, new or changed:

- `src/mira/tracing/datadog.py` (new): the switch, the fixed span names and
  tags, the allow-list filter every exported span passes through, span links
  for work that outlives its request, log and `route_timing` correlation.
- `src/mira/registry/db.py`: spans for waits on the connection lock, the
  reader pool and advisory locks.
- `src/mira/registry/__init__.py`: one trace per background registry job and
  one span per stage. `src/mira/registry/mcp.py`: one span per tool call.
  `linear.py` and `github_history.py`: one span per import stage. Every
  `python -m mira.registry.<module>` command runs as one trace.
- `src/mira/dashboard/route_timing.py`: trace and span ids on the timing line,
  the `X-Trace-Id` response header, and the request trace named by its route
  template. The six contract fields are unchanged.
- `src/mira/auto_review/runner.py`, `store.py`, `worker.py`,
  `src/mira/review_api/executor.py`, `store.py`,
  `src/mira/platforms/repository_work.py`: queue wait and execution spans, and
  the link from a queued job or webhook task back to its request.
- `tests/test_datadog_tracing.py`, `tests/datadog_scenarios.py` (new),
  `docs/datadog-tracing.md` (new).

Upstream files touched, and why. This is outside the fork-delta policy above
and is recorded here as intentional delta; each edit is a few lines that do
nothing while tracing is off:

- `src/mira/db/postgres.py`: `connect`, `reconnect` and the retrying cursor
  open a span. Every server-database store goes through these three, so the
  connection and reconnect spans are written once.
- `src/mira/cli.py`: `serve` starts tracing before its imports open database
  connections; `index-repos` and `backfill-contributors` run as one trace.
- `src/mira/dashboard/api.py`, `src/mira/dashboard/routers/admin.py`,
  `repos.py`: the backfill and indexing tasks a request starts run as their
  own linked trace. `api.py` also exposes `X-Trace-Id` to the dev origins.
- `pyproject.toml`, `uv.lock`: `ddtrace==4.17.3` in the `serve` extra.
  Image installs resolve from wheel metadata. Reverify the native extension
  against the public image audit before changing the pin.

## Review preparation and registry latency (HAI-16065)

Review preparation reads index data and rules on a dedicated two-thread
executor in `mira.registry.review_context`. The engine calls it before
chunk review, and provider requests still run asynchronously on the request
loop. The review looks up inbound cross-repository references for the reviewed
repository and retains the existing prompt sample order.

The engine's drift cap moves to 735 to account for removing the inline
context and rule blocks. The index store and relationship resolver expose
the review's scoped lookup. Vulnerability polling moves database work off the
request loop and serializes poller write stages. The registry question stages
and review preparation emit fixed-name spans, and the loop watchdog records a
bounded stack sample without local values when a stall crosses the threshold.

## GitHub check for each review (HAI-16341)

- `src/mira/auto_review/review_check.py` (new): maps `commit_statuses` to one
  check run per commit and publishes differences from the executor loop.
- `src/mira/auto_review/store.py`: one additive table, `auto_review_checks`.
- `src/mira/platforms/github/auth.py`: `app_headers` for requests as the App, and
  `forget_installation_token`, because a token keeps its old permissions.

## Base path (HAI-16149)

An optional `BASE_PATH` lets one image run under a URL prefix such as
`/source`. Unset, nothing changes.

- `src/mira/base_path.py` (new): prefix normalization, the middleware that
  strips the prefix from requests and adds it to redirects, and the prefixed
  page shell and stylesheet routes.
- `src/mira/platforms/server.py` (4 lines): reads the setting and calls
  `install_base_path` before the static mount. The registry test's `server.py`
  cap moves by exactly those 4 lines, to 35.
- `src/mira/dashboard/auth.py`: the session cookie takes the prefix as its path.
- `ui/mira`: the page reads `window.__BASE_PATH__`; the server fills it in.

## Page shell revalidation (HAI-16176)

A browser could reuse a saved page shell after a release and open the previous
dashboard in a new tab. The shell now carries `Cache-Control: no-cache`. Assets,
API answers, docs, redirects and errors keep their own headers.

- `src/mira/registry/shell_cache.py` (new): marks a 200 HTML answer from the
  dashboard's catch-all page route, named by `mira.dashboard.route_timing`.
- `src/mira/registry/__init__.py`: `install` adds it. No upstream file changes.
- `tests/test_shell_cache.py` (new): with and without a base path.

## Session renewals off the shared lock (HAI-16455)

A renewal waited for every registry write in its process, and for the ownership
lock of a save in any process.

- `src/mira/registry/agent_network.py`: `renew_alone`, one conditional update on
  a connection of its own; the single-session read checks the deadline.
- `src/mira/registry/mcp.py`: renewals and their replies run on two threads of
  their own.
- `src/mira/registry/__init__.py`: the job that cleans up expired sessions.
- `src/mira/registry/db.py`: `sibling`, a second connection that skips the
  schema step. No upstream file and no schema changes.

## Polling loops off the shared threads (HAI-16463)

Requests waited for a thread while stream and review polls held the shared pool
and queued for one connection.

- `src/mira/poll_threads.py` (new): two threads for stream polls and two for
  review calls that wait for a seat.
- `src/mira/registry/agent_stream.py`, `src/mira/registry/workstation_stream.py`
  and `src/mira/auto_review/runner.py`: their loops poll there.
- `src/mira/registry/call_timing.py` (new): the `mcp_call` line of a slow or
  refused MCP call, written by `src/mira/registry/save_budget.py`.
- `src/mira/registry/mcp.py`, `src/mira/registry/questions.py` and
  `src/mira/registry/db.py`: the waits and steps it reports. No upstream file and
  no schema changes.

## Broad questions in small pieces (HAI-16656)

One broad source question copied its whole answer as JSON in one step, which held
up every other request.

- `src/mira/registry/answer_copy.py` (new): copies and measures an answer in small
  pieces, with a source's repeated rows held once.
- `src/mira/registry/compact_results.py`, `src/mira/registry/questions.py`,
  `src/mira/registry/mcp.py` and `src/mira/registry/wording.py` use it. No upstream
  file and no schema changes.

## Lock waits off the shared connection (HAI-16517, HAI-16536)

A write that waited for a lock held the connection that every other registry
call of its process needs.

- `src/mira/registry/busy.py` (new): `RegistryBusy`, and how long a caller tries
  again. `src/mira/registry/db.py` limits each lock wait and starts a refused
  transaction again; it also skips indexes that exist, whose check locks a table.
- `src/mira/registry/repository_scope.py`: record writers share a new ownership
  lock. A repository switch takes it alone, and the former lock too, for writers
  on an older release.
- `src/mira/dashboard/repository_scope.py` and
  `src/mira/dashboard/routers/repos.py`: the switch tries, and holds nothing
  between two attempts.
- `src/mira/registry/service.py`, `src/mira/registry/realization.py`,
  `src/mira/registry/__init__.py`, `src/mira/registry/mcp.py`: who tries again,
  for how long, and the "busy" answer (HTTP 503 with `Retry-After`).
- `src/mira/registry/agent_network.py`, `src/mira/registry/agent_stream.py`,
  `src/mira/registry/workstations.py`, `src/mira/registry/workstation_stream.py`
  and `src/mira/poll_threads.py`: the streams' own connection and threads,
  polls that never wait for a second try, and the log line for slow polls.
- `src/mira/registry/provenance.py`, `src/mira/registry/imports.py` and
  `src/mira/registry/session_history.py`: quotes checked in memory, and a
  transcript that lost a deadlock stored again.
- `src/mira/db/postgres.py`: a refused lock is not a lost connection.
  `src/mira/db/mysql.py`: the same limits and errors on MySQL. No schema changes.

## Abandoned transactions and save blockers (HAI-16520)

A database session that stopped inside a transaction kept its locks until its
socket was noticed, and a save that timed out said nothing about who held it up.

- `src/mira/db/postgres.py`: every PostgreSQL connection limits how long it may
  sit idle in a transaction. `src/mira/registry/db.py` replaces one the server
  ended for that.
- `src/mira/registry/blockers.py` (new): the log line of a save that timed out.
  `service.py` calls it, and `save_budget.py` keeps the lock being waited for.
- `src/mira/registry/github_history.py` and `repository_history.py`: GitHub and
  Git are read before the page's transaction opens.
- `src/mira/registry/linear.py`: the two Linear calls of a ticket edit, made
  inside its transaction, end by wall clock. No upstream file and no schema
  changes.

## Recover pushes whose webhook was lost (HAI-16537)

GitHub does not send a refused webhook again, so the pushed commit stayed
unreviewed.

- `src/mira/auto_review/missed_pushes.py` (new): the sweep. The executor in
  `src/mira/auto_review/runner.py` starts it.
- `src/mira/auto_review/store.py`: `enqueue_head`, which the GitHub webhook and
  the sweep share, and `heads_on_record`. `enqueue_head` queues all roles in one
  transaction, so the insert of `enqueue` moved to `_enqueue`.
- `src/mira/platforms/github/webhook.py`: `_auto_review_status` calls
  `enqueue_head`.
- `src/mira/review_api/snapshot.py`: `recent_open_pulls`. No schema changes.

## Decision search in memory (HAI-16668)

- `src/mira/registry/search_postings.py` and `migrations/049_search_copy.sql` (new):
  the copy, its change log and the process that builds it.
- `migrations.py` creates the PostgreSQL part. `search_words.py` asks for the matches
  and prunes the log. `registry/__init__.py` starts and stops the copy.
- A search reads the words of changed decisions once, half of them aside (HAI-16807).
- The copy also gives the words of the best matches (HAI-16782). `search_words.py` reads
  only titles and plain texts for them. The words of changed matches after the first 500
  are a side read (HAI-16804).

## Side reads in wide decision searches (HAI-16745)

- `src/mira/registry/side_reads.py` (new): reads of a search's own snapshot on other
  pooled connections. `db.py` shares the snapshot. `search_words.py` and
  `readable_words.py` hand reads to it. A side read of match details fails at
  once if another connection waits for an exclusive lock on the tables it reads.
- `repository_scope.py`: one test clears records of repositories that are not disabled.
- `readable_words.py`: a started server also prepares the answers of those whose words a
  decision holds, for their agents (HAI-16766).

## Private wording index: cheaper check (HAI-16775)

- `src/mira/registry/wording.py`: on PostgreSQL `_stamp_sql` compares row versions
  instead of text lengths. No schema, setting or interface changes.
- `live_indexes.py`: on PostgreSQL a started server also builds
  `registry_attributions_author`, an index of only the rows that `text_stamps` reads
  (HAI-17033).

## Decision roadmap layers (HAI-16790)

What a decision is part of, and what waits on that work.

- `roadmap_read.py` and `roadmap_api.py`: `decision_context` and
  `/{key}/decisions/{ticket}/context`, with `/{key}/decision-contexts` for
  several tickets.

## Roadmap child tickets (HAI-16592)

A child of a linked ticket counts on that item.

- `src/mira/registry/roadmap_inherit.py` and
  `migrations/047_roadmap_link_time.sql` (new):
  `roadmap_work_links.linked_at`.
- `roadmap_read.py`, `roadmap_import.py` and the work packet page call or show it.

## Roadmap context of tickets, as an agent tool (HAI-16818)

- `src/mira/registry/roadmap_tools.py`: `get_roadmap_decision_contexts`, a read
  that calls `roadmap_read.decision_contexts`, as the route does.
- `src/mira/registry/roadmap_read.py`: `MAX_CONTEXT_TICKETS`, the most ticket ids
  one call of the tool or the route may name.

No upstream file changes.

## Roadmap proof and values (HAI-16535)

Proof of use and measured values sent to the Roadmap.

- `src/mira/registry/roadmap_feed.py` and `migrations/048_roadmap_feed.sql`
  (new).
- `roadmap_read.py`, `roadmap_write.py`, `roadmap_import.py`, `roadmap_tools.py`,
  `mcp.py` and `__init__.py` call it or read its columns.
- `dashboard/auth.py`: the two routes verify their own token, as

## Roadmap signals (HAI-16529)

Building and Shipped from sessions, pull requests, tickets and releases.

- `src/mira/registry/roadmap_signals.py` and
  `migrations/050_roadmap_signals.sql` (new): `roadmap_pull_requests`,
  `roadmap_pr_refs`, `roadmap_deploys`, `roadmap_pending_links` and
  `registry_agent_sessions.roadmap_item`.
- `roadmap_state.py`, `roadmap_read.py`, `realization.py`, `merge_api.py`
  (`/api/registry/observe-deploy`), `agent_network.py` and `__init__.py` call it.
- `dashboard/auth.py`: the release route verifies its own token, as
  `observe-merge` does.

## Roadmap foundation (HAI-16527)

Roadmaps, their states and their read routes, in the `registry` package.

- `src/mira/registry/roadmap_state.py`, `roadmap_import.py`, `roadmap_read.py`,
  `roadmap_api.py` (new) and `migrations/040_roadmap.sql` (`roadmap_*` tables).
- `migrations/041_roadmap_reload.sql` (new): four additive columns, so a reload
  keeps a cleared `proposed` mark and ties a decision result to its question.
- `src/mira/registry/model.py`: `reaches`, the cycle walk that `blocks` links and
  roadmap needs share. `service.py` calls it.
- `src/mira/registry/__init__.py`: mounts the routes; the hourly job writes
  snapshots.
- `ui/mira/src/pages/roadmap.tsx` (new), its menu entry and route.
- `ui/mira/src/pages/roadmap*.ts{,x}`, `roadmap.css` and
  `ui/mira/src/lib/api/roadmap.ts` (new): the Overview and Initiatives views
  (HAI-16528).

No upstream file changes.

## Keep finished answers when a review runs again (HAI-16541)

A review that went back to the queue asked its models for everything again.

- `src/mira/llm/kory.py`: `SavedAnswers` and `answer_key`. A call takes a saved
  answer to the same question before it asks.
- `src/mira/auto_review/store.py`: the `replay_key` column of `auto_review_work`,
  `keep_answer` and `kept_answers`.
- `src/mira/auto_review/runner.py`: `_review` supplies the saved answers and logs
  the counts. The decision check uses no finished answer (`beside_review` in `kory.py`).
- `src/mira/auto_review/reviewer_routing.py`: `line_excludes`.
- `src/mira/core/passes.py`: a lookup that an earlier run counted is not counted
  again.

## Keep the open calls of a restarted review (HAI-16806)

A stopping server closed the calls its reviews waited for, so the workers' answers
were refused and the next run asked again.

- `src/mira/auto_review/store.py`: the `open_key` column of `auto_review_work`,
  `open_calls`, `set_open_key`, `drop_calls` and `release_worker`. `claim_next` closes the
  calls nobody holds. `answer_work` accepts an answer while the review is queued.
  `keep_answer` saves an answer and ends its open call in one step. Every claim
  writes a new `run_id` to the review and a requeue keeps it. Only the newest run may
  change its calls or store new ones, session closes included.
- `src/mira/auto_review/runner.py`: a stopping process leaves its open calls, and
  `seat_transport` can wait for a stored call. Only the run that still has the review
  expires a call it did not take over, and it closes that call's session.
- `src/mira/llm/kory.py`: `OpenCall`. The next run asks through the call it took over
  and continues its session. A call stays open until its answer is used or rejected.
  The session id says whether the transcript already used its one reopen.
- `src/mira/auto_review/worker.py`: the local reviewer releases its calls on stop.
- `tests/test_review_restart_takeover.py`.

## Roadmap changes (HAI-16532)

The Milestones view, the work packet page and the agent tools that change a
roadmap.

- `src/mira/registry/roadmap_write.py`, `roadmap_tools.py` and
  `migrations/043_roadmap_actions.sql` (new): `roadmap_events` and additive
  columns on `roadmap_briefs`, `roadmap_initiatives` and `roadmap_user_tests`.
- `src/mira/registry/mcp.py`: lists and dispatches the roadmap tools.
- `src/mira/registry/roadmap_read.py`, `roadmap_state.py`, `roadmap_import.py`,
  `roadmap_api.py`: packet history and versions, sent-back briefs, and a reload
  that keeps what a tool changed.
- `ui/mira/src/pages/roadmap-{actions,milestones,packet}.tsx`,
  `roadmap-chat.ts` and `roadmap-packet.css` (new).

No upstream file changes.

## Roadmap Calendar, Graph and Team (HAI-16533)

- `ui/mira/src/pages/roadmap-{calendar,graph,team}.tsx`, `roadmap-graph-layout.ts`,
  `roadmap-views-model.ts`, `roadmap-views.css` and
  `ui/mira/src/lib/api/roadmap-views.ts` (new).
- `roadmap_read.py` and `roadmap_api.py`: the graph counts live sessions per box,
  team counts briefs due within 60 days, and a person's section adds their next
  items. No migration and no write.

## Database work off the event loop (HAI-16657)

The review runner and dashboard sign-in read the database in threads, so a slow
read no longer stops every other request.

- `src/mira/off_loop.py` (new): `finish` runs one step in a thread and holds a
  cancellation until the step has ended.
- `src/mira/poll_threads.py`: one thread for the runner's claims.
- `src/mira/auto_review/runner.py`, `poster.py`: every store call of a claim, a
  review and its post. `AutoReviewExecutor.stop` waits up to
  `STOP_CLAIM_SECONDS` for a claim in flight before it requeues its reviews.
- `src/mira/registry/required_decisions.py`: the reads of the resolution sweep.
- `src/mira/review_api/snapshot.py`: GitHub readers share one TLS context.

Upstream files: `src/mira/dashboard/auth.py` (the middleware's two reads),
`src/mira/dashboard/db.py` (a lock around a SQLite account write) and
`src/mira/analysis/feedback.py` (the comment read on a server database).

## Changes to another author's area (HAI-16646)

A shared decision in an area that its person did not build is held until that person
confirms it. See `docs/decision-challenges.md`.

- `src/mira/registry/challenges.py`, `area_authors.py`, `decision_notices.py` and
  `migrations/053_area_challenges.sql` (new): the held save, who the authors of an area
  are, and what the earlier author is told.
- `src/mira/registry/mcp.py`: `put_decision`, `complete_text_decision_check` and
  `resolve_conflict` carry the question. `set_area_owners` is new.
- `src/mira/registry/service.py`: `put_object` takes a confirmed save, `draft` builds a
  decision without storing it, and an answered conflict is never opened again.
- `src/mira/registry/__init__.py`: the agent clean-up job deletes a held save whose time
  is up.
- `src/mira/registry/api.py`, `ui/mira/src/pages/decision-notices.tsx` (new): the notices.

HAI-16797 holds two more changes the same way: `supersede_decision`, and a person's switch
of their own Personal decision to shared. The page's part is
`ui/mira/src/components/dashboard/scope-question.tsx` (new) and the `scope-question` routes
in `api.py`.

Upstream file: `src/mira/dashboard/db.py`. `get_user` reads one account by its id.

Plans, tickets and the shared hook follow the same rule (HAI-16647):

- `src/mira/registry/text_checks.py`: a text check adds other authors' decisions, from
  `area_authors.of_text`.
- `src/mira/registry/mcp.py`: `put_decision` without a scope saves a Personal decision.
- `.agents/hooks/kory-source/area_questions.py` (new): scope questions, and notes on
  another author's area.

No upstream file changes.

## GitHub write access for registry callers (HAI-16767)

`src/mira/registry/github_access.py` (new) checks a caller's signed GitHub
account against the repositories the corpus policy lists.

`review_api.service.start` gives it the GitHub App credentials.

Upstream file: `src/mira/providers/github.py`. `get_account_permission` returns
the account id and its permission from one answer, so a reused username is not
trusted. It asks by the repository's verified id, so a repository that takes the
name during the lookup does not answer (HAI-16796).

## Registry anchors a page at a time (HAI-16799)

`Registry.anchor_page` lets the database order and cut the anchor list.
`GET /api/registry/anchors` uses it when a caller sends `limit`, and
`ui/mira/src/pages/registry.tsx` does so once the Anchors tab is open. No upstream file
changes.

`ui/mira/src/lib/anchor-pages.ts` also reads the record on screen next to the page edge.
If a save or removal moved it, the page finds it again. One click takes at most six reads
of at most 200 records (HAI-16822).

## New tickets in both trackers (HAI-16764)

- `src/mira/registry/linear.py`: `filed_issue` checks an issue its filer passes on and maps
  it with `issue_item`, at a version below any that Linear gives.
- `src/mira/registry/service.py`, `mcp.py`: `put_work` stores it from `linear_issue`.
- `.claude/skills/work-ticket/` (was `linear`), with `scripts/file_ticket.py`, and
  `text_checks.py` of the shared hooks, which reads a run of that script as a filing.

No migration, and no upstream file changes.

## The zoomable Processes view (HAI-16815)

No upstream behavior changes. The Map page holds two views.

- `ui/mira/src/components/plan-zoom/` (new): the zoom engine. It takes a prepared node
  set and a level list and knows nothing about processes, so other planning pages can
  mount it.
- `ui/mira/src/lib/api/plan-graph.ts`, `ui/mira/src/pages/processes-model.ts` and
  `processes-zoom.tsx` (new): the planning graph read, its grouping and the ticket page.
- `ui/mira/src/pages/map.tsx`: the view switch. The Map view is unchanged and stays the default.
- `ui/mira/src/components/dashboard/nav.ts` and `layout.tsx`: the label Processes.

## The zoomable Work view (HAI-16819)

No upstream behavior changes. The Work page holds two views.

- `ui/mira/src/pages/work-zoom.tsx` and `work-model.ts` (new): the Work grouping over the
  same planning graph read and engine as Processes.
- `ui/mira/src/components/plan-zoom/time-window.tsx` (new): the finished-ticket window the
  planning views share, kept in `localStorage` as `kory-plan-window`.
- `ui/mira/src/components/plan-zoom/`: an optional `beyond` for zooming out past the root.
- `ui/mira/src/components/ui/segmented.tsx` (new): the switch, moved out of `map.tsx`.
- `ui/mira/src/pages/work.tsx`: the view switch. The list is unchanged and stays the default.
- `ui/mira/src/lib/api/plan-graph.ts`, `processes-zoom.tsx`, `work-zoom.tsx`,
  `roadmap-zoom.tsx`: Retry after a failed graph read (HAI-16929, HAI-16934).

## The Roadmap zoom view and the quiet look (HAI-16820)

No upstream behavior changes. The Roadmap page gains a Zoom view beside its other views.

- `ui/mira/src/components/plan-zoom/`: a group can be quiet (muted, with its count of older
  finished work) and can show a state word the server gave.
- `ui/mira/src/pages/roadmap-zoom.tsx`, `roadmap-zoom-model.ts` (new): the Roadmap levels.
  `zoom-older.ts` and `zoom-older-rows.ts` (new): opening older work.
- `roadmap.tsx`, `roadmap-model.ts`: the view. Overview stays the default.
- `processes-model.ts`, `processes-zoom.tsx`: the quiet look on jobs.

It uses the time window of the Work zoom view. No migration, route or write, and no
upstream file changes.

## A host can steer the zoom engine (HAI-16961)

No upstream behavior changes. No migration, route or write.

- `ui/mira/src/components/plan-zoom/`: `PlanZoom` takes `onController`, `mark`, `proposed`
  and `slot`. `proposed.ts` (new) draws proposed tickets into a node set. `legend.tsx` (new)
  is the legend, moved out of `plan-zoom.tsx`.
- `processes-model.ts`, `work-model.ts`, `roadmap-zoom-model.ts`: each node set names the
  marks it writes, for the legend.

## The zoom engine is one package (HAI-16962)

No upstream behavior changes. No migration, route or write, and no upstream file changes.
Earlier sections name these files by their old paths.

- `ui/mira/src/zoom-map/` (new): the map package's source. `engine/` is the former
  `components/plan-zoom/`. `views/` holds the Roadmap, Processes and Work zoom views, their
  models and the older-work reads, formerly in `pages/`. `index.tsx` is the public entry and
  `data.ts` the shapes of the reads a host passes.
- `ui/mira/src/pages/processes-zoom.tsx`, `work-zoom.tsx`, `roadmap-zoom.tsx`: now only mount
  the views, with Kory Source's reads (`zoom-host.ts`, new) and router link.
- `ui/mira/map-package/` (new): builds and packs `@kory-source/map` (`npm run pack:map`). It is
  not part of the image. Its theme is read from `src/index.css` at build time.

## The decision check runs beside the review (HAI-17061)

The decision check waited for every other check of a review to end.

- `src/mira/auto_review/runner.py`: `_beside` runs both parts and waits for both.
- `src/mira/registry/review_decisions.py`: `add_decision_pass` adds the check's own result.
- `src/mira/llm/kory.py`: `beside_review` keeps the check's calls apart from the review's
  saved answers and token total.
- `src/mira/llm/agentic_tools.py`, `src/mira/core/passes.py`: a search reads its files
  eight at a time. A step reads together the files that fit in the output it has left.
  The answers do not change.
- `src/mira/review_api/snapshot.py`: file history is read eight files at a time. A failed
  read ends the others.
