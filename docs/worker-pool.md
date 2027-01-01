# Worker pool

Reviews and dispatched tickets are shared jobs. Source sends each one to the
workstation with the most room. This page describes the rule and the HTTP
contract a workstation uses to take reviews. The account report it relies on is
in [Worker pool headroom](worker-pool-headroom.md), and tickets are in
[Ticket dispatch](ticket-dispatch.md).

## Two kinds of workstation

- **Dedicated.** Named in `KORY_SOURCE_DEDICATED_WORKSTATIONS`, a comma-separated
  list of workstation registration IDs, empty by default. It has no personal
  reserve. A seat worker that uses the shared review token
  (`KORY_SOURCE_AUTO_REVIEW_TOKEN`) belongs to the dedicated pool too.
- **Personal.** Every other registered workstation.

Until a personal workstation reports its accounts, polls for reviews and has an
owner with a saved GitHub login, every review runs on the dedicated pool.

## How a workstation is chosen

1. Take the review's first model choice. The choices are the `prefer=` list of
   the router line that starts the prompt. A ticket, and a review with no
   choices, uses auto mode instead.
2. Among the workstations with room for it, take the one with the most.
3. If there is none, try the next choice.
4. If no choice has room anywhere, a dedicated workstation whose room is unknown
   takes the job.
5. Otherwise the job waits in the queue.

**Room** is a percentage: the unused share, less the reserve. It must be above
zero. A workstation that is 20% used with a 50% reserve has 30 points. Room does
not adjust for plan size.

- **A known model.** Its best signed-in account that serves the model. An account
  has the room of its tightest session or weekly window. A window whose `scope`
  names only other models is left out; one that Source cannot read counts. A
  window without a `reserve_kind` is a spend meter and is left out.
- **Which account serves a model.** One of its reported `models` is that model, or
  has the choice as a word in its name.
- **Auto mode.** The lower room of the overall session and week. If either is
  missing, the room is unknown.
- **The reserve.** The larger of the personal reserve and the account's own
  reserve for that kind of window. The overall numbers use the personal reserve.
- **Bursts.** Each shared job started since the last reading lowers room by 5
  points. A review counts once, whatever number of calls it makes.
- **Ties** go to a dedicated workstation, then to the one that got a shared job
  least recently.
- **An old reading** is one read more than 3 minutes ago, by `read_at` or by when
  it arrived, whichever is earlier. Keep the workstation's clock in sync, and do
  not resend old numbers with a new `read_at`. A personal workstation without a
  current reading is not chosen.

A review's workstation is chosen at its first call. Later calls stay there while
it keeps polling. Only a workstation that asked for a new review in the last 30
seconds is a candidate, so nothing waits for a silent or full machine.

A review waits as long as it takes for a workstation to get room. While a dedicated
workstation keeps polling and only room is missing, the wait uses none of the
call's 30 minutes, the review's retries or its 3-hour limit. The call gets its
full time when a workstation claims it.

A call waits this way only if a workstation that may run it has a signed-in account
for one of its models. Otherwise it keeps its 30 minutes and times out.

