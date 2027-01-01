# One route for every pull request review

Every review Kory Source builds is finished by one step and published by one
route. A rule added there applies to every review.

## Who calls it

| Entry point | Builds the result with | Publishes with |
| --- | --- | --- |
| Automatic gate and opinion reviews (`auto_review/runner.py`, `auto_review/poster.py`) | `ReviewEngine.review_snapshot` | `publish_review` |
| `ReviewEngine.review_pr`: the `mira review <url>` CLI and the platform webhook handlers (`platforms/handlers.py`) | `ReviewEngine.review_pr` | `publish_review` |
| Review API (`review_api/runner.py`) | `ReviewEngine.review_snapshot` | Returns JSON; nothing is posted. It runs `finish_review` |
| `mira review --stdin` | `ReviewEngine.review_diff` | Prints. It runs `finish_review` |

## Request a fresh review

On an open GitHub pull request, comment `@kory-source review` or
`@kory-source re-review`. With the review executor enabled, an eyes reaction
acknowledges a request. The bot replies if it cannot queue the review.
The usual review command permissions apply. With the executor disabled,
the commands use the existing interactive reviewer.

MCP callers with access to the repository can use `request_review` with
`repo` (for example, `example/project`) and `pr_number`. This requires an
installed GitHub App and a running review executor. Pass `expected_head_sha`
to reject a changed head and reuse an `idempotency_key` when retrying a call.
The result includes `request_id`, `head_sha`, `status` and `created`.
Concurrent requests for the same head share a run. A new request after
completion starts a fresh run, even after a 5/5 review. Earlier reviews
remain on GitHub. Check the submitted review and commit on GitHub to
confirm publication.

## Pushes whose webhook was lost

GitHub does not send a refused webhook again. Every 5 minutes, and when it
starts, one instance (`auto_review/missed_pushes.py`) lists the open pull
requests that changed in the last 24 hours. It queues the usual reviews for a
newest commit that has no request on record and is at least 10 minutes old.
GitHub does not say when a commit was pushed. Its age counts from the pull
request's last update, or from when the sweep first saw the commit if that is
earlier.

- It asks GitHub for the newest commit again right before it queues. A push that
  arrives in between keeps its place.
- It queues nothing while reviews are paused or the repository is disabled. Once
  they are on again, it queues the commits that were pushed in the meantime if
  the pull request changed in the last 24 hours.
- It does not recover a lost `@kory-source review` comment, or a force-push back
  to a commit that already had a request.
- A sweep that queues something logs
  `auto review recovered missed pushes count=2`, and one
  `auto review queued missed push` line for each commit.

## See where a review stands

MCP callers with access to the repository can use `get_review_status` with
`repo` and up to 100 `pr_numbers`. It answers for each pull request's newest
commit from stored records. It never starts a review or calls GitHub.

