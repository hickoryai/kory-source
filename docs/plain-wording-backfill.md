# One-time plain wording backfill (Vertex AI)

`python -m mira.registry.plain_backfill` fills `plain_title` and
`plain_summary` for decisions that have none. It is dormant: no server,
startup path, schedule or request handler imports it. It runs only when an
import job invokes it explicitly.

## Commands

| Command | Model call | Network | Output |
| --- | --- | --- | --- |
| `plan [--max-records N]` | No | Database only | Count of missing rows, by wording source |
| `preflight --project P --location L --model M --evidence FILE` | No | Metadata server, Vertex AI config, Resource Manager | Each non-retention check: `pass` or a failure reason |
| `apply --project P --location L --model M --evidence FILE --max-records N [--from-start] [--timeout S]` | One `rawPredict` call per row | As above, plus `rawPredict` | Preflight checks and outcome counts |

`N` is 1 to 1000. Each command prints one JSON object with aggregate counts and
exits 1 when it refused. Output never contains decision IDs, original wording
or model text.

`apply` reads rows through `decision_backfill.list_missing` and writes through
`decision_backfill.set_plain`, the same guarded operator setters the MCP
backfill tools use:

- **Identity:** `REGISTRY_IMPORT_OPERATOR` must be a live `import_operators`
  member of the corpus policy. No other identity or grant is involved.
- **Scope:** only the operator's admitted corpus, plus decisions created
  directly on the same deployment.
- **Original wording:** never changed, and its visibility is unchanged.
- **Idempotent:** a row that already has plain wording is never overwritten.
  A rerun only picks up rows still missing.
- **Echo guard:** a reply that copies four consecutive words from any original
  field is rejected and stored nowhere. `set_plain` applies the same rule again
  to hand-typed and private wording.

Outcome counts: `written`, `rejected`, `refused` (the model's
`stop_reason: refusal`), `incomplete`, `bad_response`, `http_<status>`,
`timeout`, `transport_error`, `client_error` and `gone`.

**One row at a time.** `apply` reads each row alone through `list_missing`,
right before its model call. That rechecks the import operator against the
live corpus policy before every `rawPredict`. It also skips any row filled or
deleted since the previous call.

**Resuming.** After each row, a private checkpoint moves past it, including
refusals, rejections and other model errors such as `http_400` or
`bad_response`. The next run continues with
the next missing row in ID order. The checkpoint is a decision ID stored in the
existing `registry_sync_state` import cursor table (source system
`plain_backfill`, one row per corpus), through the same compare-and-set
`imports.record_cursor` the other importers use. No other code reads that
source system, and the command never prints the checkpoint.

The cursor is a stable key, not a count, so rows filled or deleted between runs
cannot shift it. `complete: true` means the walk reached the end of the missing
rows. `--from-start` walks again from the first missing row, which retries rows
that an earlier run skipped. It leaves the checkpoint where it is until the walk
passes it, so the checkpoint never moves backwards. `plan` reports
`pending_after_checkpoint` from its own scan that starts at the checkpoint, and
`scan_limit_reached` is true if either scan stops at `--max-records`.

**One run at a time.** Every `apply` run, with or without `--from-start`,
claims a private run lock for its corpus after preflight passes and before its
first model call. The lock is a second row in the same table (source system
`plain_backfill`, stream `<corpus>:run_lock`), written with the same
compare-and-set. A run that finds the lock held stops with `concurrent_run` and
calls no model, so overlapping runs never send a row to the model twice. The
run renews the lock before each model call and releases it when it ends,
whether it finished, was refused or stopped. If a run crashes, its lock
expires 15 minutes or 3× `--timeout` after its last renewal, whichever is
longer, and only one later run can take it over. `plan` and `preflight` take no
lock.

**Stopping early.** The run stops at once, with no further model call, in any
of these cases:

- `access_revoked`: the corpus policy no longer admits the import identity.
- `model_auth_failed`: Vertex answered 401 or 403.
- `model_unavailable`: Vertex answered 429 or 5xx, or the call timed out or
  failed in transport. The command does not back off or retry within a run.