If no dedicated worker polls, the pool is down: the call times out 30 minutes
after the last such poll, and the review is retried as after any other outage. A
personal workstation that polls does not change that. A wait for a place on a
[machine that is full](review-pipeline.md#how-many-review-calls-run-at-once)
still counts toward the 30 minutes.

If the registry database cannot be read, the shared-token workers take the
oldest call, as they do without the pool.

## Rules for personal workstations

- **Never its owner's own pull request.** Source compares the pull request
  author's GitHub login with the login saved for the workstation's owner. If
  either is unknown, or the author is a bot, the review goes elsewhere.
- **Only repositories it lists** as available in its check-in.
- **No paid extra usage** for a review. The offer says so; the workstation
  enforces it.
- **One dispatched ticket at a time**, and only where the owner turned on Ticket
  execution. The reserve is the only limit on the number of reviews.
- **No history imports**, and no calls without a pull request, such as decision
  checks.

The reserve never stops a running ticket: Source checks it when a ticket is
claimed. For a review, the workstation applies it while the review runs.

An owner controls their own workstation and could tamper with a review that runs
there. The first rule lowers that risk. It does not remove it.

### Saving GitHub logins

An administrator links a dashboard account to its GitHub login. An owner cannot
do it. Without a login, that owner's workstations get no reviews.

| Route | Purpose |
| --- | --- |
| `GET /api/registry/github-logins` | `{"logins": {"person@example.com": "example-login"}}` |
| `PUT /api/registry/github-logins/{account}` | `{"github_login": "example-login"}`. An empty string clears it. `404` for an unknown account, `400` for text that is not a login. |

Both give `403` to anyone else. Update the login when a person renames their
GitHub account; Source cannot see the change.

## Taking reviews

A workstation polls over HTTPS. It does not use the workstation stream, because a
call can reach 8 MB and a stream frame cannot.

Send the association token from the last check-in in
`X-Kory-Source-Workstation-Association`, and no `Authorization` header. The token
lasts 15 minutes and opens only the routes below. Any process that holds it can
take reviews as that workstation.

### 1. Poll and claim

`POST /api/auto-review/work`

```json
{"exclude": ["aw_1"], "new_reviews": true, "conversations": []}
```

| Field | Meaning |
| --- | --- |
| `exclude` | The IDs of every call in progress. **This renews them.** Send an empty list when there are none. |
| `new_reviews` | `false` when the machine is full. It then gets only closes and turns of the listed `conversations`. |
| `claim` | `false` renews and takes nothing. |
| `import_capacity` | Ignored for a personal workstation. |

`204` means there is nothing for this workstation now. Calls can still be waiting
for others. `200` is a claimed call:

```json
{
  "work_id": "aw_2",
  "claim_id": "ac_1",
  "request_id": "ar_1",
  "close": false,
  "body": {"prompt": "…", "model": "auto", "priority": "review", "timeout_seconds": 1800},
  "timeout_seconds": 1800,
  "queue_wait_seconds": 1.5,
  "pool": {
    "workstation_id": "w-00000000000000000000000000000001",
    "dedicated": false,
    "reserve_percent": 50,
    "model": "opus",
    "paid_usage": false
  }
}
```

Keep `claim_id` and send it with the answer or the hand-back. Every claim gets a
new one, also when the same workstation takes a call again.

`body` is the relay request, unchanged. Run it under these terms:

- `reserve_percent`: stop using an account at 100 minus this, or minus the
  account's own reserve if that is larger. It is 0 for a dedicated workstation.
- `model`: the choice this workstation has room for now, or `null` when Source
  does not know. The other choices stay in the prompt's router line.
- `paid_usage`: `false` on a personal workstation. A dedicated one does not get
  this field.

### 2. Renew

Poll at least every 30 seconds with the call in `exclude`. The bundled worker
waits one second after a healthy empty poll and two seconds after a failed poll.
After 30 seconds without a poll, another worker may take the call. A
call left out of `exclude` is offered to the same workstation again.

A renewal does not keep a call the workstation may no longer run, for example
because it stopped listing the repository. Source releases that call, and an
answer to it gets `409`.

### 3. Answer

`POST /api/auto-review/work/{work_id}` with `claim_id`, and `text` and
`actual_model`, or `error`, as a shared-token worker sends them. `409` means that
claim no longer holds the call. Drop the result.

### 4. Hand back

`POST /api/auto-review/work/{work_id}/hand-back` with `{"claim_id": "ac_1"}`.

Use it when every account that could run the call is at its reserve. The reply is
`{"work_id": "aw_2", "state": "queued"}`, and `409` if that claim no longer holds
the call or its time ran out. Then stop working on it.

The call goes back to the queue with its full time, and the review is open to
every workstation. It is not a failure or an interruption, so it uses none of the
review's retries. This workstation is skipped for the review until it sends a
newer reading. After ten hand-backs a call keeps the time it has left.

A new workstation cannot continue a kept conversation. Source does not offer it
that turn. The review opens a new conversation with the whole transcript, which
uses no retry.

An ended review can still have a close waiting for its worker. Source stores the
close before publishing the review and the worker acknowledges it independently.

## Shared-token workers

Nothing changes for a worker that sends the shared token. It may add
`X-Kory-Source-Workstation-Association`: when that names a dedicated workstation,
its reading ranks the worker. Any other workstation there is ignored. A worker
that names none has no reading, so it comes after every known room.

`python -m mira.auto_review.worker` sends that header with each poll when
`KORY_CODE_ROOT` names the relay's data folder. It reads the token from
`workstation/association.json` there before every poll, because the relay
replaces it about once a minute. If the file is missing, unreadable, malformed
or expired, the worker logs the reason once and polls without the header. With
`KORY_CODE_ROOT` unset it sends no header and logs nothing. The token goes only
to `KORY_SOURCE_URL` and, for [tickets](ticket-dispatch.md#the-worker-asks-the-relay-claims),
to the relay on the same machine that issued it. Neither request follows a redirect,
and answers do not carry it.
