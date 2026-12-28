# Agent discovery and messaging

Kory Source keeps a live list of the agent sessions in its organization and an
inbox addressed to each one. A person or an agent can find a running session
and send it a queued message or an interrupt. The recipient's CLI keeps an
outbound WebSocket open, so messages reach a session that is idle.

Each organization runs its own Kory Source. Its database, its JWT signing key
and its dashboard accounts are the organization boundary: a token, a session
or a dashboard login from one instance means nothing at another.

## Identity

Every call authenticates with a registry JWT, the same token `/mcp` takes (see
[`mcp-standalone.md`](mcp-standalone.md) for deployments without a gateway).
Identity comes only from the verified token, never from a request body:

- **The owner of a session** is the person the token's issuer vouches for:
  the token's `owner` claim, or, when it has none, a human token's `sub`.
  Sign `owner` with the identity the person signs in to this dashboard with,
  because grants, team access and the owner filter are keyed by it. A
  gateway that signs its own user id as `sub` must therefore put the person's
  sign-in identity in `owner`. A claim names the dashboard account with
  exactly that username, or else the one account it equals ignoring case (an
  issuer may sign an email in another case than Google sign-in stored it).
  Two accounts that differ only by case stay two people, and a claim matching
  neither exactly is kept as given. An agent token without
  `owner` still registers, as an *unowned* session shown as "Unknown owner";
  that is the fallback for an issuer that cannot name a person.
- **A sender** is judged as its person by the same rule, so an agent never has
  more reach than its owner. Each message keeps the sender's own identity:
  `kind`, `sub`, `owner`, `model`, `client` and sending `session`.
- A token with a `session` claim can register and act for that one address
  only.
- A repository-scoped credential (a token with a `repos` claim, such as one
  minted from an agent API key) cannot use the agent network: the tools
  refuse it and the stream handshake is refused.
