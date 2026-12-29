# Ticket dispatch

Source owns one durable assignment per Linear organization, GitHub repository,
and stable Linear issue UUID. A workstation relay owns the local session and
Auto-ship grant. Ticket dispatch is on by default and starts work only once the
organization, repositories and workstations below are configured and an owner
has authorized the repository. See [Stopping dispatch](#stopping-dispatch) for
the kill switch. The review worker asks the relay to take assigned tickets, beside
its review polling. See [The worker asks, the relay claims](#the-worker-asks-the-relay-claims).

## Configuration

Supply these settings at runtime.

| Setting | Purpose |
| --- | --- |
| `KORY_SOURCE_TICKET_DISABLED` | Kill switch. Set to `1` to stop dispatch. Unset or `0` lets it run. Any other value, including an empty one, stops it. |
| `KORY_SOURCE_TICKET_ENABLED` | Older opt-in switch, no longer needed. If it is set to anything other than `1`, including an empty value, dispatch stays stopped. `1` does not override the kill switch or an administrator pause. |
| `KORY_SOURCE_TICKET_LINEAR_ORGANIZATION` | Stable Linear organization ID verified by the read-only Linear request. |
| `KORY_SOURCE_TICKET_REPOSITORIES` | JSON object mapping each GitHub `owner/name` to its allowed Linear team ID. Defaults to an empty object. |
| `KORY_SOURCE_TICKET_WORKSTATIONS` | Comma-separated verified workstation registration IDs, in preference order. Used only while `KORY_SOURCE_DEDICATED_WORKSTATIONS` is unset. Defaults to an empty list. |
| `KORY_SOURCE_DEDICATED_WORKSTATIONS` | Comma-separated registration IDs of the dedicated pool. Setting it turns on [the worker pool](#which-workstation-gets-a-ticket) for tickets. |
| `KORY_SOURCE_TICKET_SEATS` | Maximum active ticket assignments per workstation while no dedicated pool is set. Defaults to one. |
| `KORY_SOURCE_TICKET_REVIEW_RESERVE` | Number of advertised free slots held back from tickets for review work. It does not apply to a dedicated workstation. Defaults to one. |
| `KORY_SOURCE_TICKET_INTAKE_TOKEN` | Dedicated bearer secret for the trusted intake runner. |
| `KORY_SOURCE_TICKET_GITHUB_TOKEN` | Read-only GitHub token with access to pull requests in the configured repositories. Used only while no token is saved in [Settings](#the-github-token). |
| `LINEAR_SYNC_API_KEY` | Read-only Linear credential. |
| `KORY_SOURCE_SHARED_TOOLING_SOURCE` | Optional. The one GitHub `owner/name` that holds the shared files. Unset, it is the repository named `kory-source` of the owner of the enabled repositories. `off` stops the updates. See "Shared files update jobs". |
| `KORY_SOURCE_TICKET_LINEAR_CREATE_KEY` | Linear credential that may read, create and update issues in the mapped teams. Only shared files update jobs use it. |
| `KORY_SOURCE_AUTO_REVIEW_TOKEN` | Existing review worker bearer. |

A dedicated workstation always takes tickets, for every repository above that it
advertises. It has no switch, and nobody has to sign in for it.

On a personal workstation, the owner authorizes ticket execution by repository on the workstation's Agents
bar. Owners and administrators can revoke it. Enabling it again creates a new
authorization after revocation. Existing claims stay bound to the original
authorization. A workstation must keep its registration stream connected and
check in with repository availability and checkout capacity. Pending starts and
active assignments count against the dispatch capacity, even while the worker
is recovering a session.

The owner needs a dashboard account, with one exception: a shared machine's own
account, on the workstation it
[recovered without one](workstation-recovery.md#who-may-recover). Any other owner
without an account, or whose account was removed, is refused, on a dedicated
workstation too.

A workstation can also report how much of its coding accounts' plans is used, and
its owner can set a personal reserve. See
[Worker pool headroom](worker-pool-headroom.md).

### The GitHub token

An administrator sets or replaces the token on the Settings page, under **Ticket
dispatch GitHub token**. Use a read-only token with access to pull requests in the
configured repositories. GitHub must accept it before it is saved; its repository
access is not checked. The page shows only whether a token is set.

- The registry database holds the token encrypted, with a key derived from the
  server's webhook secret. Without `MIRA_WEBHOOK_SECRET`,
  `MIRA_FORGEJO_WEBHOOK_SECRET` or `MIRA_GITLAB_WEBHOOK_SECRET` a token cannot be
  saved.
- Source reads the saved token before each GitHub request, retries included, so a
  new one needs no restart or redeploy, on any instance.
- `KORY_SOURCE_TICKET_GITHUB_TOKEN` applies only while no token is saved.
- A missing token never stops the server from starting. Work that needs GitHub is
  refused with HTTP 503, or tried again by the background pass, and the log says why.
- If the webhook secret changes, the saved token cannot be decrypted. Dispatch then
  fails in the same way, without using the environment variable, and the page asks
  for the token again.

## Which workstation gets a ticket

**With `KORY_SOURCE_DEDICATED_WORKSTATIONS` set**, a ticket goes to the
workstation with the most overall room, by the rules in
[Worker pool](worker-pool.md). A dedicated workstation always can. Any other
registered workstation can once its owner turns on Ticket execution, so the
switch is on each of those. `KORY_SOURCE_TICKET_WORKSTATIONS` is not used.

- A dedicated workstation takes one ticket for each free checkout it reports. A
  ticket counts until a check-in after its session started.
- A personal workstation takes one ticket at a time, and none while its room is
  zero or its reading is missing or old. It keeps
  `KORY_SOURCE_TICKET_REVIEW_RESERVE` slots free.
- Room is checked when a ticket is claimed. A running ticket finishes, even if its
  workstation passes the reserve.

**Without it**, a ticket goes to the first workstation in
`KORY_SOURCE_TICKET_WORKSTATIONS` with a free seat, and account reports are not
read.

### After a ticket is given back

A workstation that sends a `not_started` receipt is not offered that ticket again
until a wait ends, and cannot claim it. Meanwhile it is offered the next ticket,
and another workstation may take the released one at once.

| Reason | Wait |
| --- | --- |
| `launch_failed` | 1 minute, doubling with each failed launch in a row there, up to 30 minutes. |
| `capacity_lost`, `policy_denied` | 1 minute each time. They do not change the count of failed launches. |

A started session, or a claim by another workstation, clears the count and the
wait. Source remembers only the last workstation that gave a ticket back. From the
third failed launch in a row it logs a warning.

## Stopping dispatch

Any one of these stops dispatch, and it runs again only when all are clear:

- `KORY_SOURCE_TICKET_DISABLED` is set to anything other than `0`;
- `KORY_SOURCE_TICKET_ENABLED` is set to anything other than `1`;
- an administrator has paused it.

An administrator pauses it with `POST /api/registry/ticket-dispatch/pause` and
`{"paused":true}` using a dashboard session. The pause is stored in the
registry database, so it takes effect on every instance sharing that database
and lasts across restarts and upgrades. An environment setting applies only to
processes started with it.

While stopped, Source accepts no new tickets, offers no work, refuses new claims
and launch, first-prompt and privileged-step checks, and sends no recovery
messages. Workers can still list unconfirmed claims and send receipts and
progress, and Source still confirms shipped work.

### Upgrading from the opt-in version

Earlier versions ran dispatch only when `KORY_SOURCE_TICKET_ENABLED` was `1`,
and they ignore `KORY_SOURCE_TICKET_DISABLED`. A deployment that has the
organization, repositories and workstations configured but leaves
`KORY_SOURCE_TICKET_ENABLED` unset **starts dispatching on upgrade**. To keep it
stopped:

1. Before upgrading, pause dispatch as an administrator and confirm that the
   reply shows `"paused": true`.
2. Set both `KORY_SOURCE_TICKET_DISABLED=1` and `KORY_SOURCE_TICKET_ENABLED=0`.
   The first stops new versions and the second stops earlier ones, so dispatch
   stays stopped while both versions run and after a rollback.
3. Keep both settings until a rollback to an earlier version is no longer
   possible.
4. To start dispatch, reconcile any existing claims, remove both settings,
   then clear the pause with `{"paused":false}` and confirm that the reply shows
   `"enabled": true`.

## Intake

`POST /api/registry/ticket-dispatch/intake` accepts the intake bearer and this
JSON shape:

```json
{
  "repository": "example/service",
  "issue_id": "00000000-0000-0000-0000-000000000001",
  "legacy_started": false
}
```

The trusted caller supplies the stable issue UUID and reports whether the legacy
runner already started work. Source reads Linear for the corresponding
organization, team, issue state and exact `agent` label. It checks for a live
ticket-bound session, a saved PR link, and an existing open GitHub PR. Existing
work produces a `held` assignment. Requests with the same key return the same
assignment even after label edits. Intake returns `{"status":"disabled"}` while
dispatch is off. A provider read failure gives HTTP 503 and leaves the intake
outcome unresolved until a successful retry.

The intake runner should update its existing Engineering To-Do progress and PR
link from the linked assignment and current session. Duplicate delivery recovers
the same row. During cutover, intake and the legacy runner must agree on one
runner before either starts a ticket. A network error carries an ambiguous
outcome, so retry intake before treating the work as eligible for legacy
execution. Keep the current To-Do status and PR link when no newer evidence is
available.

## Shared files update jobs

When the [shared files](shared-tooling.md) change, Source gives each
enabled repository that is behind one update job. A job is a Linear ticket that
Source creates and a normal queued assignment. Offers, claims, launch policy,
receipts, progress and ship checks are the same as for any ticket.

**Source.** One repository. With nothing set it is `kory-source` under the owner
of the repositories in `KORY_SOURCE_TICKET_REPOSITORIES`. If those have more than
one owner, name it in `KORY_SOURCE_SHARED_TOOLING_SOURCE`; until then no job is
made. The setting also replaces the default, and `off` stops the updates. No other
repository creates a job, even if it holds the install script. The source must
hold the script and no `installed.json`.

**Trigger.** A signed push event for the source's default branch. Source also
compares the versions every 15 minutes, and right after dispatch starts again. So
a push that was lost, or came while dispatch was stopped, is picked up by itself.
A change that already has a job gets no second one.

**Version.** A digest of every shared file and entry in the originals, computed
by the install script's own `install_state.py`. The script records it as `source`
in `installed.json`. It is the same in every repository, also in one that keeps
its own server entry. An `installed.json` from before this field counts as
behind: the repository gets one job, and that install adds the field.

**Enabled repositories.** Those in `KORY_SOURCE_TICKET_REPOSITORIES` that are
visible to the deployment and already have `installed.json` on their default
branch. A repository that was never installed is skipped. A repository whose
`installed.json` already has the version gets no job. An archived repository gets
no job, and a job that waits there is closed.

**One job per repository and version.**

- The same push again finds the same job.
- A job that closed without a pull request does not count. If the repository is
  behind again at the same version, it gets a new job.
- A newer version moves a job that nobody has claimed, with its ticket.
- A newer version beside a running job gets its own job. It is not offered until
  the running one ends.
- A claim reads the repository again. If it is current, archived or no longer installed,
  the job closes and no session starts.
- A session that reports `stopped`, `pr_missing` or `session_idle` with no pull
  request is checked. If the repository is current or archived, the job closes and
  the seat is free. If it is neither and the session stopped, the assignment is `stalled`
  with "The install changed nothing, but the repository is not current". An idle
  session gets the normal wake message first. Source checks again every five
  minutes, so installing by hand clears the stall.

**Ticket.** It is created in the repository's mapped team, with no label and no
assignee. It is eligible without the `agent` label while it is open in that
team. All other tickets still need the label.

**Access.** The GitHub App needs `contents: read` and push events on the source
and on each enabled repository. Without the create credential a job is saved as
`needs_ticket` and nothing launches. A failed creation is tried again after five
minutes under the same issue ID, so a lost answer makes no second ticket.

**End.** A merged pull request ends the ticket as usual. Source closes the ticket
of a job that ended without one: as completed when the repository is current, else
as canceled. A failure is tried again after five minutes.

**Limits.**

- The dispatcher switch and the administrator pause decide. While dispatch is
  stopped no job is created and no ticket is closed.
- The deployed image versions files with the `install_state.py` it was built
  with. If a push changes how that file computes the version, jobs can be wrong
  until the next release.

## MCP handoff

Agent clients use the five ticket dispatch tools on `/mcp`. These tools use
the same assignments, capacity limits, claim fences and report validation as
the review worker endpoints.

| Tool | Arguments | Result |
| --- | --- | --- |
| `poll_ticket_dispatch` | An empty object | `offers` and `unconfirmed` for the verified workstation. |
| `claim_ticket_dispatch` | `assignment_id` | The assignment, `claim_id`, and `launch_allowed`. A retry returns the existing claim with `launch_allowed: false`. |
| `check_ticket_dispatch_policy` | `assignment_id`, `claim_id`, and optional `operation`. The default is `launch`. Also accepts `first_prompt` and `privileged_step`. | `allowed`. |
| `report_ticket_dispatch_receipt` | `assignment_id`, `claim_id`, and `outcome`. Send `session_id` for `started`, `reason` for `not_started`, and neither for `unknown`. | The assignment's current state. |
| `report_ticket_dispatch_progress` | `assignment_id`, `claim_id`, `sequence`, `progress`, `state`, and optional `pr_number` and `merge_sha`. | The assignment's current state. Source verifies ship evidence during reconciliation. |

Assignment and claim IDs are 32 lowercase hexadecimal characters. The MCP
tool schemas reject unknown fields and validate types, states and counters.
Send these arguments to check first-prompt policy.

```json
{
  "assignment_id": "00000000000000000000000000000001",
  "claim_id": "00000000000000000000000000000002",
  "operation": "first_prompt"
}
```

Success is returned in `structuredContent` and as JSON text. On failure the
MCP result has `isError: true` and JSON text with a `code` and `message`.
Retry `evidence_unavailable` once provider reads recover, and retry
`registration_pending` with the same session address. On `unavailable`,
poll again for an offer. On `not_found`, reconcile the assignment and claim
before acting. `forbidden` requires a live verified identity. For a lost claim
reply, poll for the unconfirmed claim and recover its local state.

### Gateway authentication

Over HTTPS, the gateway sends an RS256 bearer JWT signed for this Source
deployment. Source verifies it with `REGISTRY_JWT_PUBLIC_KEY`. The gateway
authenticates the worker and verifies its Agents workstation registration
receipt against that worker's identity, owner and Source deployment before
signing. The worker supplies the connection ID from the workstation stream's
`ready` frame and refreshes it on every reconnect. Source checks that the
registration is live on that connection, that the owner still owns the
registration, and that any existing claim belongs to that owner and workstation.

| JWT claim | Required value |
| --- | --- |
| `aud` | The string `kory-source:ticket-dispatch`. |
| `kind`, `sub`, `model`, `owner` | `kind` is `agent`. The gateway signs the authenticated worker's subject, model and owner. |
| `iat`, `exp` | Integer Unix seconds, with a positive lifetime of at most 300 seconds. |
| `workstation` | Verified Agents registration ID of the form `w-<32 lowercase hex characters>`. |
| `connection_id` | Current Agents connection ID of the form `c-<32 lowercase hex characters>`. |
| `gateway_proof` | An object with integer `v: 1`, a unique `jti` of 32 lowercase hex characters, the exact `tool` name, and `args_sha256` as 64 lowercase hex characters. |
| `original_session` | Optional signed execution evidence for `first_prompt`, described below. |

The token may also carry `nbf`, `client` and `session`. If it names a
`session`, include that same session in `gateway_proof.session`. The
`model`, `owner`, `client` and `session` fields are strings of at most
200 characters. If the worker calls before a session exists, omit `session`.

Compute the digest over the UTF-8 encoding of
`json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`.
POST a single JSON-RPC 2.0 `tools/call` with an ID and the explicit
`params.arguments` object, including `{}` for a poll. A dispatch token is valid
only for that tool and argument object. Source returns HTTP 401 for an invalid
credential and HTTP 403 when a valid dispatch credential fails to bind the
request. A token can be retried for the same call within its lifetime. Claim
fences, receipt state and progress counters handle retries. Use an ordinary
registry token for tool discovery. Dispatch tokens are scoped away from other
tools and streams. Tool arguments, MCP metadata, ordinary JWTs, workstation
association tokens and review credentials carry no MCP dispatch authority.

### First-prompt evidence

Before admitting the first prompt, Source rechecks the live grant, pilot
gate, claim fence, repository and ticket eligibility, and conflicting sessions
and PRs. It can admit an eligible claim before registration or a started
receipt. Omit `original_session` before registration. After registration, the
gateway must verify the worker's durable assignment-to-claim-to-session link
and the session's Agents registration identity before signing
`original_session`. That object carries `assignment_id`, `claim_id`,
`session_id`, `registration_sub` and `registration_owner`. The last two fields
are the subject and owner from the registering agent's identity. They and the
session ID are strings of at most 200 characters. Source derives the stored
Agents principal from those fields and the agent kind.

Source compares the evidence with the claim, live registration, ticket,
repository, workstation, owner and any session saved on the assignment.
Missing required evidence or a mismatch denies the first prompt. Source
checks for other work even when the original matches. Policy checks leave the
assignment untouched. An unknown start outcome holds the claim until the
worker reconciles it using the receipt contract below.

### A shared machine's sessions

A session on a [verified shared workstation](agent-network.md#verified-shared-workstations)
registers as the machine and stores no workstation ID. Source finds its
workstation through the link that [recovery](workstation-recovery.md) saved: the
signed machine must be the one that recovered that workstation, and the signed
owner must be the workstation's owner. A reported workstation name is never used.
A machine that has not completed recovery has no link, so its sessions are refused.

The first prompt, the `started` receipt and the message that wakes a stalled
session use this link. Progress reports compare the claim, not the session. For
these sessions, `registration_sub` and `registration_owner` name either the
machine and its owner, or the worker that signed in for this call and its owner.
Any other name is refused. Every other check is the same as for a personal
workstation, whose sessions must still be named by their own registering agent.

## The worker asks, the relay claims

On a workstation with a relay, the relay is the only one that claims a ticket. It
polls Source, claims, starts the session and sends receipts and progress, but only
when asked on its loopback route. `python -m mira.auto_review.worker` asks it when
`KORY_CODE_ROOT` names the relay's data folder and the relay is on the same machine.
The worker calls none of Source's ticket routes and starts no session.

`POST /api/internal/ticket-dispatch` on the relay takes the
`X-Kory-Source-Workstation-Association` header with the token from
`workstation/association.json`, and one of two bodies. The review bearer is not sent.

| Body | Answer |
| --- | --- |
| `{}` | `{"assignments":[…]}`: the IDs the relay holds, and those Source offers. |
| `{"assignment_id":"…"}` | HTTP 200 with `started` or `shipped`, or HTTP 202 with `pending`. |

- Every 20 seconds the worker sends `{}`, then sends each ID that came back. The
  relay settles or reports on an ID it already holds.
- Each ID is its own request of at most 180 seconds, with at most four open at once
  and one per ID. The other IDs wait, oldest first, and the next one is sent as soon
  as a request ends. A request that hangs delays no other ID, no round and no review.
- An answer that is lost or late is asked for again. The relay's journal returns
  the same session.
- HTTP 503 or 404 means that the relay is not set up for tickets. The worker logs
  that once and asks again after a minute.
- While dispatch is stopped the worker still asks, so that held claims settle.
  Source offers nothing then, so nothing new starts.
- The worker does not ask while Source has answered no review poll for two minutes.

This is on by default. `KORY_SOURCE_WORKER_TICKETS=0` in the worker's environment
stops it, as does any value other than `1`.

## Review worker handoff

A worker that claims tickets itself, without the relay's route above, uses these
endpoints.

Send the review worker bearer **and** the current
`X-Kory-Source-Workstation-Association` token issued at workstation check-in.
Use HTTPS. The association proves which registered workstation is polling.
Renew it through the existing registration stream.

1. `GET /api/auto-review/tickets` returns `offers` containing the next candidate
   assignment ID and repository, and `unconfirmed` containing this
   workstation's outstanding claims. Polls do not reserve a seat. A worker with
   no local ticket capacity can leave offers pending and continue reporting
   existing work.
2. `POST /api/auto-review/tickets/{id}/claim` atomically reserves one seat
   and returns the assignment ID, ticket identifier and URL, repository,
   `claim_id`, `authorized_owner`, and `authorization_id`. A duplicate claim
   returns the existing record with `launch_allowed: false`, so the worker
   must recover the local assignment rather than treating it as a new offer.
   A claim lost before the response appears under `unconfirmed` on the next
   poll. Conflict responses carry an error code and leave work queued or
   assigned to the winning workstation.
3. Before starting, the relay must check the assignment and fencing ID, verify
   the live local owner grant, validate repository access and capacity, and
   call `POST /api/auto-review/tickets/{id}/launch-policy` with
   `{"claim_id":"…","operation":"launch"}`. Continue only if `allowed` is true.
   This check re-reads the ticket and existing-work evidence. Run it after
   checking durable local state and immediately before launch. A claim
   response alone gives no execution authority. For later privileged steps use
   `operation: "privileged_step"` and recheck the relay's live local grant and
   existing review, CI, merge and deployment gates.
4. Persist the local assignment-to-session link before acknowledging. On
   retry or reconnect, begin by looking up that link by assignment ID and
   submit the existing session. Register the session with the same workstation,
   owner, ticket and repository through the normal Agents registration. Then
   post `{"claim_id":"…","outcome":"started","session_id":"…"}` to
   `POST /api/auto-review/tickets/{id}/receipt`. Retry
   `registration_pending` with the same session address if registration
   arrives late. The first confirmed start is binding.
5. Report `{"claim_id":"…","outcome":"unknown"}` if local launch status cannot
   be proven. Recover the original claim and never start a replacement session
   in this state. Use `{"claim_id":"…","outcome":"not_started","reason":"launch_failed"}`
   only after proving that no session exists for the claim and **durably
   fencing that claim against all future starts on this workstation**.
   `capacity_lost` and `policy_denied` are also valid reasons. Only this receipt
   can release a claimed seat. If existing work is already correlated with
   the ticket, this receipt moves the assignment to `held` and keeps the
   existing session or PR link. Source issues a new fencing ID if it reassigns
   a released ticket. A stale receipt for an older claim cannot change it.

## Tracking and recovery

Report progress to `POST /api/auto-review/tickets/{id}/progress` after Source
accepts the start receipt. Send the current state about every 20 seconds, even
when it has not changed. Keep both counters durable across restart. Increment
`sequence` on every new report and `progress` only on substantive progress,
including opening the PR, updating the revision or resolving a wait.
An exact retry uses the same sequence. Late sequences are ignored.

```json
{
  "claim_id": "00000000000000000000000000000001",
  "sequence": 12,
  "progress": 2,
  "state": "waiting_ci",
  "pr_number": 12
}
```

Report `working`, `waiting_ci`, `waiting_review`, `stopped`, `policy_hold`, or
`grant_revoked` when those conditions apply. Actionable states are `pr_missing`,
`review_feedback`, `checks_failed`, and `session_idle`. Report an actionable
state only when the current session can resume work and the named condition
has been observed. Report the canonical PR number once known. Source accepts
it when Linear links that PR or its GitHub title, body, or head branch
references the ticket identifier. Retry a `pr_unlinked` response once that link
is visible. Source checks
GitHub for an unshipped PR or an unexpectedly open PR before waking the
existing session using normal agent messaging. It requires a recent worker
report and at least five minutes without progress, and sends at most one
message per progress counter. If the same condition persists after the wake,
the linked session's details show the stall reason.

A `shipped` report names `pr_number` and `merge_sha` after the local relay's
ship gates are satisfied. Source confirms the same pull request and merge SHA
against GitHub before closing the assignment. A PR opening, worker disconnect,
or session becoming idle does not release capacity. Applications reading the
Agents detail can display the assignment state and PR link.

To stop ticket execution, see [Stopping dispatch](#stopping-dispatch). Before restoring legacy intake, reconcile the existing claims,
sessions and PRs and hand back only work that has never been claimed or has a
confirmed, fenced release. Verify routing first with synthetic tickets and
simulated workstations. Use a disposable merge/deploy fixture when validating
the pilot and compare review latency and To-Do progress before live cutover.