Two kinds of caller may ask, only while the
[corpus policy](decision-provenance.md#corpus-access-boundary) is active and only
for a repository it lists:

- A `registry-jwt` reader in that policy.
- A shared machine's own account, once the machine has
  [recovered its workstation](workstation-recovery.md#review-status). It needs no
  entry in the policy and gets nothing else from it.

Everyone else gets `not found`.

| State | Meaning |
| --- | --- |
| `none` | No review is on record |
| `queued` | The review has not started |
| `waiting` | The review is waiting for room on a review account |
| `reviewing` | The review is running |
| `retrying` | A model failure, restart or GitHub failure stopped it, and it will run again |
| `skipped` | It ended without a usable result. `reason` and `next_step` say more |
| `passed` | It finished with no Blocker |
| `blockers` | It found a Blocker, or scored 2/5 or lower |
| `superseded` | A newer push replaced this commit |

A posted 5/5 review of any role settles the commit, unless the latest gate
review still has a Blocker. Otherwise the gate review settles it. `roles` holds
each role's own state, and `settled_by` names the role that decided. A review
whose required repository rule did not finish is `skipped`, never `passed`. An
unfinished decision check does not change the state: the review says
`Decisions were not checked.` and is settled by its other findings.
Blockers that a recorded decision settled are not counted. A `null` count means
the stored records cannot confirm the number.

`mira.auto_review.status.review_statuses` holds this rule. Use it for every
display of a review state. It also accepts a named older commit. For several commits
of one pull request use `commit_statuses`, which reads the stored rounds and findings
once and applies the same rule.

A push can start review while the preceding commit is still running. After
GitHub confirms the new head, an obsolete automatic review of the same role
ends as superseded. Requests for a specific review result and in-flight GitHub
posting recovery keep their existing path. A worker receives cancellation for
obsolete model calls on its next poll. The new review reads open and settled
decision findings from the recorded history.

### What runs at the same time

A review has two parts, and they start together once the commit's diff is read:

- **The review.** The walkthrough, the code, security and dependency checks and the
  repository rules run together. Then one call checks the findings and the next writes
  the summary, because each needs the result before it.
- **The decision check.** It reads the whole pull request diff, also when the review
  reads only what a push added. It has its own time and text limits.

The review posts when both parts have ended, so it takes as long as the slower one. An
unfinished decision check still posts as `Decisions were not checked.` When the review
part fails or is stopped, its decision check stops too and runs again with the next run.

### Retries after an unreadable answer

A gate review first asks the model to correct an answer it cannot read, then asks the
other models in the same run. When none gives a usable review, the commit is queued
again by itself:

- **When.** At once, then after 2 minutes, after 10 minutes and then every hour. Every
  second run starts with the other gate model.
- **Until.** A review posts, a newer commit replaces this one, the pull request closes,
  or 24 hours pass since the first failure. After that the review is `skipped`, and the
  next pull request event or a requested review starts again. A retry that could not
  start before then does not run.
- **Outages.** A model or GitHub outage during these retries uses the same schedule, so
  it does not end them.
- **What you see.** The state is `retrying`. `reason` names the failure and the time of
  the next retry, in UTC. It names the newest failure, which can be an outage. `max_attempts` is `null`, because time ends the retries.
  When the first retry fails too, `retry_at` is set and the check on GitHub shows
  "Action required" until the next retry starts. `failed_at` and the check's
  `completed_at` are the time of that failure, so each failure can be told apart. An unreadable answer that comes back
  every time has a cause that retries do not fix, so someone should read the logs.
- **Sooner.** A requested review starts the waiting retry now and allows 24 more hours.
- **Posting.** A finished review that GitHub does not accept yet is not one of these
  retries. It keeps its own schedule, also when a run passes its deadline.

The gate never passes without a posted review. The late review alert keeps counting
while a commit waits for a retry.

## The check on GitHub

When the GitHub App has the **Checks: write** permission, each reviewed commit
carries one check named `Kory Source review`. Other tools find it by that exact
name. `mira.auto_review.review_check` takes the state from `commit_statuses`:

| Review state | Check |
| --- | --- |
| `queued`, `waiting` | Queued |
| `reviewing`, `retrying` | In progress |
| `passed` | Success |
| `blockers` | Failure |
| `retrying` with a `retry_at` | Action required, with the time of the next retry |
| `skipped` | Action required |
| `superseded` | Neutral |
| `none` | No check |

- **It corrects itself.** The executor compares each commit's state with what
  the check last showed (`auto_review_checks`) and writes only a difference. This
  runs every 5 seconds in the background, and a full comparison runs every 5
  minutes and after a restart. A review never waits for it.
- **One instance writes.** An instance that a newer release has replaced stops
  before its next write (see "Releases and shutdowns"). Another one takes over
  when the writer stops, or after 60 seconds of silence.
- **A failed write is retried** after 10 seconds, then at growing intervals up to
  one hour. A GitHub rate limit pauses every write for that installation.
- **A new check needs recent activity.** A commit without a check gets one only
  while its review is live or changed in the last 24 hours. An existing check is
  updated at any age.
- **Pull requests that share a commit share its check.** It shows the first of
  these that applies: `blockers`, `skipped`, `reviewing`, `retrying`, `waiting`,
  `queued`, `passed`, `superseded`.
- **A repository disabled in Kory Source gets no new check.** One that is already
  open is still finished.
- **If GitHub refuses to change a check,** that check becomes neutral and a new
  one with the same name takes over. Both steps are logged.

## How many review calls run at once

Each review call runs its own router process on the machine that holds the
relay. The seat worker (`python -m mira.auto_review.worker`) takes only as many
as that machine's memory holds. The rest wait in the queue and keep their age.

- **The limit.** One call for each 2 GiB of physical memory, rounded down, and
  at least one. A router process peaks below 1 GiB, so about half the memory
  stays free. The worker logs `review_limit` when it starts.
- **Set it yourself.** Set `KORY_SOURCE_WORKER_REVIEW_LIMIT` to a positive
  integer in the worker's environment and restart it. Do this when the relay
  runs on another machine, or when more than one worker uses the same relay.
- **What counts.** A one-off call counts while it runs. A kept conversation
  counts once, from its first turn until it closes, because its process stays.
  If no close arrives, it stops counting after
  `KORY_COMPLETION_CONVERSATION_IDLE_SECONDS` (600 by default). If you change
  that value for the relay, set the same value for the worker.
- **At the limit.** The worker keeps polling, so it keeps the calls it runs. It
  still takes closes and the next turns of its open conversations. Standalone
  decision judgments and history imports neither count nor wait.
- **Logs.** The worker writes one line when calls start to wait for a place and
  one when none is waiting any more, with the counts.

A wait counts toward a review call's own deadline, 30 minutes from when it was
queued. The router inside the service does not use this limit.

Upgrade the service before the workers. An older service rejects the new poll
fields with a 422, so a newer worker gets no work from it. An older worker
works with a newer service and has no limit.

## Which machine runs a review

A review goes to the machine whose coding accounts have the most room, and its
later calls stay there. Engineers' own workstations can take reviews with their
own identity. See [Worker pool](worker-pool.md) for the rules, the polling
contract and how a review is handed back.

## Diagnosing a skipped automatic review

A skip with code `final_review_posted` is not a failure. The commit earned a
5/5 while this review waited in the queue, and no posted review of that commit
scored lower or went without a verified score. The review never started, so
there is no seat call to look up. Request a review to run one anyway. The gate
review is not skipped this way while `MIRA_GITHUB_COMMIT_STATUS=1`, because
only a gate review sets the commit status.

For any other code:

Find the automatic-review request for the pull request's head SHA. Use its
request ID to look up the failed attempts in `auto_review_work`. Each work ID
identifies one seat call and appears in the runner's seat failure log. The
optional `failure_reason` records an HTTP status with a recognized relay state,
such as `http_502:router_failed`, or a transport category, such as
`transport_connect`. An empty reason can occur with an older worker or a
failure without a recognized diagnostic. Use attempt timestamps and available
relay logs to investigate further.

Obtain separate authorization for any recovery. The legacy gate replay
requires an administrator, independent confirmation of invalid model output,
and a skipped request that is eligible for the current open head. After an
authorized recovery, read the pull request's current head from GitHub and
verify that the submitted review's commit and the `kory-source/gate` status
both match that SHA. A status on an earlier SHA cannot satisfy the current gate.

## Automatic decision review

Automatic gate and opinion reviews use a versioned set of instructions, an
output schema and a formatter installed with Kory Source. Enabled repositories
get the check on upgrade without adding configuration. Kory Source reads any
existing Investigate review-mode section or decision review reference from the
frozen PR base as supplemental context under the packaged evidence rules.
Those files and local review commands remain available for use in the checkout.

The automatic pass renders with the packaged Node formatter when Node is
available and with the equivalent Python renderer otherwise. Repository
formatters are never loaded by the automatic reviewer. Required-decision
Blockers still use the same review and gate path, and a person can cite a
live decision to resolve one even when the repository has no review skills.
An incomplete pass shows
`Decisions were not checked.` The outcome record includes the package revision,
frozen head and failure reason in the review log and when results are saved
for posting retries.

**An unfinished check never holds a review back.** The gate review tries the
check up to three times inside one time limit, then posts with its own score and
findings and counts as the gate review. A Blocker in the code still blocks. So
does a conflict with an earlier decision that the check had already proved
before it stopped.

**What the check reads.** `get_context` lists the decisions that apply as pages
of 20 short rows: first those linked to the changed files, then those that share
a concept, then the company-wide ones, with people's records first in each
group. `get_decision_chain` gives a full record. The check is complete only
after every person's live record in all three groups was listed. An answer given
before that is sent back.

**Limits.** All text sent to the model in one check, with every resend, may
total twice the first prompt plus a fixed amount. Near the limit the model is
told to finish. Past it, the check ends as unchecked.

| Variable | Default | Use |
| --- | --- | --- |
| `KORY_SOURCE_DECISION_CHECK_SECONDS` | `600` | Time for the check, with its retries |
| `KORY_SOURCE_DECISION_CHECK_EXTRA_BYTES` | `400000` | Bytes it may send beyond twice its first prompt |

## Finishing: `mira/core/review_finish.py`

`finish_review(result, diff_text)` runs after the last change to the findings,
for example after decision Blockers are attached. It is idempotent.

- **Confidence ceiling.** The walkthrough rates confidence before the findings
  exist. Any Blocker holds the score at 2 or below ("Do not merge"); three or
  more Warnings hold it at 3 or below ("Needs review"). The score is never
  raised.
- **Anchoring.** A comment outside every right-side hunk of the pull request
  diff is never dropped. It goes in the review body under "Findings GitHub
  could not anchor", so it still counts toward the score.

## Publishing: `mira/review_publish.py`

`render_review(result, diff_text, options)` builds one review body, in this
order:

1. heading: the automatic reviewer's head preamble, or the review summary heading;
2. decisions section;
3. summary, with check-status wording removed;
4. key issues;
5. walkthrough, with its confidence;
6. findings that could not be anchored;
7. model footer, then any routing footer.

It calls `finish_review` itself, so the score it shows comes from the findings
it carries. `publish_review` is the only caller of a provider's `post_review`.
The GitHub, GitLab and Forgejo providers only transport the `RenderedReview`,
anchored to the reviewed commit (`options.commit_sha`), never to whatever
commit is newest.

The automatic reviewer stores `posted_confidence` from the same rendered
review it posts, so a head whose review has a Blocker is never treated as a
final 5/5 review. That score is the clamped walkthrough score, and only when
the walkthrough's own confidence field was rendered; text such as
"Confidence: 5/5" in a summary or finding is ignored, and a review with no
rendered field stores 0. When the gate adopts a review already on the pull
request, it stores the lower of the score that review shows (read with the
provider's `get_review_body`) and this result's clamped score, or 0 when that
score cannot be verified. When this result has no score, a verified adopted
score of 2/5 or below is kept and a higher one records 0. A body with more than one walkthrough marker cannot
be verified. An adopted review at 2/5 or below reports `failure` on the gate
commit status.

When a provider rejects the inline batch, it posts one body-only review on the
same commit with the walkthrough and every finding
(`RenderedReview.body_with_all_findings`), and raises if that fails too.
Findings are never posted one by one. GitLab anchors discussions with the
base, start and head SHAs of the one diff version whose head is the reviewed
commit; with no such version, every finding goes in the note. A failure to
list the versions raises instead. GitLab writes the review note before any
discussion, so a failed note leaves no discussion for a retry to duplicate,
and an inline finding that fails even as a plain note raises. Before writing,
GitLab reads the merge request's discussions and skips a note, or an inline
note at the same path, line and head, only when the token user wrote it with
exactly the same body. Another user's note, or a different note on the same
line, never stands in for a finding. When the token user is unknown, nothing
is skipped.

`review_pr` posts one review with the walkthrough in its body. It no longer
posts a "Reviewing this PR…" placeholder or a separate walkthrough comment.
The description summary block, when `review.pr_summary` is on, is written by
`publish_review` after the review.

The uncited-decision advisory (`registry/uncited.py`) is a separate PR
conversation comment, not a review, and is outside this route.

## Guard

`tests/test_review_route.py` fails when any module other than
`review_publish.py` calls `post_review`, or `review_publish.py` calls it more
than once, when a provider's `post_review` builds
body text, or when anything other than `review_finish.py` applies the
confidence ceiling.

For a review served by the built-in local seat, a turn has two minutes to
show its first model or tool activity and another two minutes after each
such update. The seat closes the router when this window expires and
returns the same confirmed timeout that lets the review retry the unfinished
turn. The existing overall call deadline still applies. Local logs use
`local review call ended reason=` with `no_start`, `no_progress`, `deadline`
or `shutdown`. A worker that forwards calls to a relay uses the relay's
completion limits.

## Releases and shutdowns

Each instance that runs automatic reviews keeps a row in `auto_review_runners`
with its release and start time. The release is the image version, plus the
Cloud Run revision (`K_REVISION`) when there is one.

- **A replaced instance takes no new reviews.** It is replaced while an instance
  of another release that started later was seen in the last 60 seconds. It
  finishes the reviews it already runs. Copies of the same release all take
  reviews.
- **Start order decides, not the version number.** A rollback that starts an
  older version therefore takes over. If the rollback only sends traffic to an
  older instance that is still running, the newer one keeps taking reviews until
  it stops. Then the older one resumes.
- **Every time comes from the database clock.** For an equal start time, the
  instance with the larger id counts as the later one.
- **If the newest instance stops, an older one resumes at once.** If it dies
  without a clean stop, that takes about 60 seconds.

An orderly shutdown does not count toward the limit of three interruptions. A
crash, an out-of-memory kill or a frozen process never reaches the shutdown
code, so its lease lapses and that counts. A review that a shutdown stops runs
again and keeps the answers it already has.

Allow at least 10 seconds between the stop signal and the kill. That is Cloud
Run's fixed limit and Docker's default. The server waits up to 5 seconds for
open connections, then up to 2.5 seconds for reviews to stop. The rest is for
database writes.

### What a review keeps when it runs again

A model failure, a shutdown or a lapsed lease puts a review back on the queue
under the same request. Its next run uses the model answers that request already
saved and asks only for the rest.

- **Same request only.** A new commit or a new review request reuses nothing.
- **Same question only.** `auto_review_work.replay_key` is a hash of the
  requested model and the full text. For a review with lookups, that text is the
  whole transcript. A release that changes a prompt makes that call run again.
- **Usable answers only.** A failed answer, one from the wrong model or a lost
  session, or one that the review could not read is asked for again. So is the
  check for overlapping pull requests.
- **A call that a worker still answers is taken over.** The next run waits for that
  answer instead of asking again, and continues the call's session. An answer that
  arrives between the two runs is kept for the next one. The model, the routing line
  and the full text must be the same. A call that no worker holds any more is asked
  again at once. A new commit takes over nothing. A call the next run does not need
  is closed with its session.
- **Each answer is used once in a run,** and never when the routing line now
  excludes the company that gave it.
- **The decision check never reuses a finished answer.** It runs in full each time.
  It can take over its own call that a worker was still answering.

Reused answers go through the same checks as new ones, and the footer names their
models. They add no tokens, model calls or lookup bytes to `review_usage`. Each
run logs its counts:

```text
auto review answers request=ar_0123 reused=6 asked=2 taken_over=3 asked_again=1
```

`asked` counts the new calls. `asked_again` counts those of them that an earlier run
had asked without an answer.

Shutdown writes one text log line for each review that must run again:

```text
auto review requeued at shutdown request=ar_0123 ran_seconds=1412
```

Count the lines that share a `request` to see how often releases restarted one
review. No limit stops that.