- A **receive-only token** carries `"aud": "kory-source:agent-stream"` (a
  string, or a list holding only that value) alongside the usual claims. It
  opens the [receive stream](#receive-stream) and does nothing else: `/mcp`
  answers every method and tool with HTTP 403 `{"error": "this token can only
  receive messages on the agent stream"}`, and so does every other route that
  takes a registry JWT. On the stream it is held to the same rules as any
  other token: its `kind`, `sub` and `owner` must match the session's
  registering token, a `session` claim pins it to that address, and it needs
  the current lease. It acknowledges only messages its own connection
  delivered. An open receive-only stream still renews its session through
  heartbeats. Ordinary tokens omit `aud`. A scoped audience is accepted only
  by the endpoint that handles that scope.
  A Kory Source that predates this audience refuses receive-only tokens, so an
  issuer can switch to them without widening access anywhere.

### Verified shared workstations

This Source contract is for a gateway that verifies a shared workstation
account and knows which canonical owner and agent session it is acting for.
The gateway integration depends on the CLI support for separate MCP and
stream credentials. A dashboard login is unnecessary for these credentials.

The gateway issues two JWTs signed with RS256 using the key whose public
half is configured in Source as `REGISTRY_JWT_PUBLIC_KEY`. Set `aud` to
exactly one string per token.

| Audience | Endpoint and permissions |
|----------|--------------------------|
| `kory-source:agent-messaging` | `POST /mcp` accepts initialization, ping, tool discovery and the eight session and messaging tools listed below. Workstation association and launch request fields are refused. |
| `kory-source:agent-messaging-stream` | `/mcp/agent-stream` accepts the pinned session and its current lease. It can acknowledge only messages delivered on that connection. |

Both tokens require `kind: "agent"`, `verified_workstation: true`, a stable
machine `sub`, a `model`, the exact canonical `owner`, the pinned `session`,
and integer `iat` and `exp` claims with a positive lifetime of at most 300
seconds. The optional `client` claim describes the caller, and the optional
[GitHub claims](decision-provenance.md#github-write-access) name its GitHub
account. Source rejects additional claims, including `repos`, and refuses multiple audiences. The
identity strings are nonempty printable strings of at most 200 characters
with no leading or trailing whitespace. Source uses the owner as signed.
The gateway establishes that binding before issuing a token.

Use the same `sub`, `owner` and `session` in both tokens and across refreshes.
The gateway assigns a unique `session` binding to each logical session and
keeps it stable for re-registration. Use 1–200 letters, digits, dots,
underscores, colons or hyphens, starting with a letter or digit. Source
derives an address in the reserved `s-workstation-` namespace from those
three signed claims.

Call `register_agent_session` with the MCP credential and omit `session_id`
on first registration. Use the returned `session_id` for subsequent tool
calls and stream headers. For a reconnect, send that address and the current
lease with a fresh stream credential. Re-register when the session has
ended. Source returns the same address for the same signed binding, with a
new lease that fences earlier connections, even if the old row was pruned.
Ordinary credentials cannot take over or send from these addresses.
Messages sent by verified workstation agents include
`sender.verified_workstation: true`.

The Agents page and `find_agent_sessions` list these sessions under the
machine's registered workstation once that workstation has completed
[recovery](workstation-recovery.md) from the same machine. Source compares the
signed `sub` with the machine that recovery verified, and the signed `owner`
with the workstation's owner. It never compares display names. The link is
worked out on each read, so sessions already live join without registering
again. [Ticket dispatch](ticket-dispatch.md#a-shared-machines-sessions) uses the
same link for the tickets that workstation holds. The link is not stored on the
session: start requests do not use it, and the registration and renewal replies
still return `workstation_id: ""`. A machine whose workstation has never completed recovery
has no verified link, so its sessions stay in an unverified group beside the
registered workstation.

These addresses use the existing per-principal limit and 100-free-slot
cleanup. Source removes the oldest eligible ended reservations under
pressure and protects live addresses and addresses still referenced by
messages. If all slots are held, registration returns the same pinned address
with `messaging: "unavailable"`. The session can still appear in discovery
and renew its lease. Once a slot is free, re-register to enable messaging at
that address with a fresh lease.

The existing recipient policy controls each direction. A verified workstation
counts as a team member for the team rule in
[Who may message whom](#who-may-message-whom), and for nothing else. Its owner
needs no dashboard account. By default, dashboard members and the workstation
can message each other. A member who turned team access off still refuses it,
unless that member granted its owner. Two verified workstations whose different
owners have no dashboard account need a grant, a saved team setting or the
organization override. An ordinary token that names the same owner gets none of
this.

Trust a message from a verified workstation as coming from that machine, not
from one exact session. Agents that run under one account on a shared
workstation may be able to send as another session on that machine.

These credentials grant only the messaging operations above. Dashboard
access, conversation history, workstation registration and recovery, remote
starts, and ticket dispatch require their own authorization. A session
registered with them runs a ticket only when a separate dispatch credential
claimed that ticket for the machine's workstation. A session registered with them does let the machine's own account, with the separate
recovery assertion, [recover its own workstation](workstation-recovery.md#who-may-recover)
without a dashboard account. That account's ordinary calls can then
[read review status](workstation-recovery.md#review-status). These messaging
credentials cannot.

## Session lifecycle (MCP tools)

| Tool | Purpose |
|------|---------|
| `register_agent_session` | Register or re-register. Returns `session_id`, `lease`, `epoch`, `expires_at`, `renew_within_seconds` (30) and `session_ttl_seconds` (90). |
| `renew_agent_session` | Extend the session. Any metadata field you pass replaces the stored value; an empty string clears it; omitted fields are kept. |
| `close_agent_session` | Clean exit. Unacknowledged messages expire. |
| `find_agent_sessions` | Live sessions with `task`, `owner`, `workstation`, `repo`, `ticket`, `pr`, `parent_session`, and `can_message` for the caller. Filters: `owner`, `workstation`, `repo`, `ticket`, `query`. |
| `send_agent_message` | `to`, `body` (≤ 20,000 characters), `mode` (`queue` or `interrupt`), optional `message_id`, optional `from_session`. |
| `receive_agent_messages` | Polling fallback for the stream. Returns up to 50 of the oldest queued messages as `items`, and `queued`, the number still queued. |
| `ack_agent_message` | `message_id`, `outcome` (`accepted` or `rejected`), optional `reason`. |
| `get_agent_message_status` | Delivery status of messages the caller sent. |

Metadata fields are `task`, `repo`, `workstation`, `ticket`, `pr`, `client`
and `parent_session` (the session that spawned this one).

`register_agent_session` and `renew_agent_session` also take two optional
fields, described under [Workstations](#workstations-and-remote-starts):
`workstation_association` and `launch_request`. Both calls return
`workstation_id` and `launch_request` as Source accepted them (`""` when it
did not). A client that sends neither works as before.

Renew, close, receive and acknowledge need a token with the registering
token's principal namespace, `kind`, `sub` and `owner` exactly as signed, plus the current
`lease`. The address belongs to that principal even if the owner later signs
in to the dashboard under a differently cased account; the owner shown and
used for permissions is resolved again against the current accounts.

- **Stable address.** Pass the same `session_id` after a restart, a reconnect
  or an expiry. The row is kept, so the session appears once. `epoch` goes up
  and a new `lease` is issued.
- **Fencing.** A new registration makes every older lease obsolete. An
  obsolete lease cannot stream, poll or acknowledge: tools answer "this
  session was replaced by a newer registration", and an open stream closes
  with `4409`.
- **Expiry.** A session that is neither renewed nor streaming for 90 seconds
  leaves the live list. Its unacknowledged messages expire with the reason
  "the recipient session ended". Register the same address to come back.
  Renewing, receiving and being messaged check the deadline themselves, so an
  expired session is refused even before clean-up marks it.
- **Clean-up.** Each server process ends expired sessions and messages every 10
  seconds in a background job, also when nobody calls. A failed pass is logged
  as `Agent session clean-up failed` and the next one runs. Registering,
  listing, sending, receiving and reading a message status still clean up first.
  A renewal does so only while the job has not finished a pass in that process.
- **Ownership.** Another principal cannot register an address someone else
  holds, including a token with the same `sub` but a different `kind`.
- **Consistency.** Registration, close, delivery, acknowledgement,
  sends and settings writes each check and write under one database lock
  shared by every instance, so a replaced lease never closes, drains or
  acknowledges its replacement's inbox, and a send racing a close is either
  refused or expired by it.
- **Renewal does not wait for that lock.** On PostgreSQL and MySQL a renewal is
  one conditional update: the address, principal and lease must still match, the
  session must be live and its deadline must not have passed. A close, a newer
  registration or an expiry that lands first wins. It uses one database
  connection of its own per process, opened by the first renewal and closed
  after about 10 to 20 seconds without one, so a long save does not delay it. A
  renewal that changes the repository, its platform, the workstation link or
  the start request still takes the lock, as every renewal does on SQLite.
  Traces tag the call `mira.kind` `renew_alone` or `renew_locked`.
- **A held lock ends in "busy", not in silence.** On PostgreSQL and MySQL a
  write here waits half a second for a lock (one second on MySQL). Then it gives
  the database connection up, pauses and tries again. After 5 seconds it answers
  "The registry is busy with another write. Try again in a moment." Nothing was
  changed, so the caller keeps its lease and can send the same call again.
- **Retention.** Finished messages are deleted 7 days after they were sent.
  An ended session's details (task, repository, workstation and the other
  metadata) are cleared 7 days after it ends. An address the caller chose,
  or an ordinary token's `session` claim pinned, stays bound to the principal that held
  it for good, so a destination a sender saved never reaches someone else.
  Only the server can create a new address starting with `s-` (in any letter
  case); register without `session_id` to get one. While its row exists, the
  same principal can re-register it by passing it as `session_id` or through
  a pinned `session` claim. An issued address normally becomes eligible for pruning
  once its session has been ended for more than 90 days and no stored message
  names it as sender or recipient, even if a token pins it. Its principal can
  still re-register it until cleanup deletes it. A pruned random address
  cannot be registered again. Source can re-create a derived verified
  workstation address only for the same signed binding. Retention never deletes
  an address the server did not issue, so a pinned or chosen address of any
  other form stays bound to its principal. A caller holds at most 10,000
  addresses, including ended addresses still reserved. Each registration
  without an ID can leave another reservation even after the session ends.
- **Keeping 100 addresses free.** Registration accounts for the incoming
  mailbox and periodic cleanup checks all principals after expiring sessions
  and pruning old messages. The clean-up job and idle stream renewals also
  trigger due cleanup. Below 100 free slots, cleanup releases the oldest
  ended server-issued reservations first, breaking ties by address. It stops
  at 100 free slots or when no eligible reservations remain. This can shorten
  the 90-day window. Live sessions, permanent bindings and addresses named by
  any stored message as sender or recipient remain protected. A reconnect
  reuses an existing reservation before applying this capacity rule.
  Renewal keeps the current address and lease, including for listed-only
  sessions. At capacity, a caller
  can re-register any address it holds. A caller-chosen or pinned address
  needs a free slot, which pruning can provide once an issued address is
  eligible.
- **Listed without a mailbox.** A caller at capacity that registers without
  `session_id` is still listed: an ordinary caller gets a *listed-only*
  address starting with `s-listed-`. A verified workstation keeps its
  derived address as described above. The session renews, streams, closes, sends, and is grouped by
  workstation and start request like any other, but nobody can message it.
  `can_message` is `false` for every viewer and nothing is ever queued for
  it. Only a viewer the recipient policy lets message the session learns
  why: `find_agent_sessions` and the dashboard give that viewer
  `messaging: "unavailable"` with a `messaging_reason`, and a send from that
  viewer is refused with that reason. Anyone else sees
  `messaging: "not_permitted"` and gets the usual access refusal, so the
  owner's account state is not revealed. Every register answer carries
  `messaging` (`available` or `unavailable`) for the registering caller.
  Listed-only addresses do not count toward the 10,000 and are eligible for
  deletion 7 days after their session ends. A verified workstation's
  listed-only address remains while a stored message references it.
  A caller holds at most 1,000;
  at that limit the oldest ended ones are deleted first, and if all are live
  the registration is refused. When an ordinary caller re-registers a listed-only
  address and a slot is free, the session moves to a new issued address with
  a mailbox: the answer's `session_id` is the new address, `moved_from` names
  the old one, the listed-only one is closed and remembers where it moved, and
  its start request follows. A retry with the old address, for example after
  a lost answer, re-registers the address it moved to (a new lease, fencing
  the lost one) and never allocates another or lists the old one again, with
  or without a free slot, so one session stays one live row. A token whose
  `session` claim pins the old address is refused there, before anything is
  followed or any lease changes: it may only act for its own session. A listed-only address that no
  longer exists answers "ended" on the stream (close `4410`) to any caller,
  and registering it again issues a new address, never the old one.

## Receive stream

```
GET /mcp/agent-stream   (WebSocket)
Authorization: Bearer <registry JWT>
X-Kory-Agent-Session: <session_id>
X-Kory-Agent-Lease: <lease>
```

The token may be an ordinary registry JWT or a receive-only token. A
receive-only token may send `ping` frames, and `ack` frames for messages
this connection delivered, because acknowledging a delivered message is part
of receiving it. Acknowledging any other message returns an `error` frame and
leaves it queued.
A handshake without a valid token is refused (HTTP 403). Once the connection
is accepted, the server sends JSON frames:

| Frame | When |
|-------|------|
| `{"type": "ready", "session_id", "epoch", "expires_at"}` | Once, first. |
| `{"type": "message", "message": {...}}` | For each unacknowledged message, oldest first. |
| `{"type": "heartbeat", "expires_at"}` | Every 15 seconds. The open stream renews the session. |
| `{"type": "ack_result", "message": {...}}` | Answer to an `ack` frame. |
| `{"type": "error", "error", "code"?}` | A refused frame, or the reason before a close. |

The client sends `{"type": "ack", "message_id", "outcome", "reason"}` once
its router has accepted or refused a message. It may also send
`{"type": "ping"}`, which gets a `pong`. Frames are JSON text; a binary or
non-JSON frame closes the stream with `1003`. Client frames are answered
without waiting for the inbox check, which runs when a message is sent on
this instance, every second, and at each heartbeat, so pings do not cause
database work. Delivery pauses between messages to handle waiting client
frames (so an `ack` for each message as it arrives is answered promptly), to
send a due heartbeat, and resumes the same batch afterwards. No write
continues past the token's expiry: the stream closes with `4401` instead. While 32 client
frames wait to be handled, the server stops reading until it catches up. A
write the client does not take within 10 seconds ends the stream.

| Close code | Meaning | Client action |
|------------|---------|---------------|
| `4401` | The token expired, or [GitHub write access](decision-provenance.md#github-write-access) is due to be checked again. | Reconnect with a fresh token and the same lease. |
| `4403` | The token cannot act for this session, or its caller needs GitHub write access and lacks it. The `error` frame says which. | Stop; check the token's `sub`, `owner` and `session`. |
| `4409` | A newer registration replaced this lease. | Stop. This connection is obsolete. |
| `4410` | The session ended (closed or expired). | Register the same address, then reconnect. |
| `1013` | The database was busy, or GitHub could not be checked, while the stream opened. | Reconnect with the same token and lease. |

On PostgreSQL and MySQL all open streams of a process share one database
connection of their own, so a long save or import does not hold up a stream. A
poll that finds a lock held delivers nothing, keeps the stream open and is
repeated a second later. Client frames are answered in the meantime. When polls
take over 5 seconds, the log says so at most every 30 seconds, with counts and
times only: `Stream polls are slow: 3 of 12 open polls have waited over 5 s, the
longest 8.2 s`.

A message on another instance that shares the database arrives within one
second. A message on the same instance arrives at once.

### Delivery guarantees

- A message stays `queued` until the recipient's router acknowledges it.
  Each new connection, and each `receive_agent_messages` call, delivers every
  queued message again **under the same id**. The router must deduplicate by
  id. If the connection drops after the router accepts an interrupt but before
  Source gets the acknowledgement, the next connection delivers the same id,
  and the router must not interrupt a second time.
- Acknowledgement is idempotent. The first outcome is kept, and a repeated or
  contrary acknowledgement returns the stored one.
- A recipient holds at most 1,000 queued messages and a sender at most 500
  unacknowledged ones; a send past either limit is refused until messages are
  acknowledged or expire. Each delivery sends at most 50 messages.
- A sender that retries `send_agent_message` with the same `message_id` gets
  the first message back, even when the retry races the first request. No
  second message is queued. Reusing a `message_id` for a different body, mode
  or recipient is refused. A sender is its token's `kind`, `sub`, `owner`
  and `session` claims together: only that sender reads its messages' status
  and history, and its `message_id`s are its own.
- Statuses: `queued`, `accepted`, `rejected` (with the router's `reason`)
  and `expired`. A message expires when it is not acknowledged within
  24 hours or its recipient session ends.

## Who may message whom

One permission covers queueing and interrupting. The same rule applies to
MCP sends and to dashboard sends. A sender may message a session when the
first of these that holds is true:

1. The organization override "Allow all agents to communicate" is on.
2. The sender's person owns the session.
3. The owner granted the sender's person explicitly.
4. The owner's setting "Allow all team members to talk to my agents" is on
   and the sender is a team member: its person has a dashboard account on this
   instance, or it is a
   [verified workstation](#verified-shared-workstations).
   Toward an owner without a dashboard account, a workstation needs that
   owner's saved choice.

An unowned session can be reached only through the override, or by the same
agent `sub`. Discovery is open to everyone authenticated on the instance, and
each row says whether the caller may message it.

Members manage their own preferences in **Settings → Agent Settings →
Communication Preferences**. Team access starts on, with no grants: a member
who never saved preferences lets every team member reach their agents. An
owner who turns it off keeps it off. The default needs an owner with a
dashboard account, who can turn it off, or a session that a verified
workstation registered. Any other session whose owner has no account gets team
access only from a saved choice. Only a
dashboard administrator can change the organization override. Turning the
override on or off never changes anyone's saved preferences, so turning it
off restores them.

## Dashboard routes

These need a dashboard session. The caller is the signed-in person.

| Route | Purpose |
|-------|---------|
| `GET /api/registry/agents` | The live directory with `can_message`, plus `workstations` (every registered workstation), `is_admin` and `now` (the server's clock). |
| `POST /api/registry/workstations/{id}/starts` | Ask a workstation to start a session: `{repository, message, request_id}`. Owner or administrator only. |
| `POST /api/registry/workstations/{id}/starts/dismiss-missing` | Resolve a missing start with `{request_id}`. Returns the signed-in requester’s existing start or records the unused key as expired. |
| `GET /api/registry/workstations/{id}/pool`, `PUT /api/registry/workstations/{id}/reserve` | A workstation's account headroom and personal reserve. Owner or administrator only. See [Worker pool headroom](worker-pool-headroom.md). |
| `GET /api/registry/github-logins`, `PUT /api/registry/github-logins/{account}` | The GitHub login of each dashboard account. Administrator only. See [Worker pool](worker-pool.md#saving-github-logins). |
| `GET /api/registry/workstation-starts/{id}` | One start request, for its requester or an administrator. Use `client:{request_id}` in place of the server ID to recover a lost POST reply using the signed-in requester’s own key. |
| `GET /api/registry/agents/{id}` | One session, with the caller's messages to it and their status. |
| `POST /api/registry/agents/{id}/messages` | Send as the signed-in person: `{body, mode, message_id?}`. |
| `GET /api/registry/agent-settings` | The caller's own preferences, the team members they can grant, and the override. |
| `PUT /api/registry/agent-settings/personal` | `{allow_team, grants}` for the caller only. |
| `PUT /api/registry/agent-settings/organization` | `{allow_all}`, administrators only. |

## Workstations and remote starts

A workstation is a machine that runs agent sessions. It registers itself,
keeps one outbound WebSocket open and checks in every 20 seconds, so the
Agents page lists it even with no session running. Its owner, or a dashboard
administrator, can ask it to start a session.

Everything here is optional for existing clients. A session that sends no
association still registers and is listed under the workstation name it
reports, or under "Unknown workstation". Such a group is unverified: it has no
owner of its own and cannot start sessions. A session is listed under a
registered workstation only when Source verified its association, or when it
runs on a [verified machine](#verified-shared-workstations) that recovered that
workstation. A matching name never merges the two, so during a rollout one
machine can appear as a registered workstation and as an unverified group.

### Identity and rights

- **Owner.** A workstation's owner is the person its registering token's
  issuer vouches for, by the same rule as a session's owner. A token that
  names no person cannot register a workstation. Nothing in a request body or
  a display name decides the owner.
- **Credential.** Registration returns a `secret` once, or again to a
  [retry with the same key](#retrying-a-lost-reply) before the workstation
  first connects. Source stores only its
  SHA-256. Re-registering and connecting need the `workstation_id`, the
  `secret` and an ordinary registry JWT for the same person. An unknown id and
  a wrong secret get the same answer. The secret alone opens nothing: it sends
  no message, acts for no session and reads no directory.
- **Tokens refused.** A receive-only token and a repository-scoped credential
  can neither register nor connect a workstation.
- **Who may start a session.** A signed-in dashboard person who is the
  workstation's owner, or a dashboard administrator. Source checks this when
  the request is submitted and again when the workstation claims it; if the
  person lost the right in between, the claim is refused and the workstation
  never receives the message. Message grants, "all team members" and the
  organization override give no right to start a session, and no MCP tool
  submits a start request.
- **Organization.** As for sessions: the instance's database, signing key and
  dashboard accounts are the boundary. A token or workstation from another
  instance means nothing here.

### Registering

`register_workstation` (MCP tool on `/mcp`, ordinary registry JWT):

| Argument | Meaning |
|----------|---------|
| `name` | Required. The display name, at most 120 characters. Two workstations may share one. |
| `workstation_id`, `secret` | Optional, together: reuse the workstation registered earlier, after a restart. |
| `registration_key` | Optional, on a call without `workstation_id`: finds the same workstation again if the first reply was lost. See [Retrying a lost reply](#retrying-a-lost-reply). Ignored with `workstation_id`. |
| `client` | Optional. The program registering it. |

It returns `workstation_id`, `name`, `owner`, `checkin_interval_seconds`
(20), `inactive_after_seconds` (60), `stream_path`, and, only when a new
workstation was created or a lost reply is repeated, `secret`. Store the id and
the secret where they survive a restart. A person holds at most 200 workstations.

#### Retrying a lost reply

The first call can create the workstation and its reply still get lost. Without
the id and the secret, another call would create a second workstation. To avoid
that, make a random key, save it, and only then make the first call. Send it as
`registration_key` on every call that has no `workstation_id`. Use 32 random
bytes in URL-safe base64 (43 characters). A key is 43 to 128 characters of
`A-Z a-z 0-9 _ -`; anything else is refused. Keep it as private as the secret:
until the workstation connects, the key and a token for its owner return the
secret.

A call with a key adds `registration` to the reply:

| `registration` | Meaning |
|----------------|---------|
| `created` | A new workstation, with its `secret`. |
| `resumed` | The workstation this key made earlier, with the same `secret`. Nothing was changed, so a new `name` or `client` is not saved. |
| `closed` | The same `workstation_id`, without a `secret`. The workstation has connected or been recovered, or 24 hours have passed. If the secret is lost, use [workstation recovery](workstation-recovery.md). |

A key belongs to the owner in the token. The same key from another person makes
a separate workstation, and a display name never finds one. Source stores a
SHA-256 of the owner and the key, never the key. A key does not merge
workstations that already exist, and a machine that loses its key still
registers a second one. Repeats do not count against the 200.

### Workstation stream

```
GET /mcp/workstation-stream   (WebSocket)
Authorization: Bearer <registry JWT>
X-Kory-Workstation: <workstation_id>
X-Kory-Workstation-Secret: <secret>
```

The stream accepts an ordinary registry JWT or a short-lived, workstation-only
JWT. The latter must have the string audience `kory-source:workstation-stream`,
agent identity claims (`kind`, `sub`, `model` and `owner`), an expiration
(`exp`), and a signed `workstation` claim equal to `X-Kory-Workstation`.
It may also carry `iat`, `nbf` and `client`. It has no session or repository
scope, gateway proof, or decision evidence. Use an ordinary token for MCP
registration and the existing agent credentials for messaging.

Invalid JWTs are refused during the handshake (HTTP 403). Both credential
types require the registered workstation secret and matching owner. A
workstation has one live connection. A successful new connection replaces the
older one. On expiry, open a new connection with a fresh token. Frames are JSON
text, at most 256 KiB.

Deploy Source support before switching workstation clients to the scoped
credential. Earlier Source versions refuse its audience. Existing clients
can continue to use ordinary tokens during the rollout.

Server frames:

| Frame | When |
|-------|------|
| `{"type": "ready", "workstation_id", "connection_id", "checkin_interval_seconds", "inactive_after_seconds", "association", "awaiting_outcome"}` | Once, first. `awaiting_outcome` lists start requests this workstation claimed and has not reported on. |
| `{"type": "checkin_result", "association", "checkin_interval_seconds", "inactive_after_seconds", "headroom"?}` | Answer to `checkin`. `headroom` says whether a report in it was stored. |
| `{"type": "start_request", "request": {"id", "repository", "requested_by", "expires_at"}}` | A request is waiting on this connection. It does not carry the message. |
| `{"type": "claim_result", "request_id", "ok": true, "request": {"id", "repository", "message", "requested_by"}}` | The claim was accepted. Start the session now. |
| `{"type": "claim_result", "request_id", "ok": false, "code", "error"}` | The claim was refused. Start nothing. `code` is `forbidden`, `expired`, `unknown_request`, or the request's status. |
| `{"type": "outcome_result", "request_id", "status", "session_id"}` | Answer to `outcome`: what Source stored. |
| `{"type": "pong"}` | Answer to `ping`. |
| `{"type": "error", "error", "request_id"?}` | A refused frame. |

Client frames:

| Frame | Meaning |
|-------|---------|
| `{"type": "checkin", "repositories"?, "capacity"?, "headroom"?}` | Send at once after `ready`, then every 20 seconds. Each field that is present replaces what Source holds. |
| `{"type": "claim", "request_id"}` | Before starting a session. Repeating it on the same connection returns the same request. |
| `{"type": "outcome", "request_id", "outcome", "session_id"?, "code"?, "reason"?}` | After the attempt. |
| `{"type": "ping"}` | Optional. |

`repositories` is a list of at most 200 `{"key", "label"?, "available"?,
"reason"?}`. `key` is what a start request names: 1 to 200 characters of
letters, digits, `.`, `_`, `/`, `:`, `@` or `-`. It is an opaque identifier
that the workstation maps to a checkout itself, never a path or a command.
`available` defaults to true; `reason` says why a repository is not
available. `capacity` is `{"free", "total"}` session slots. A new connection
starts with nothing advertised, so a start is refused until its first
check-in. `headroom` is the optional account report in
[Worker pool headroom](worker-pool-headroom.md).

| Close code | Meaning | Client action |
|------------|---------|---------------|
| `4401` | The token expired, or GitHub write access is due to be checked again. | Reconnect with a fresh token. |
| `4403` | The token or secret cannot act for this workstation, or its caller needs GitHub write access and lacks it. | Stop; check the id, secret and the token's person. |
| `4408` | No check-in for 60 seconds. | Reconnect and check in. |
| `4409` | A newer connection replaced this one. | Stop. This connection is obsolete. |
| `1013` | The database was busy, or GitHub could not be checked, while the stream opened. | Reconnect. |

A frame that finds the database busy for 5 seconds gets an `error` frame and the
connection stays open. Send the frame again.

### Presence

Source judges presence on its own clock: it stamps each check-in when it
arrives and ignores any time a client sends. A workstation is **inactive**
after 60 seconds without a check-in (three missed) and shows when it was last
heard from. It stays listed. An online workstation with no session is
**idle**. A session that ends or disconnects only affects that session while
the workstation still checks in. `+` needs a live connection, so a
workstation whose socket dropped cannot be started on even before it turns
inactive.

### Associating a session with its workstation

`ready` and every `checkin_result` carry `association`: `{"token",
"expires_at"}`, valid for 15 minutes. The workstation hands the current token
to each session it runs. The session passes it as `workstation_association`
to `register_agent_session` (on every registration, including a reconnect) or
to `renew_agent_session`. Source verifies the token and lists the session
under that workstation. A missing, expired or forged token never fails the
call: the session registers unverified, and the result's `workstation_id` is
`""`. A renewal that omits the field keeps the association; a registration
that omits it clears it.

A session started for a start request also passes that request's id as
`launch_request`. Source accepts it only for a request its verified
workstation claimed. The requester then sees which session it is even if the
outcome frame is delayed.

### Start requests

1. A person submits `POST /api/registry/workstations/{id}/starts` with
   `{repository, message, request_id}`. `request_id` is their idempotency
   key. Source checks the right to start, that the workstation is connected,
   that it advertises the repository as available, and that it has a free
   slot. The request is `pending`, bound to the workstation's current
   connection, and expires in 60 seconds.
2. Source sends `start_request` on that connection. The workstation rechecks
   its own repository and capacity, then sends `claim`.
3. Source checks the requester's right again. On `ok: true` the request is
   `claimed` and the workstation has the message. It starts one session and
   submits the message through its normal session path. If Source cannot
   check admin access, it returns an error frame and leaves the request
   pending. Retry the same claim before its deadline.
4. The workstation sends `outcome`:
   - `started` with `session_id`, the address the session registered;
   - `partial` with `session_id` when the session exists but the first
     message was not delivered (`code` defaults to `message_failed`);
   - `failed` when no session exists, with a `code` such as
     `repository_unavailable`, `capacity_exhausted` or `launch_failed` (the
     default), and an optional `reason` of at most 500 characters. Never put
     the message in `reason`. Source discards the reason if it may echo
     the prompt or if the prompt was already erased. It still records the
     outcome, code and session ID.

Guarantees and limits:

- **One launch.** A repeated `request_id` from the same person returns the
  first request, in any state, and queues nothing. Reusing it for a different
  workstation, repository or message is refused (`request_id_reused`). Source
  offers a request to one connection and never offers it again.
- **Unclaimed requests expire** when their connection ends (`expired`, code
  `disconnected`) or after 60 seconds (`expired`, code `not_claimed`).
- **Lost confirmation.** A claimed request survives a dropped connection. The
  next `ready` lists it in `awaiting_outcome`, and `outcome` is accepted on any
  of the workstation's connections. The workstation must keep its own
  request-to-session record so it reports the session it already started
  instead of starting another. After 15 minutes without an outcome the request
  is `unconfirmed` (code `not_confirmed`). Source never sends it again; a later
  outcome is still recorded.
- **Session identity.** The first session to register or renew with a valid
  launch request binds its address to that request. An outcome must agree
  with this address. An outcome may also arrive before registration.
- **The first outcome is kept.** A repeated or contrary outcome returns the
  stored one.
- **The message** is stored only until the request finishes, is never logged,
  and is never in an audit record or a status reply.
- A workstation holds at most 20 open requests.

`POST .../starts` errors carry `{"detail": {"code", "message"}}`:

| Status | `code` | Meaning |
|--------|--------|---------|
| 400 | `invalid_request` | A missing message, a malformed repository key or `request_id`. |
| 400 | `repository_unknown` | The workstation does not advertise that repository. |
| 403 | `forbidden` | The caller is neither the owner nor an administrator. |
| 404 | `workstation_not_found` | No such workstation. |
| 409 | `workstation_offline` | The workstation has no live connection. |
| 409 | `repository_unavailable` | Advertised, but not available; `message` is the workstation's reason. |
| 409 | `capacity_exhausted` | The workstation advertised no free slot. |
| 409 | `request_id_reused` | The key was used for a different request. |
| 429 | `too_many_requests` | Too many starts are in progress on the workstation. |

A start request's `status` is `pending`, `claimed`, `started`, `partial`,
`failed`, `expired` or `unconfirmed`, with `code`, `reason` and `session_id`.

### Audit

`registry_workstation_audit` records each step of a start: `submitted`,
`refused`, `claimed`, `claim_refused`, `started`, `partial`, `failed`,
`expired` and `unconfirmed`, with the requester, the workstation and its
owner, the repository, the outcome, a code and the session. The same fields
are logged at INFO as `workstation start audit: ...`. Neither holds the
message. There is no screen for these records yet.

### The Agents page

Each registered workstation is an expandable bar with its name, owner,
status, agent count and a separate `+`. Unverified names and "Unknown
workstation" follow. The signed-in person's own groups start open. Which
groups are open and the owner and workstation filters are saved in the
browser. Before sending, the page saves the request ID without the message.
If local storage is unavailable, the current browser history entry holds
the ID for reloads. If both writes fail, the page still tracks the request
in memory across dashboard routes until the dashboard unmounts or reloads. A lookup that finds no record yet
keeps polling because the original submission may still arrive. A retry
uses the same key and original payload. Once the draft is gone, the page
can check the request but cannot resend it. Dismissing a missing start
asks Source to expire the unused key under the same lock as submission.
If submission won, the page follows that start. Otherwise Source returns
`expired` with code `dismissed` and a delayed submission using that key
cannot launch a session during the normal seven-day retention period.
Until Source replies or a poll confirms the outcome, Send stays locked.
A key conflict stays visible
until dismissed and never opens the unrelated session.

`+` is off, with the reason, for anyone but the owner and
administrators, for a workstation that is not connected, and for unverified
groups. An agent opens in a dialog at `/agents/{session_id}`.
