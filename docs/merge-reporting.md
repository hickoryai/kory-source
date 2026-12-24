# Reporting merges without a webhook

Kory Source marks a decision `merged` when the work that recorded it reaches
its target branch. With the GitHub App installed, the `pull_request` webhook
does this. A deployment that GitHub cannot reach, or a team that lands work by
pushing a branch such as `wip/foo` straight onto `staging`, gets no webhook.
Have CI report the merge instead.

## How a merge is matched

A decision records its repository, branch and
agent session. It records no commit. The report carries no source branch, so a
claim in the reported `repo` matches when:

- its session is in `session_ids`, or
- verification evidence in that repository names its session and was recorded
  at `head_sha` or one of `commit_shas` (`put_evidence` with `tested_revision`).

Pass `session_ids` whenever CI knows them, for example from commit trailers.
A report that matches nothing changes nothing and answers
`"matched_by": ["none"]`.

The report has no source branch, so a session that worked on more than one
branch of the same repository is matched as a whole: a report naming it marks
every claim from that session merged and gives every work object from it this
merge commit, whichever branch they were recorded on.

Each matching claim moves exactly as a webhook merge moves it:

- `merged`, with `merge_commit` set to `merge_sha`;
- `merged_with_conflict` when it is a live record with an unresolved
  conflict. A merge never resolves a conflict and never makes an agent's
  record a person's.

A work object in the reported `repo` whose session matched gets
`merge_commit` set to `merge_sha`. Its `delivery_state` does not change: no
delivery state means merged, and `shipped` is left for a person to set.

A claim already `merged` or `merged_with_conflict`, and a work object that
already has a `merge_commit`, are skipped, so a report can be replayed safely.

## Decisions follow their ticket's pull request

A decision belongs to a ticket when its `ticket` field names it, or the
ticket's work item links it with `records`. Its build status follows the
ticket's pull request, read only from what Kory Source already stores: other
decisions on the ticket that a PR event or reported merge moved, and the
merge commit a reported merge set on the ticket's work item. There is no
GitHub call and no match on PR titles.

Each repository follows its own pull request: a decision moves only on the
ticket's pull request in the decision's repository, and a work item's merge
commit counts only for the work item's repository. A pull request or a
report for one repository never changes another repository's decisions, so a
CI key scoped to one repository cannot move decisions elsewhere. A change
copied from following one ticket is recorded with that ticket and is never
evidence of another ticket's pull request, so a decision that belongs to two
tickets cannot make the second look like it has two.

Only a ticket with exactly one pull request in that repository is followed. A pull request is
its PR link; a merge commit that no stored decision ties to a link counts as
a pull request of its own. A ticket holding more than one (an epic, a
coordinator ticket, or a ticket whose PR was closed and opened again),
merged, open or closed, is left as it is: the stored data cannot say which
of them built a decision, and a false `merged` would hide an unbuilt decision
from the unbuilt-decision audit.

- The ticket's merged PR moves `stated`, `in_progress` and `submitted`
  decisions to `merged` (`merged_with_conflict` with an unresolved
  conflict), with the PR link and merge commit, when the decision was
  recorded no later than the merge. The merge time is when the source says
  the PR merged: GitHub's `merged_at`, or a report's `merged_at`. It is not
  when Kory Source received the event, so a late webhook or report does not
  count a decision recorded in between as built. A decision recorded after
  the merge stays as it is: that PR cannot have built it. So does every
  decision when no stored merge carries a merge time: a report sent without
  `merged_at`, only the work item's merge commit, or a merge recorded before
  merge times were stored.
- The ticket's open PR moves `stated` and `in_progress` decisions to
  `submitted`. A PR stops counting as open once a decision carrying it was
  merged or abandoned.
- A status never moves backward, and an `abandoned` decision is left alone.

It runs on a pull request webhook, on a reported merge, when a decision is
recorded with a ticket, and when work links a decision with `records`. Each
change is the PR event's own transition, so it is logged in the decision's
history.

Decisions recorded before this can be repaired once:

```bash
python -m mira.registry.realization follow-tickets                 # dry run
python -m mira.registry.realization follow-tickets --ticket ABC-1   # one ticket
python -m mira.registry.realization follow-tickets --apply          # write
```

The report lists:

- `changes`: each decision with its old and new status, the PR, the merge
  commit and the record it came from (`source`);
