# Review queue metrics

While automatic reviews are on, the server writes two kinds of JSON lines to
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
| `outcome` | `posted`, or `skipped` when the review ended without posting. |
| `queued_to_finished_seconds` | Seconds from first queued to posted or skipped, with every retry. |
| `run_seconds` | Seconds the last attempt ran. `0` when the review never started. |

- A review replaced by a newer push writes no line.
- A skipped review that is queued again later is a new review with a new queue
  time.
- Turning a repository off cancels its queued and running reviews without a
  line for each.
- The line is written after the result is saved. If the process stops between
  the two, that line is lost.

## Example log filters

In Cloud Logging:

```text
jsonPayload.event="review_queue"
jsonPayload.event="review_queue" AND jsonPayload.oldest_review_age_seconds>1800
jsonPayload.event="review_finished" AND jsonPayload.outcome="posted"
```

The second filter matches one line for each minute in which some review has
been unfinished for more than 30 minutes. Choose the limit in the log pipeline.
