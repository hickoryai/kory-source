---
name: ship-pr
description: Ship an authorized GitHub pull request in the current repository. Push the branch, open or update the PR, verify required checks and exact-head review, then merge using the repository's permitted method. Use for "ship it", "ship pr", "merge it" or "get this to prod".
---

# ship-pr

First read [Repository and skill paths](references/repository.md). It says which
copy of the scripts to run and which repository rules apply.

"Ship" means **merged into the default branch**. The review bar is the
[Kory Source gate](references/kory-source-gate.md). `main` below stands for the
repository's default branch.

## Preconditions

- The user asked for this ship, or a live grant covers this PR and head.
- The work is committed on a branch named the way this repository asks.
- The checks this repository's instructions require have passed. Do not ship
  unverified work.

## Sequence

0. **Author self-review before the push.** Follow
   [the author pass](../review-pr/references/author-pass.md). Record a pass for
   this commit, then push. Each later push needs a new record, a new comment and
   a description update.
1. **Push. Rebase only when needed.** Use `git push --force-with-lease`. Rebase
   only for a conflict, a required CI failure that a fix on `main` resolves, or a
   rule of this repository. Never rebase to catch up or to retry a flake. Rebase
   and push as separate commands. Reasons and recipes:
   [Rebase only when needed](references/rebase-only-when-needed.md).
