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
  delivered. The MCP tools for registering, renewing, sending, discovery and
  polling require an ordinary token. An open receive-only stream still renews
  its session through heartbeats. Ordinary tokens omit `aud`: a token with any
  other `aud`, including an empty one, is refused everywhere.
  A Kory Source that predates this audience refuses receive-only tokens, so an
  issuer can switch to them without widening access anywhere.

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

Renew, close, receive and acknowledge need a token with the registering
token's `kind`, `sub` and `owner` claim exactly as signed, plus the current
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
- **Ownership.** Another principal cannot register an address someone else
  holds, including a token with the same `sub` but a different `kind`.
- **Consistency.** Registration, renewal, close, delivery, acknowledgement,
  sends and settings writes each check and write under one database lock
  shared by every instance, so a replaced lease never closes, drains or
  acknowledges its replacement's inbox, and a send racing a close is either
  refused or expired by it.
- **Retention.** Finished messages are deleted 7 days after they were sent.
  An ended session's details (task, repository, workstation and the other
  metadata) are cleared 7 days after it ends. An address the caller chose,
  or a token's `session` claim pinned, stays bound to the principal that held
  it for good, so a destination a sender saved never reaches someone else.
  Only the server can create a new address starting with `s-` (in any letter
  case); register without `session_id` to get one. While its row exists, the
  same principal can re-register it by passing it as `session_id` or through
  a pinned `session` claim. An issued address becomes eligible for pruning
  once its session has been ended for more than 90 days and no stored message
  names it as sender or recipient, even if a token pins it. Its principal can
  still re-register it until the periodic prune deletes it. Once pruned,
  nobody can register it again, including with a pinned token. Retention never deletes
  an address the server did not issue, so a pinned or chosen address of any
  other form stays bound to its principal. A caller holds at most 10,000
  addresses, including ended addresses still reserved. At capacity, a caller
  can re-register any address it holds. Fresh registration requires a free
  slot, which pruning can provide once an issued address is eligible.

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
| `4401` | The token expired. | Reconnect with a fresh token and the same lease. |
| `4403` | The token cannot act for this session. | Stop; check the token's `sub`, `owner` and `session`. |
| `4409` | A newer registration replaced this lease. | Stop. This connection is obsolete. |
| `4410` | The session ended (closed or expired). | Register the same address, then reconnect. |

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
4. The owner turned on "Allow all team members to talk to my agents" and the
   sender's person has a dashboard account on this instance.

An unowned session can be reached only through the override, or by the same
agent `sub`. Discovery is open to everyone authenticated on the instance, and
each row says whether the caller may message it.

Members manage their own preferences in **Settings → Agent Settings →
Communication Preferences**. Team access starts on, with no grants: a member
who never saved preferences lets every team member reach their agents. An
owner who turns it off keeps it off. The default needs an owner with a
dashboard account, who can turn it off; a session owned by someone without
one gets team access only from a saved choice. Only a
dashboard administrator can change the organization override. Turning the
override on or off never changes anyone's saved preferences, so turning it
off restores them.

## Dashboard routes

These need a dashboard session. The caller is the signed-in person.

| Route | Purpose |
|-------|---------|
| `GET /api/registry/agents` | The live directory with `can_message`. |
| `GET /api/registry/agents/{id}` | One session, with the caller's messages to it and their status. |
| `POST /api/registry/agents/{id}/messages` | Send as the signed-in person: `{body, mode, message_id?}`. |
| `GET /api/registry/agent-settings` | The caller's own preferences, the team members they can grant, and the override. |
| `PUT /api/registry/agent-settings/personal` | `{allow_team, grants}` for the caller only. |
| `PUT /api/registry/agent-settings/organization` | `{allow_all}`, administrators only. |
