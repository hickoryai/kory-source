<p align="center">
  <img src=".github/assets/logo.png" alt="Mira logo" width="120" />
</p>

<h1 align="center">Mira</h1>

<p align="center">
  <strong>Self-hosted AI code review. Your code, your dashboard, your LLM key.</strong>
</p>

<p align="center">
  <a href="https://docs.miracode.ai"><img src="https://img.shields.io/badge/Docs-docs.miracode.ai-orange?style=flat&logo=readthedocs&logoColor=white" alt="Documentation" /></a>
  <a href="https://discord.gg/uEU6qvYhgm"><img src="https://img.shields.io/badge/Discord-Join-5865F2?style=flat&logo=discord&logoColor=white" alt="Join our Discord" /></a>
</p>

<p align="center">
  <a href="https://docs.miracode.ai">Docs</a> ·
  <a href="https://discord.gg/uEU6qvYhgm">Community</a> ·
  <a href="https://docs.miracode.ai/deployment"><strong>Self-Host Guide »</strong></a> ·
  <a href="#benchmark">Benchmark</a>
</p>

Self-host every feature: full review engine, codebase indexing, vulnerability scanning, custom rules, org-wide package search, dashboard, learning loop. No paid tier, no license key, no SaaS upsell.

Mira reviews your pull requests using your choice of LLM (via [OpenRouter](https://openrouter.ai), which fronts Anthropic, OpenAI, Google, DeepSeek, and more) and posts concise, actionable feedback. The noise filter, confidence clamping, and learning loop ensure you only see comments that matter. See [`FEATURES.md`](FEATURES.md) for the full surface.

## Why Teams Choose Mira

- **Model agnostic** — Run Claude, GPT, Gemini, DeepSeek, Llama, or any OpenAI-compatible endpoint: OpenRouter, vLLM, Ollama, Together, Groq, Fireworks, or AWS Bedrock direct. Per-provider quirks are config, not code, so adding a provider is a one-line entry.
- **Zero markup on LLM costs** — Bring your own key. You pay the model provider directly; Mira never proxies your spend or adds a multiplier. The dashboard shows real per-repo, per-model cost — not estimates.
- **Learns from your context** — Mira synthesizes rules from your merged PRs: rejected comments and human review patterns become team rules that shape future reviews.
- **You set the rules** — Define custom and org-wide review rules in plain language, per-repo via `.mira.yaml` or from the dashboard.
- **Privacy first** — Self-hosted by default. Diffs, indexes, review history, and CVE data live in your SQLite, Postgres or MySQL, on infra you own. No phone-home, no required telemetry, no "is this used for training?"
- **Low-noise reviews** — Confidence thresholds, dedup, a self-critique pass, and per-PR caps mean every comment is one worth reading — and Mira is the fastest tool on the public [Code Review Bench](#benchmark).
- **Catches PRs stepping on each other** — While reviewing, Mira checks the repo's other open PRs and flags merge-conflict risk and duplicate effort right in the walkthrough.
- **Indexed, cross-file context** — A full-repo code index gives the model real project context, not just the diff — plus org-wide package search and hourly OSV.dev CVE scanning across every repo.
- **GitHub, GitLab, and Forgejo** — Auto-reviews every PR and merge request and answers `@miracodeai` questions inline, with full feature parity across GitHub, GitLab, and Forgejo (incl. Codeberg). A Bitbucket adapter is next; the engine, indexer, and dashboard are provider-agnostic, so a new host is a data entry plus one provider class.
- **Self-host on day one** — Docker image with Railway / Fly.io / Render configs, SQLite, Postgres or MySQL. Every feature included.

## Dashboard

![Mira dashboard](.github/assets/Dashboard.png)

## Your data, your dashboard

Most AI reviewers are SaaS: your diffs (and often the full surrounding code) leave for a third-party server, and the only "view" you get is the comments that come back on a PR. Mira flips both halves of that:

- **Your code never leaves your infra.** Diffs, embeddings, indexes, review history, vulnerability data, all stored in your SQLite, Postgres or MySQL, on infrastructure you own. No phone-home, no required telemetry, no "is this used for training?" question.
- **The dashboard you see above is yours.** It's not a marketing screenshot of someone else's view of your code. CodeRabbit, Greptile, and similar SaaS reviewers don't expose anything like it. Mira's dashboard surfaces signals you don't get anywhere else:
  - **Org-wide package inventory**: answer "which repos use `lodash@4.17.20`?" in one query. Stack it next to your CVE feed for instant blast-radius checks.
  - **CVE alerts on every dependency**: hourly OSV.dev poll, severity + advisory link + fix version surfaced inline next to the package.
  - **Dependency + blast-radius graphs**: see exactly which files and repos depend on a symbol before you change it.
  - **Per-repo review event stream**: every webhook, every chunk, every cost figure, in one place for live troubleshooting.
  - **Cost & token telemetry**: actual spend per repo and per model, not estimates, because you control the LLM key.
  - **Review-health page**: stale/waiting PRs, a reviewer-responsiveness leaderboard, throughput trends, and rubber-stamp detection (approvals with no substantive review) — plus per-contributor analytics with a year-long heatmap and Mira's review-quality signal.
  - **Coming soon, change-frequency heatmaps**: surface the files that bug fixes keep landing on so you can target review attention.

**Kory Source: "Does PR #X override any prior decisions?"** The registry keeps the original
evidence behind each decision (exact quotes, source revisions, author, invoker and approver
with unknowns marked) and answers that question with citations, read-only, for approved
corpus readers: the dashboard's *Registry → Ask the source* tab, `POST /api/registry/questions`,
`GET /api/registry/prs/{owner}/{repo}/{number}/decisions`, or the MCP tools
`explain_pr_decisions` and `ask_source_question`. See
[docs/source-questions.md](docs/source-questions.md) and
[docs/decision-provenance.md](docs/decision-provenance.md).

Every pull request review, from the automatic gate, the CLI or a webhook, is finished
and posted through one route; see [docs/review-pipeline.md](docs/review-pipeline.md).

The optional `check_text_decisions` MCP tool checks a ticket or plan against the session
owner's recorded decisions, from any session. The submitting agent judges the comparisons and sends
its answers back with `complete_text_decision_check` on the same MCP connection.
Name a ticket and it also reports work that the owner's records on that ticket and the
tickets above it do not ask for. The result says how many decisions were compared. The shared hooks ask for it before
a ticket is filed or a plan is offered. With `KORY_SOURCE_DECISION_CHECKS=off` it is only a report (default on, see [docs/decision-checks-on.md](docs/decision-checks-on.md)). See [docs/source-questions.md](docs/source-questions.md).

If your engineering team needs answers like *"which of our repos are exposed to this CVE?"* or *"what's the blast radius of changing this function?"*, those questions stop being multi-day investigations and start being one-click dashboard pages.

## Benchmark

Mira is **the fastest tool measured** on the public [Code Review Bench](https://codereview.withmartian.com/?mode=offline), and the only one on the speed/quality Pareto frontier: every tool that scores higher on F1 takes **5–14× longer per PR**.

![Median review time per PR, Mira vs every published competitor](.github/assets/benchmark-frontier.svg)

Plotted against every published competitor on the same subset, Mira sits in the upper-left corner: everything to the right is slower; everything above it pays 5–14× the wall time for the extra F1.

![Speed vs quality: Mira on the Pareto frontier](.github/assets/benchmark-by-language.svg)

Measured on the same 50-PR offline benchmark, judged by Claude Sonnet 4.6.

| | **Mira** | Cubic-v2 | Greptile | CodeRabbit | GitHub Copilot |
|---|---:|---:|---:|---:|---:|
| F1 | **44** | 56 | 35 | 32 | 31 |
| Precision | **43%** | 50% | 32% | 24% | 24% |
| Recall | **46%** | 65% | 40% | 50% | 43% |
| Median time / PR | **~77s** | ~9m | ~5m | ~5m | ~10m |

> Methodology: scores measured against the [Martian Code Review Bench](https://codereview.withmartian.com/?mode=offline) offline dataset with Claude Sonnet 4.6 as the judge.

## Quick Start

Run Mira self-hosted to auto-review every PR and merge request and answer `@miracodeai` questions inline. GitHub (as a GitHub App), GitLab (via a group/project access token), and Forgejo/Codeberg (via an access token) are all fully supported; Bitbucket is next.

**1. Deploy** — one-click on Railway, or with Docker:

[![Deploy on Railway](https://railway.com/button.svg)](https://railway.com/workspace/templates/05874bad-2d98-43f4-aa93-332f394e9ebd)

```yaml
# mira.yaml — deployment-wide defaults. Every key is optional.
llm:
  model: "anthropic/claude-sonnet"
```

```bash
# .env — secrets only.
MIRA_GITHUB_APP_ID=123456
MIRA_GITHUB_PRIVATE_KEY="$(cat private-key.pem)"
MIRA_WEBHOOK_SECRET=your-secret
OPENROUTER_API_KEY=sk-or-...
```

```bash
docker run -p 8000:8000 --env-file .env \
  -v "$(pwd)/mira.yaml:/app/mira.yaml" \
  ghcr.io/miracodeai/mira:latest --config /app/mira.yaml
```

**2. Install the app** on your repos — every PR gets reviewed.

→ Full walkthrough: [creating the GitHub App & quickstart](https://docs.miracode.ai/quickstart) · [GitLab setup](https://docs.miracode.ai/gitlab) · [deploy options](https://docs.miracode.ai/deployment) · [choosing models, custom endpoints & AWS Bedrock](https://docs.miracode.ai/configuration/models)

### Codex CLI

If you already use OpenAI Codex locally, Mira can run reviews through the
Codex CLI instead of an HTTP API key. Authentication stays inside Codex via
`CODEX_HOME/auth.json`, created by `codex login`:

```yaml
# mira.yaml
llm:
  provider: "codex-cli"
  model: "codex-default"      # use the Codex CLI default model
  codex_home: "/run/codex"    # optional; defaults to CODEX_HOME
  codex_sandbox: "read-only"  # the only accepted sandbox policy
  codex_timeout_seconds: 900  # optional
```

The official Mira image includes a pinned Codex CLI. Mount a Codex login read-only:

```bash
docker run -p 8000:8000 --env-file .env \
  -e CODEX_HOME=/run/codex \
  -v "$HOME/.codex:/run/codex:ro" \
  -v "$(pwd)/mira.yaml:/app/mira.yaml:ro" \
  ghcr.io/miracodeai/mira:latest --config /app/mira.yaml
```

This provider does not require `OPENROUTER_API_KEY`. Mira copies only `auth.json`
from the read-only mount into a private, writable temporary Codex home for each
invocation. It launches Codex in an empty temporary workspace with a minimal
environment, disables inherited shell environment variables and user/project
rules, and enforces the read-only sandbox.
Provider choice, executable/auth paths, sandbox policy, and timeout are
deployment-only settings; repository `.mira.yaml` files cannot override them.
For one-shot `mira review` runs, `--config` is treated as untrusted by default.
An operator-owned config may opt in with `--trust-execution-settings`; never use
that flag with a repository-controlled file.

Codex CLI does not expose Mira's temperature or hard output-token controls, so
Mira disables ensemble sampling for this provider. The mounted OAuth session is
still a sensitive deployment credential: use a dedicated Codex account/session
and isolate the Mira container from unrelated host files and services.

## Configuration

`mira.yaml` (loaded via `--config`) holds deployment-wide defaults. Drop a `.mira.yaml` in any repo — or use the dashboard — to override per-repo; both deep-merge over `mira.yaml` for that repo only:

```yaml
# .mira.yaml — optional per-repo override
filter:
  confidence_threshold: 0.5  # noisier repo → lower bar
  max_comments: 10
```

→ Full schema and every key: [Configuration docs](https://docs.miracode.ai/configuration).

## Development

```bash
git clone https://github.com/miracodeai/mira.git
cd mira
pip install -e ".[dev,serve]"

# Run tests
pytest tests/ -v

# Run the regression suite (hits real GitHub + LLM, ~$1, ~3 min).
# Pinned PRs whose findings have flickered across iterations. Run before
# merging changes that touch prompts, the noise filter, or the engine.
OPENROUTER_API_KEY=... GITHUB_TOKEN=... pytest -m eval -v

# Lint
ruff check src/ tests/

# Type check
mypy src/mira/ --ignore-missing-imports
```

## License

Apache 2.0. See [LICENSE](LICENSE).

### Runtime organization configuration

The image includes no organization repository selection or deployment configuration.
Mount configuration and credentials at runtime; do not add them to the build context.
The seat worker reads its host from `KORY_SOURCE_WORKER_HOST`. Leave that variable
unset and logs, operator steps, and the admin switch stay generic
("the workstation with the logged-in router account pool"). Set it only in the
worker process environment.
Set `KORY_CODE_ROOT` there too, to the data folder of the relay on that machine, and
the worker names its workstation when it polls, so the service can rank it by that
workstation's room. There is no default: unset, the worker names none. See
`docs/worker-pool.md`.
`mira index-repos` requires one or more explicit `--repo owner/repo` arguments
(or `--repo owner/repo=/checkout` for local rename detection). A deployment that
relied on a built-in list sets `MIRA_INDEX_REPOS="owner/one owner/two"` instead;
an explicit `--repo` overrides it. Without either, the command exits with a usage error.

The optional router provider requires an explicit runtime tracing adapter selected
by `MIRA_TRACING_MODULE` (an importable module name). The shared default remains
unset. For an individual box to opt in to the bundled adapter, set
`MIRA_TRACING_MODULE=mira.tracing.otlp` only in that box's Agent Settings environment
override (or equivalent per-box runtime environment). The adapter is installed by
the `serve` extra and included in the image; bundling it does not enable it. Do not
set this override in shared deployment configuration during an individual dogfood.
A selected adapter must export
`setup_otlp_tracing(endpoint=..., service_name=..., token=..., environment=...)` and
an async `traced_llm_call`. Set `LLM_OTLP_ENDPOINT` at runtime; `token` comes from
`CLAUDE_OTEL_SHARED_TOKEN` and `environment` from `ENVIRONMENT` when set. An unset
endpoint, an unset or unimportable module, or a failing setup stops router calls
(fails closed). `MIRA_KORY_ALLOW_UNTRACED=1` remains
an explicit opt-out for environments that do not require tracing. Setup validates
exporter construction, not collector reachability; batch delivery is best effort.
Spans include prompts, responses, model and token usage; configure the collector
and its access controls for that runtime data.

Before distributing an image, run `python3 scripts/audit_public_image.py --source .`
and audit its Docker-save archive with `--image /path/to/image.tar`. The audit
checks known organization markers, internal hostnames, internal ticket IDs, credential patterns,
configuration/history and every layer, including subsequently deleted files.
It prints categories and hashed locators, never matching contents. It preserves
copyright attribution and the public repository provenance labels. Known AWS
documentation keys and two reviewed Debian libraries (exact path and SHA-256)
have narrow exceptions; a changed library requires a fresh upstream review. The
router, the agent CLI, the Node runtime and the bundled agents' native binaries
are replaced with newer versions often, so their
exception is by content instead: at each exact path, only that file's listed
reviewed strings may match a pattern, and any other match fails. The strings
are the names of an unrelated DNS library and its crates, the address the
agent CLI's updater downloads from, a run of environment-variable names that
follows a token prefix, and three runs of base64 in the Node runtime. This bounded
check supplements manual content review; it does not certify arbitrary data safe.
Audit wheel archives (`--wheel`) and generated UI directories (`--frontend`) too.
Export the effective context with `docker build --target build-context
--output type=local,dest=/tmp/public-context .` and inspect it with
`--context /tmp/public-context`; CI and both release paths run this check.
Before changing a package's visibility, audit its published history too:
`.github/workflows/registry-history-audit.yml` (manual dispatch, read-only, `packages: read`;
a release and visibility gate, separate from PR checks) runs
`scripts/audit_registry_history.py` over every active tagged and untagged version,
including every platform image and attestation manifest, config, and layer. Any
finding, unreadable version, or incomplete listing fails the run.
Its results are bounded pattern evidence, not proof that history is safe.
`.github/workflows/registry-historical-delete.yml` is a one-off, manually dispatched
removal of one hard-coded historical package that failed that audit. With no version
ids it only lists the package; a real run needs the package name typed to confirm and
the exact live version id set, and it deletes the whole package and then checks that
it is gone. A restore within GitHub's 30-day window would bring the audited contents
back.

### Database

Without `DATABASE_URL`, Kory Source keeps its data in SQLite files under
`MIRA_INDEX_DIR`. Set `DATABASE_URL` to use a shared server instead:

- PostgreSQL: `postgresql://user:password@host:5432/dbname`
- MySQL 8.0.23 or newer (8.0 and 8.4 LTS are tested):
  `mysql://user:password@host:3306/dbname`. `mysql+pymysql://` is accepted too.
  **Without TLS parameters, treat the connection as plaintext:** Kory Source
  does not require encryption, so credentials and data can cross the network
  unencrypted. Add `?ssl_ca=/path/to/ca.pem` to require TLS and verify the
  server certificate, `?ssl_mode=VERIFY_IDENTITY` to also check the host name,
  or `?ssl_mode=REQUIRED` to require encryption without verifying. `ssl_cert` and `ssl_key` add a client certificate. With
  any of these, the connection fails rather than falling back to plaintext,
  so `ssl_mode=PREFERRED` is refused. MariaDB is not supported.

The database must exist; the service creates its tables. The account needs
`CREATE`, `ALTER`, `INDEX`, `REFERENCES`, `SELECT`, `INSERT`, `UPDATE` and
`DELETE` on it. The published image includes both drivers. A source install
adds the MySQL driver with `pip install 'mira-reviewer[mysql]'`.

On MySQL, tables use `utf8mb4` with the binary `utf8mb4_0900_bin` collation,
so names, paths and keys compare case-sensitively, as on Postgres and SQLite.
Keys keep no length limit: a primary or unique key over text columns is
enforced on a hidden SHA-256 column, and lookups use a prefix index. Schema
changes that MySQL cannot run in one transaction are applied one statement at
a time and are safe to rerun after an interrupted startup. The one-off
`review-feedback repair` tool reads Postgres only.

### Route timing log

The server writes one JSON line to stdout for each HTTP request it answers, so
a log pipeline can build a request-duration metric without an agent, endpoint
or token. Cloud Logging, for example, reads the line as `jsonPayload`:

```json
{"event":"route_timing","route":"/api/registry/work/{work_id}","method":"GET","status_class":"2xx","outcome":"ok","duration_ms":12.4}
```

| Field | Value |
| --- | --- |
| `event` | Always `route_timing`. Filter on it. |
| `route` | The matched route template, never the raw path, query or ids, also for a request that sign-in refuses before it reaches the route. The single-page app's catch-all is `spa_shell`, and a path no route matches is `unmatched`. |
| `method` | The HTTP method, or `OTHER` for a nonstandard one. |
| `status_class` | `1xx` to `5xx`. A request that raised, or that sent no response, is `5xx`. |
| `outcome` | `ok`, `client_error`, `server_error`, `exception` (unhandled, still raised), or `disconnected` (the client left first). |
| `duration_ms` | A number: milliseconds from the request arriving to the response finishing. |

Static assets (`/assets/*`) and `/health` are not logged. The line is always
written and cannot change a response; a failed write is dropped. Pages of the
dashboard itself render in the browser, so a page's wait shows up as the API
routes it calls. The field set above is a contract: a log-based metric that
reads it must change with it.

### Datadog tracing

Set `MIRA_DATADOG_TRACING=1` at run time to send traces to Datadog APM and link
PostgreSQL statements to Database Monitoring. It is off by default, and the
image carries no Datadog settings: the service name, environment and Agent
address come from the standard `DD_*` variables. While it is on, the
`route_timing` line also carries `dd.trace_id` and `dd.span_id` after the six
fields above, and each timed response carries `X-Trace-Id`. See
`docs/datadog-tracing.md` for what is traced, what leaves the process, and the
effect on prepared statements.

### Automatic review throughput

Automatic reviews have no concurrency cap. The service starts every queued
head as soon as it is claimable, and the seat worker forwards every seat call
to the relay as soon as it receives it. The relay starts review calls without a
cap too. The only ordering rule is per pull request: one review per role runs
at a time, and a newer push replaces the queued head behind it.
`KORY_SOURCE_AUTO_REVIEW_CONCURRENCY` and `KORY_SOURCE_AUTO_REVIEW_CALL_CONCURRENCY`
are no longer read.

The server logs the length and age of the review queue once a minute, and one
line per finished review. See `docs/review-queue-metrics.md`.

Decision saves have fixed time limits, and each writes one line with the time of
every step. An MCP call that takes over 3 seconds or is refused as busy writes one
too. See `docs/decision-save-limits.md`.

Run one service process and one or more seat workers. A worker polls with
`POST /api/auto-review/work`, sending its in-flight work IDs in the JSON body
(`{"exclude": [...], "import_capacity": 0|1}`), so the list has no length limit.
`GET /api/auto-review/work` still serves a worker that predates the body form.
Deploy the service before upgrading/restarting the worker: an upgraded worker
needs the body form.

Several workers can poll one service without repeating work. Each worker
names itself in the `X-Kory-Source-Worker` header on every poll and answer.
The first worker to claim a seat call runs it, and no other worker is offered
that call. A claim lasts 30 seconds and each poll renews the claims of the
calls the worker lists in `exclude`, so a worker that stops polling loses its
calls after 30 seconds and another worker takes them. An answer from a worker
that does not hold the claim gets `409 work_not_pending`. The first worker to
claim a call of a head also gets that head's later calls while it keeps
polling, because a kept conversation lives in that worker's router process. A
failed call releases its head, so the retry can go to any worker. A worker
that sends no header shares one identity, `legacy`, with every other such
worker; run at most one of those.

### Kory names (formerly router-acp)

The seat provider and its settings use kory names. The older router-acp
names still work and log one deprecation warning per process. When both the
new and the old name are set, the new name wins.

| Kind | Name | Deprecated name |
|---|---|---|
| `llm.provider` | `kory` | `router-acp`, `router_acp` |
| `llm` settings | `kory_url`, `kory_token`, `kory_session`, `kory_timeout_seconds`, `kory_max_retries`, `kory_priority`, `kory_conversations`, `kory_conversation_idle_seconds` | `router_acp_*` |
| Environment | `MIRA_KORY_URL`, `MIRA_KORY_TOKEN`, `MIRA_KORY_SESSION`, `MIRA_KORY_ALLOW_UNTRACED` | `MIRA_ROUTER_ACP_*` |
| Unpinned model | `kory-default` | `router-acp-default` |
| Session export | `session_history export-kory` | `export-router-acp` |
| Error codes | `kory_*` | `router_acp_*` (stored values still read) |
| Python modules | `mira.llm.kory` (`KoryProvider`), `mira.registry.kory_export` | `mira.llm.router_acp` (`RouterAcpProvider`), `mira.registry.router_acp_export` |

### Reviewing inside the service

A review-API job submitted with `"execution_mode": "server"` runs its model
calls in the service, on the bundled router seat described below when
`llm.provider` is `kory`, or on
the configured standard provider otherwise, when
`MIRA_REVIEW_API_SERVER_EXECUTION=1`. `mira review-gate` submits such a job
for a diff and exits 0, 1 (a Blocker finding) or 2 (no verdict). See
`docs/review-api.md`. When `kory` is the provider and `LLM_OTLP_ENDPOINT`
is unset without `MIRA_KORY_ALLOW_UNTRACED=1`, the server logs one
warning at startup; each call still fails closed.

The image built by `scripts/build_reviewer_image.sh` bundles the agent CLI
(`kory`), whose built-in ACP session router runs as `kory router serve`, the
router's resource guard (`router-resource-run`), and the agents the router
launches (the Claude and
Codex ACP adapters, the Codex CLI, and the Grok CLI). When the service finds a
router configuration with at least one account, it answers seat calls itself,
beside any outside worker:

- Mount the router configuration read-only at `/root/.config/kory`. It must
  hold `router.yaml` and at least one `accounts/<agent>@<id>` entry. The older
  path `/root/.config/router-acp` is still read when `/root/.config/kory` does
  not exist, as the router itself does. `KORY_SOURCE_ROUTER_CONFIG_DIR` names
  another directory.
- Set `KORY_SOURCE_AUTO_REVIEW=1`, as for any automatic review.

With no mount, no account, or no `kory` binary, nothing starts and the
service behaves as it did before. The local reviewer is one more seat worker:
it polls the same work routes in process and claims calls under the rules
above, so an outside worker that claims a call first keeps it. It also claims
one history-import batch at a time. The standalone import settings are in
`docs/decision-history-import.md`. After three outage answers in a
row it stops claiming for 60 seconds, so another worker takes the calls.

Each call starts `kory router serve` with a small overlay on top of the mounted
configuration: automatic routing, no pre-classifier, no ticket context, and
the `review-opinion`, `review-gate` and `review-grok` routes. The prompt, the
requested model, the result fields and the failure states are the ones a
relay returns, so reviews do not depend on which worker ran them.
`KORY_SOURCE_ROUTER_OVERLAY` names a replacement overlay file. The image sets
`KORY_CREDENTIAL_REFRESH=off`, so the service never rotates the mounted
logins, and `IS_SANDBOX=1` for the Claude agent. `KORY_BIN` names another
path to the `kory` binary; `ROUTER_ACP_BIN` is read as an older name for it.
Only the router runs during a review call, not the agent CLI's own chat
session. The router and the agents
it starts get an allowlisted environment only: `PATH`, `HOME`, user, locale,
temporary-directory, XDG and CA-bundle variables, `IS_SANDBOX` and the
router's own settings, each by exact name. `LC_*` is the only prefix, and a
secret-looking name is dropped even there. The service's GitHub App key, webhook secret, database address
and provider keys never reach them.

`docker run --rm --entrypoint python <image> -m mira.auto_review.reviewer_info`
prints the agent CLI commit (which carries the router), the agent package versions and base
images the image was built from, and what each command answers to
`--version`. The same values are image labels under `io.kory-source.dep.`.

The router and the agent CLI are one executable, kept in this repository under
`bundled/kory` (see "The bundled Kory executable"). No other bundled version is
written here. Every release resolves the newest published
version of each agent package and the current digest of each base image
(`scripts/resolve_reviewer_deps.py`), and lists them in the release notes. A
release fails before it is pushed if any of those commands does not answer
`--version` or the reviewer smoke test fails. Base image major lines are set
in the `Dockerfile` and change only by review. A plain `docker build .` has no
router or agent CLI and installs only the Codex CLI.
A newer push does not cancel a review that is already running. That review
posts on the head it started, and at most one newer head of the same pull
request stays queued behind it. A later push replaces that queued head.
Shutdown puts an unposted running head back on the queue, in its earlier place.
A head that has started posting is left alone. An orderly shutdown does not
count as an interruption; a crash does.
The third interruption skips the head with error code `interrupted_retry_cap`
instead of queueing it again, so a head that keeps stopping the service is not
retried forever.
A replacement process waits 60 seconds before adopting a lease that just
lapsed, so it does not take the shutting-down process's head. The seat
worker still cancels its in-flight relay calls on shutdown.

Concurrency changes scheduling only. Model selection, prompts, chunk limits,
filters, head eligibility, posting guards, and the tracing requirement are
unchanged. Each model call still uses the router provider's tracing adapter;
configure `MIRA_TRACING_MODULE=mira.tracing.otlp` and its collector at runtime.
The automatic-review store uses the existing application connection, and the
Postgres index store shares its process-wide connection. Concurrency adds no
connection pool or database connection per review. Keep the deployment's existing
database connection budget and instance limit. Size service memory for the
number of reviews that run at once.

Service logs record review queue wait, snapshot duration, each seat-call duration
(including its wait for the worker), and final review state/duration. Snapshot
reader logs time each GitHub fetch. Worker logs record each call's queue wait,
active count, and relay duration, correlated by request/work ID. Use these with
the model-call traces to distinguish queue delay, GitHub fetching, and model time;
prompts and completions are not copied into the timing logs. Validate real queue
and posting latency after rollout before increasing the limits further.

### The bundled Kory executable

`bundled/kory` holds the Linux x86-64 `kory` of one Kory App release, byte for
byte. Tests and the image use this copy. They download no release and need no
access to its source. It is compressed with xz, because GitHub refuses a file
over 100 MiB. `manifest.json` records the release version, the source commit,
and the size and SHA-256 of both the compressed and the unpacked file.

`python3 scripts/bundled_kory.py check` verifies it. The same script unpacks it
as an executable file, and only when every size and checksum matches. The
source audit scans the unpacked bytes. An image with the reviewer programs can
be built for x86-64 only.

To replace it, download `kory-x86_64-unknown-linux-gnu.tar.bz2` and
`release.json` from a Kory App release and run:

```sh
python3 scripts/bundled_kory.py pack kory-x86_64-unknown-linux-gnu.tar.bz2 release.json
```

Then run `python3 scripts/audit_public_image.py --source .` and review what the
new executable contains. A push to a public repository publishes the file for
good, so first get a maintainer with publishing authority to approve that exact
executable on the record. Include `executable.sha256` from `bundled/kory/manifest.json`
in the approval record. Each replacement requires its own approval and adds about
50 MB to the repository's history.

### Building the image for another registry

The build script takes the image tags as arguments, so the registry is part of
the tag. It builds into the local Docker daemon and never pushes:

```sh
scripts/build_reviewer_image.sh registry.example.com/kory-source:1.2.3
docker push registry.example.com/kory-source:1.2.3
```

Pass several tags to name the same build more than once, for example a version
and `latest`. `REVIEWER_OVERRIDES` pins an
agent package or a base image for one build (see the
header of `scripts/build_reviewer_image.sh`). Nothing in the image names a
registry: the database, the router configuration and every credential are
supplied when the container starts.