2. **Open the PR as a draft.** If none exists, run
   `gh pr create --draft --body-file <session-folder>/body.md`. The body holds the
   author section and what the repository's PR template asks. Write the file in
   [this session's own folder](references/repository.md#session-folder),
   `${TMPDIR:-/tmp}/kory-session-<session id>`, never at a shared path such as
   `/tmp/body.md`. Kory Source reviews drafts.
3. **Loop on the draft until the Kory gate holds on its exact head and no finding needs
   a fix**, or the ship waiter prints `outage-draft`. Reportable Warnings can stay open.
   Then run `gh pr ready <n>` and earn the bar again on the head after ready.
   Order: [Draft-first loop](../finalize-pr/references/draft-first-loop.md).
   - A Blocker blocks. Warnings get one fix cycle for the whole PR, not one for each
     round, and marking the PR ready does not start another. See "One Warning cycle" in the
     [gate reference](references/kory-source-gate.md). After it, report a Warning and do not
     push for it. A round with only such Warnings has no push and no re-review request:
     go on once the gate holds. A `HUMAN ATTENTION:` finding never blocks and needs no push. List it for
     the user.
   - A Blocker for a change that departs from a decision, or for a major change nobody
     asked for, has two ways out: change the code so that the conflict is gone, or
     cite a person's live decision on the finding. Correct it first. Ask the user only
     when no correction resolves it, and say which ones you tried. Your own record
     never settles it.
   - After the first reviewed version, a round where only the opinion review has findings
     causes no wait and no push. Fix a real opinion Blocker. Answer the others in one
     line each. See "Opinion-only rounds" in the
     [gate reference](references/kory-source-gate.md). Without a real Blocker, the round
     has no batch to push and no re-review to request: post the lines and go on once the
     gate holds.
   - A failed required check is a finding. Fix it with the review findings.
     Optional checks are informational. Never wait for them, rerun them or start
     a fix cycle for them.
   - **Batch every fix into one push**, when the round has something to fix. Collect the
     Blockers, the Warnings and every failed required check. Fix, test, record the pass,
     then push once. Include valid later opinion Warnings that have arrived in an
     already-required push. When the PR's one Warning cycle is used, Warning fixes can
     join a push that a Blocker or a failed required check needs, but they never start one.
   - Post one PR-level summary per batch that starts with `🤖`. Do not reply inline.
     When the batch fixed Warnings, it has the `Warning fix cycle: used at <sha>` line.
     The summary cites the first kept deviation. When the round has no fix batch,
     post that citation in its own PR-level comment that starts with `🤖`, without a
     push. Each further one gets its own PR-level comment that starts with `🤖`.
     Follow the citation rule under "Severities" in the
     [gate reference](references/kory-source-gate.md).
   - Then request the re-review with Kory Source's `request_review` MCP tool or a
     separate PR comment that says only `@kory-source re-review`. After the first reviewed
     version, if the round has only opinion findings and no real opinion Blocker, skip
     the re-review request, push, and wait for those opinions, including for a finding
     settled by a cited live decision. The gate and required CI still decide. Never push
     to get a review.
   - Fix nits and clear bugs. A finding that does not block and names a design detail
     no decision covers never waits for the user: take the safest reading and write it as
     an assumption in the PR body.
4. **Merge on green required CI and the review bar**, both on this exact head.
   Read the gate reference again on the final head.
   - Start `scripts/wait-for-pr-feedback.sh --ship <n>` and act on its verdict
     (see "Drive the endgame"). Merge only after `complete` with `bar=kory` or
     `bar=outage-waiver` and zero Blockers.
   - Use the verdict's full `head=` sha for the final review read and the merge.
     For an outage waiver, add `--outage --report` to that read, so any Blocker on
     the head still blocks. The waiter's `outage waiver` line on stderr names the basis.
   - Answer the opinion findings. With `bar=kory`, a real opinion Blocker stops the
     merge. So does a Warning on the first reviewed version that had no fix cycle yet.
     With `bar=outage-waiver`, any Blocker in the `--outage --report` read
     stops it, also one you dispute. See "Opinion findings at merge" in the gate
     reference.
   - Run the preflight. It prints the permitted merge method:

     ```bash
     <ship-pr>/scripts/ship-target.sh <n> <full-sha>
     ```

   - After the preflight passes, use one of these two merge commands. Only the basis line
     that the same waiter run printed with this verdict counts, for the same `head=`. A
     line from an earlier run does not.

     **For an outage waiver with `basis=declared`, or with no such line:** without the line
     the waiver can rest on a declaration, so check for one. If `declared` fails, nothing
     merges. Start the waiter again. See "Confirmed outage waiver" in the gate reference.

     ```bash
     python3 "<support>/kory_source_ship_outage.py" declared &&
     gh pr merge <n> --repo <owner/repo> <printed-method> --match-head-commit <full-sha>
     ```

     **For `bar=kory`, or an outage waiver with `basis=down` or `basis=stalled`:**

     ```bash
     gh pr merge <n> --repo <owner/repo> <printed-method> --match-head-commit <full-sha>
     ```

     `<printed-method>` is the flag the preflight printed. If the head moved, wait for the new
     head's verdict. **Do not use `gh pr merge --auto`**: it fires on green CI and
     merges past open findings. Never use an admin override. Follow a required
     merge queue.
   - A merge from a worktree can print a local cleanup error after the remote
     merge worked. Check `gh pr view <n> --json state` before you try again.
5. **On a required CI failure**, show the failing check and its log lines as they
   are, fix it on the branch, and go back to step 1. The PR stays ready. Never
   merge over a failed required check.
   - A known flake gets `gh run rerun <run-id> --failed`, not a push. It keeps the
     sha, so the review stays valid. Rerun at most twice. A third failure is real
     until proven otherwise.
   - `cancelled`, `queued` or an hours-long `in_progress` is not a code failure.
     Read [CI that is not a code failure](references/ci-outage.md) first.
6. **The ship is done at MERGED.** Do not wait for a deployment unless the user or
   the repository asks for it. To confirm one, ask whether this commit is in what
   is serving, not whether a deploy ran: a deploy that starts after your merge can
   still have been cut before it.
7. **Close the loop.** Follow the repository's after-merge steps, if it names any.
   Mark the ticket done when the tracker did not do it by itself. Take the ticket
   id from the PR, not from the deleted local branch.
8. **Stacked PRs.** Merge the base-most PR first. GitHub retargets the rest. Go
   back to step 1 when the next PR was also asked for.

### Checked-in commands and queries

SQL, runbook commands and documentation snippets can be right at review and broken
at merge, because a schema or tool changed in between. When the diff holds any,
check them again before the merge.

- Run only what is read-only. A block that writes, deletes, deploys or starts a
  job is not a check. Verify it by reading, or in a local throwaway copy. If that
  does not settle it, say so in the PR and let the human decide.
- Take the text from the rendered page, not your editor. Make errors stop the
  command. Read the output: an empty result still exits 0.

### Never push to a green, reviewed PR to make it current

When CI is green and the review is clean on this head, merge it even if `main`
moved. A catch-up push resets both for no gain. The exception is a repository that
requires branches to be up to date.

## Drive the endgame

Once the PR is ready, steps 3 to 5 are yours through the merge. Stopping without
the waiter has not shipped anything.

**The wait is `<ship-pr>/scripts/wait-for-pr-feedback.sh --ship <n>`, run in the
background from the repository checkout.** It exits with one verdict when there is
something to read.

- **Kory Code or the kory CLI:** use the router's `background_start` with the
  script as `command` and `["--ship", "<n>"]` as `args`. Leave `wake_on_exit` on
  and end the turn.
- **Claude Code on a laptop:** run the script path itself with the Bash tool's
  `run_in_background`. Claude Code resumes you when it exits. No setup is needed on
  macOS. The waiter takes its helpers from the merge base.
- **Another CLI:** use its background tool when that resumes you. Otherwise run it
  in the foreground with a budget below the tool's time limit, and start it again
  while it prints `none`.

| Verdict | Do |
| --- | --- |
| `kory` | Collect all Warnings before the push. Fix every Blocker first and batch the fixes with any failed required checks. Warnings get one fix cycle for the whole PR. While the cycle is unused, a valid gate Warning or a valid opinion Warning from the first reviewed version can start one Warning fix push. Include valid later opinion Warnings that have arrived in any already-required push. Later opinion Warnings alone never start a push, a re-review request or a wait. After a push, request the re-review and restart without an ack. Handle a Warning-only verdict without a push only if the cycle is used or every Warning was declined after reading the code or is covered by the later opinion-only rule. If a Warning-only verdict is handled without a push, report the remaining Warnings and restart with the verdict's `ack=` if supplied, even if the cycle is unused. |
| `ci-failure` | Fix the failed required checks. When `also=kory` is present, handle those review findings in the same batch. Include valid later opinion Warnings that have arrived in the required check fix push. Push once. |
| `waiting-for-kory` | Request the review. Post one comment for that head. Start the waiter again. |
| `review-failed` | The review failed without a result. Request it once for that head and start the waiter again with the `ack=`. When it fails again, report the reason. |
| `outage-draft` | Mark the PR ready. Start the waiter again. |
| `sha-changed` | Read the new head, then start again. |
| `closed` | Stop and report it. Do not reopen the PR. |
| `none` | Start the waiter again. |
| `complete` | Apply step 4. |

Contract and traps: [Waiting on a PR](references/ci-wait.md).

A helper agent can run the fix loop. Give it the gate rule, the push rules, the
one-summary rule and these stops: a finding that needs a design choice, a real
test failure it cannot explain, and a rebase conflict. On those it reports and
does not act.

## Several PRs

Ship them in order, oldest first, with PRs in the same area one after another.
Merge each green, reviewed PR as it is. On a conflict GitHub cannot resolve, stop
that PR, report it, and go on with the rest.

## Do not

- Write your own CI or review poll. The waiter is the wait.
- Push a branch before its author pass is recorded for that sha.
- Call "PR created" shipped.
- Merge with failed or pending required checks, or resolve rebase conflicts blind.
- Treat green CI as a clean review, or a waiter's `complete` as "no findings".
- Chain the review read and the merge in one command. Read the output, then merge
  in the next call. A finding can arrive seconds before the checks settle.
- Call a finding stale unless an earlier round read it. Pull all findings every
  round.
- Ship someone else's PR without being asked.