- `token_unavailable`: a fresh access token could not be fetched. The command
  fetches a new metadata-server token before each call.
- `concurrent_run`: another run holds the run lock, took it over, or moved the
  checkpoint.

In all cases except `concurrent_run` the checkpoint does not move past the row
that could not finish. A normal rerun retries that row when it lies after the
stored checkpoint. When a `--from-start` run stops on a row still behind the
stored checkpoint, the checkpoint keeps its value, so a normal rerun continues
after it and only another `--from-start` run reaches that row again.

## What the command guarantees in its own process

- **Prompt storage:** the prompt exists only in process memory. Nothing is
  queued for a seat worker, nor stored in the database, a request store or a
  relay.
- **Tracing:** each model call opens one span through the runtime tracing
  adapter (`MIRA_TRACING_MODULE` with `LLM_OTLP_ENDPOINT`). The span carries
  model, provider, location, outcome category, token counts and latency. It
  has no prompt or response attributes and no exception events: the traced
  function never raises.
- **Errors:** they become a fixed category. HTTP error bodies are never read,
  and exception messages are dropped. A top-level failure prints only the
  exception class name.
- **Client logging:** `httpx`, `httpcore`, `hpack` and `urllib3` are held at
  WARNING, so no request or response body reaches DEBUG logs. httpx still
  logs each request's method, URL and status at INFO. The URL holds only the
  project, location and model.
- **No proxy:** the command's HTTP client ignores the environment
  (`trust_env=False`). `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY` cannot route
  the access token or the model calls through a proxy. It also ignores
  `SSL_CERT_FILE`, `SSL_CERT_DIR` and `.netrc`, and verifies the Google
  endpoints against the default certificate bundle.
- **Request body:** `anthropic_version`, `max_tokens`, `temperature`,
  `system` and one user message. It never sets `cache_control` (Claude prompt
  caching is opt-in per request), tools, streaming or thinking.

`tests/test_plain_backfill.py` checks all of the above with a synthetic
sentinel sentence. The cases are success, refusal, truncation, a malformed
reply, echoed wording, HTTP 400 and 500 with the wording in the error body,
and timeout, connection and client errors whose messages carry the wording.
Each test checks that the sentinel is absent from spans, logs, stdout and
every database table except the decision's own row.

## Provider prerequisites and runtime checks

**Target.** Claude on Vertex AI, publisher `anthropic`, through
`https://LOCATION-aiplatform.googleapis.com/v1/projects/PROJECT/locations/LOCATION/publishers/anthropic/models/MODEL:rawPredict`.

**Model.** Only `claude-opus-*`, `claude-sonnet-*` and `claude-haiku-*` model
IDs are accepted. Google-managed Opus, Sonnet and Haiku without CVP (the
Cyber Verification Program) are not subject to 30-day abuse-monitoring
logging, and they need no zero data retention (ZDR) enrollment. Fable and
Mythos models, and any CVP-enabled model, are Advanced AI models whose prompts
and responses are logged for up to 30 days. The command refuses Fable and
Mythos IDs.

**Endpoint.** A regional location is required, so the global endpoint, which
may serve from any region, is refused.

**Credentials.** The access token comes from the runtime service account,
through the Cloud Run metadata server.

`preflight`, and `apply` before its first call, fail closed unless every check
passes. No `rawPredict` request is sent while any check is not `pass`.

| Check | Evidence | Passes when |
| --- | --- | --- |
| `request_response_logging` | `GET v1beta1/.../publishers/anthropic/models/MODEL:fetchPublisherModelConfig` | HTTP 200 whose config has only known fields, `loggingConfig.enabled` is exactly `false`, OTel logging is off, and there is no `dataSharingEnabledProvider` |
| `data_access_audit_logs` | `POST cloudresourcemanager v3 projects/PROJECT:getIamPolicy` | No project `DATA_READ` or `DATA_WRITE` audit config for `aiplatform.googleapis.com` or `allServices`, unless the import identity is in `exemptedMembers` |
| `evidence_inherited_audit_logs` | Attestation `inherited_audit_logs_off` | See below |
| `evidence_cvp` | Attestation `cvp_not_enrolled` | See below |
| `metadata_tracing` | `LLM_OTLP_ENDPOINT` and `MIRA_TRACING_MODULE` | The tracing adapter initializes |
| `model_allowlist`, `regional_endpoint` | Arguments | As above |