- `skipped`: decisions left as they are, with the `reason`
  (`recorded_after_merge`, `no_merge_time`, or `other_pull_request` when the
  decision is already tied to a different PR or merge commit, such as another
  ticket's), the decision's `created_at` and the PR's `merged_at`;
- `tickets_without_pr`: tickets with live decisions and no PR found, per
  `repo`;
- `tickets_with_several_prs`: tickets holding more than one PR in a `repo`,
  with the PRs (`pull_requests`). Their decisions are not moved.

A dry run opens the registry read-only, takes no lock and writes nothing. A
second run changes nothing.

## Credentials

The report uses the agent API keys from [`/mcp` without a gateway](mcp-standalone.md).
Give CI its own key and list the repositories it may report for:

```json
[{"sha256": "<hex digest of the raw key>", "sub": "example-ci",
  "kind": "agent", "repos": ["example/repository"]}]
```

`repos` takes `owner/name` or `owner/*`. The key's list becomes the minted
token's `repos` claim. A token without that claim, such as a person's token or
one minted with `mira registry mint-token`, cannot report a merge.

## The command

```bash
export KORY_SOURCE_AGENT_KEY=...   # from the CI secret store
mira registry observe-merge \
  --server https://registry.example.com \
  --repo example/repository \
  --target-branch staging \
  --base-sha "$BASE_SHA" \
  --head-sha "$HEAD_SHA" \
  --merge-sha "$MERGE_SHA" \
  --merged-at "$(git log -1 --format=%cI "$MERGE_SHA")" \
  --session-id "$SESSION_ID"
```

It exchanges the key at `POST /api/registry/token`, posts the merge, and prints
the ids that changed. It exits non-zero when the key, the token or the report
is refused, or when a reply is not the JSON it expects. `--server` must use
`https://`; plain `http://` is accepted only for `localhost` or a loopback
address, so the key never crosses the network in cleartext. `--pr-number`, `--commit-sha` (repeatable), `--session-id`
(repeatable) and `--merged-at` are optional. Pass `--merged-at`, the time the
merge happened in ISO-8601, so the ticket's other decisions can follow the
merge; without it only the matched claims move.

### GitHub Actions example

```yaml
on:
  push:
    branches: [staging]
jobs:
  observe-merge:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: pip install mira-reviewer
      - env:
          KORY_SOURCE_AGENT_KEY: ${{ secrets.KORY_SOURCE_AGENT_KEY }}
        run: |
          args=()
          for sha in $(git rev-list "${{ github.event.before }}..${{ github.sha }}"); do
            args+=(--commit-sha "$sha")
          done
          mira registry observe-merge \
            --server https://registry.example.com \
            --repo "${{ github.repository }}" \
            --target-branch staging \
            --base-sha "${{ github.event.before }}" \
            --head-sha "${{ github.sha }}" \
            --merge-sha "${{ github.sha }}" \
            --merged-at "$(git log -1 --format=%cI "${{ github.sha }}")" \
            "${args[@]}"
```

## The HTTP route

`POST /api/registry/observe-merge` with `Authorization: Bearer <registry JWT>`:

```json
{"repo": "example/repository", "target_branch": "staging",
 "base_sha": "<sha>", "head_sha": "<sha>", "merge_sha": "<sha>",
 "pr_number": 12, "commit_shas": ["<sha>"], "session_ids": ["<session id>"],
 "merged_at": "2026-01-15T10:00:00Z"}
```

`merged_at` is ISO-8601 with a date and a time, read as UTC without an offset.

| Status | Meaning |
|--------|---------|
| `200` | `{"changed": [ids], "matched_by": [...]}`. |
| `400` | A field is missing or malformed. SHAs are 7 to 64 hex characters. |
| `401` | No token, or one that does not verify. A raw agent API key is not a token. |
| `403` | Plain HTTP to a host that is not loopback, a token with no `repos` claim, or a `repos` claim that does not include `repo`. |

## GitHub commit status (opt-in)

Set `MIRA_GITHUB_COMMIT_STATUS=1` to have each automatic gate review also set
a commit status on the reviewed head, with context `kory-source/gate`:
`failure` when the review has a Blocker, `success` otherwise. It is off by
default. Opinion reviews never set one.

The review itself is still a `COMMENT`. Kory Source adds no required check;
whether `kory-source/gate` is required is your branch protection setting. The
GitHub App needs the **Commit statuses: write** permission. A status that
cannot be posted is logged and never fails the review.

## GitHub check for each review

With automatic reviews on, each reviewed commit gets one GitHub check named
`Kory Source review`. It shows where the review stands and changes in place.
See `docs/review-pipeline.md` for what each state shows.

The GitHub App's **Checks: write** permission is the on switch. There is no
setting. An organization owner grants it. Kory Source looks for it when it
starts and every 10 minutes after that, so a grant needs no restart. Without it,
Kory Source posts no check and writes one log line.

This is separate from the commit status above, which needs its own permission
and its own setting. Kory Source never makes the check required. Do not require
it in branch protection: a commit whose review never started has no check.
