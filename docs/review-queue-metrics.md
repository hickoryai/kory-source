# Review queue metrics

While automatic reviews are on, the server writes JSON lines to
stdout. A log pipeline can turn them into metrics and alerts without an agent,
an endpoint or a token. Cloud Logging, for example, reads each line as
`jsonPayload`. There is no setting for them.

The lines hold numbers, the reviewer role and the outcome. They never hold a
repository, a pull request, a title, a prompt, a person or an id.

The event and field names are a contract. A log-based metric that reads them
must change with them.

## `review_queue`: the line, once a minute

```json
{"event":"review_queue","queued_reviews":3,"running_reviews":2,"oldest_review_age_seconds":184.2,"waiting_calls":1,"oldest_call_wait_seconds":12.5}
```

| Field | Value |
| --- | --- |
| `event` | Always `review_queue`. Filter on it. |
| `queued_reviews` | Reviews waiting to start, including one waiting to retry. |
| `running_reviews` | Reviews in progress. |
| `oldest_review_age_seconds` | Seconds since the oldest queued or running review was first queued. `0` when there is none. |
| `waiting_calls` | Model calls that no worker holds and whose review is still running. |
| `oldest_call_wait_seconds` | Seconds since the oldest of those calls was created. `0` when there is none. |

- The numbers come from the database, so they cover every instance. All
  instances together write at most one line per clock minute.
- A retry or a restart keeps the first queue time. A review that never
  finishes stays counted, and its age keeps growing.
- A push starts a new review with its own queue time. The queued review it
  replaces leaves the count. A pull request that is pushed often can
  therefore wait a long time without a high age.
- A call whose worker stopped polling counts as waiting again. A call past its
  deadline, a request to close a conversation, and a call that belongs to no
  review are left out.
- A worker at its machine's limit leaves new calls in the queue. They count as
  waiting, with their own creation time, until a worker takes them. See
  [How many review calls run at once](review-pipeline.md#how-many-review-calls-run-at-once).
- A failed read drops that minute's line. If no instance runs, there is no
  line at all, so an alert on these numbers also needs a no-data alert.

## `review_finished`: one line per finished review

```json
{"event":"review_finished","role":"gate","outcome":"posted","queued_to_finished_seconds":412.7,"run_seconds":398.1}
```

| Field | Value |
| --- | --- |
| `event` | Always `review_finished`. Filter on it. |
| `role` | The reviewer role, such as `gate` or `opinion`. |
| `outcome` | `posted`, `skipped`, or `superseded` when the replacement review stopped an older run. |
| `queued_to_finished_seconds` | Seconds from first queued to the terminal outcome, with every retry. |
| `run_seconds` | Seconds the last attempt ran. `0` when the review never started. |

- A queued review replaced before it starts writes no line.
- A skipped review that is queued again later is a new review with a new queue
  time.
- Turning a repository off cancels its queued and running reviews without a
  line for each.
- The line is written after the result is saved. If the process stops between
  the two, that line is lost.

## `review_usage`: what a finished review sent to its models

```json
{"event":"review_usage","role":"gate","outcome":"posted","decisions":"checked","tokens":"reported","input_tokens":84210,"cached_tokens":61000,"output_tokens":5120,"model_calls":9,"sent_bytes":702133,"resends":0,"lookup_bytes":{"get_context":31022}}
```

| Field | Value |
| --- | --- |
| `event` | Always `review_usage`. Filter on it. |
| `role`, `outcome` | As in `review_finished`. `outcome` is also `superseded` when a newer push replaced the review. |
| `decisions` | `checked`, `unchecked`, or `not_run` when the review ended before the check. |
| `tokens` | `reported` when the model gave its own counts for every call, else `estimated`. |
| `input_tokens`, `cached_tokens`, `output_tokens` | Tokens over all calls. |
| `model_calls`, `sent_bytes` | Model calls, and the bytes of their prompts. |
| `resends` | Times a model was sent text again, because its session was lost. |
| `lookup_bytes` | Bytes that lookups returned, by tool. |

- The numbers add up every attempt of the review. The line is written once.
- An answer that a later attempt reuses is counted once, in the attempt that
  asked for it.
- An estimated call counts one token for each four characters, and its cached
  tokens are unknown. The counts are only as real as the relay that runs the
  model: a relay that returns no `usage` with its answer gives estimates.
- The same numbers go to Datadog as metrics when it is on. See
  [Datadog tracing](datadog-tracing.md#review-metrics).

## `review_call_claimed`: one line per first worker claim

`review_call_claimed` reports `ready_to_claim_seconds` for each model call of a
review when its first worker claim commits. Retakes and reoffers leave this
distribution unchanged. Standalone judgments, conversation closes and the
worker's network travel are outside the measurement. Report its median, 90th
percentile and maximum over a fixed UTC day alongside the live queue's
oldest-call samples.

## Example log filters

In Cloud Logging:

```text
jsonPayload.event="review_queue"
jsonPayload.event="review_queue" AND jsonPayload.oldest_review_age_seconds>1800
jsonPayload.event="review_finished" AND jsonPayload.outcome="posted"
jsonPayload.event="review_call_claimed"
```

The second filter matches one line for each minute in which some review has
been unfinished for more than 30 minutes. Choose the limit in the log pipeline.

## Attempt and publication timing

`auto_review_attempts` has one row per run. `requested_at` is the original
queue time for the first run or the preceding attempt's end for a retry.
`started_at`, `ended_at`, and `end_reason` describe that run. An open run has
`ended_at = 0`. After an unexpected loss, the executor records the end when
it acts on the expired lease. For an in-progress retry brought forward from
before this instrumentation, the previous queue update is the available
starting point. Historical work cannot be recovered from the queue table.

The Activity wait column averages each included review's accumulated queue
gaps. The Activity review-time column averages logged review events. For
automatic reviews, a review event measures the publishing attempt from
start to recorded publication. The dashboard review-time chart shows the
95th percentile of those review events and of accumulated wait, grouped
by day. Reviews missing historical attempt records have no wait sample.

The worker's `auto review AI turn` log records elapsed time calling the
seat, with the review request, work ID, claim ID, and stage (`review` or
`decisions`). The elapsed time covers the seat call and excludes waiting
for worker pickup and submitting the response. Kept answers used without
a seat call do not produce a turn. A worker from before the stage field
was populated may report `unknown`.

For the share published within five minutes on a chosen day, use the
following query on the application database. Replace the two Unix timestamps
with the start of the chosen day and the start of the next day in the
reporting timezone. This counts publications confirmed on that day, even
if a request started the previous day. `gate` is the required review.
The recorded confirmation time may be later than the actual post when a
retry finds an existing result.

```sql
WITH published AS (
    SELECT role, finished_at - created_at AS seconds
    FROM auto_review_requests
    WHERE state = 'posted' AND finished_at >= 1798675200 AND finished_at < 1798761600
    UNION ALL
    SELECT role, finished_at - created_at AS seconds
    FROM auto_review_history
    WHERE state = 'posted' AND finished_at >= 1798675200 AND finished_at < 1798761600
)
SELECT role, COUNT(*) AS published,
       SUM(CASE WHEN seconds <= 300 THEN 1 ELSE 0 END) AS within_five_minutes,
       100.0 * AVG(CASE WHEN seconds <= 300 THEN 1.0 ELSE 0.0 END) AS percent
FROM published
WHERE role IN ('gate', 'opinion')
GROUP BY role;
```

For an individual review, `finished_at - created_at` on its posted request
row gives the full duration. The same measurement is emitted as
`queued_to_finished_seconds` on `review_finished` with `outcome = 'posted'`.