A `404` from `fetchPublisherModelConfig` does not pass. Google documents it as
"no `PublisherModelConfig` exists", and logging defaults to off. A 404 still
cannot be told apart from a wrong path or a resource the caller cannot see. A
project admin must therefore write an explicit config once:
`setPublisherModelConfig` with `"loggingConfig": {"enabled": false}`. Every
run then reads `enabled: false` back. A malformed, empty or unrecognized
config also fails.

### Attestations (`--evidence FILE`)

Some facts are not readable by the import identity. The gated workflow
supplies them as one JSON file, bound to the exact run target:

<!-- model-version-ok: evidence records the exact model the operator passed -->
```json
{
  "project": "example-project",
  "location": "us-east5",
  "model": "claude-sonnet-5-5",
  "import_identity": "importer@example-project.iam.gserviceaccount.com",
  "attestations": {
    "inherited_audit_logs_off": {
      "value": true,
      "receipt": "https://tracker.example.com/approvals/123",
      "attested_by": "owner@example.com",
      "attested_at": "2026-01-01T00:00:00Z"
    },
    "cvp_not_enrolled": {
      "value": true,
      "receipt": "https://tracker.example.com/approvals/124",
      "attested_by": "owner@example.com",
      "attested_at": "2026-01-01T00:00:00Z"
    }
  }
}
```

**`inherited_audit_logs_off`.** No folder or organization above the project
enables Data Access audit logs for `aiplatform.googleapis.com` or
`allServices`, or every such config exempts the import identity. Project
`getIamPolicy` does not show inherited audit configs. Google does not document
whether Data Access entries contain request payloads, so treat any enabled
config as retention.

**`cvp_not_enrolled`.** The project is not enrolled in the Cyber Verification
Program for this model. There is no API for this; the Model Garden card shows
it.

A check fails if any of these is true:

- The file is missing or unreadable.
- `project`, `location`, `model` or `import_identity` differs from the run.
- An attestation is absent, or its `value` is not exactly `true`.
- The `receipt` is not an `https` URL.
- `attested_by` is empty.
- `attested_at` is not a UTC `...Z` timestamp, is more than five minutes in
  the future, or is older than seven days.

### Permissions

On the import identity (the scoped grant to prepare):

- `aiplatform.endpoints.predict` on the project (in `roles/aiplatform.user`),
  for `rawPredict`.
- The permission behind `fetchPublisherModelConfig`. Google's documentation
  does not name it; confirm it with `testIamPermissions`. A `403` fails closed.
- `resourcemanager.projects.getIamPolicy` on the project. It is not in
  `roles/aiplatform.user`, and it lets the identity read the project's whole
  IAM policy.

The following are outside the import identity and need their own approval:

- **Project admin, once:** `aiplatform.endpoints.setPublisherModelConfig`, to
  write the explicit `enabled: false` config.
- **Project admin, once:** enabling the Claude model in Model Garden and
  accepting the partner terms.
- **Attesters:** someone who can read folder and organization IAM policies
  (`resourcemanager.folders.getIamPolicy`,
  `resourcemanager.organizations.getIamPolicy`) and the Model Garden card.
  The attestations replace granting those parent reads to the import identity.

### Other provider facts

- **Claude prompt caching:** only a Google Cloud support request can block it
  for a whole project. The command never sets `cache_control`, so a block is
  defense in depth, not a prerequisite.
- **Metadata:** Google still records operational and billing metadata, such
  as token counts and latency.

Sources: the Vertex AI zero data retention, request-response logging,
audit logging, Claude on Vertex AI and Vertex AI IAM pages in Google Cloud's
documentation.
