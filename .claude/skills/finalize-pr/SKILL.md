---
name: finalize-pr
description: Take the current work to a finished, review-ready PR. It does everything /ship-pr does EXCEPT the merge. Makes sure a ticket and a correctly named branch exist, self-reviews, opens a DRAFT PR, loops the Kory Source gate on the draft, marks it ready, then fixes required CI and earns the gate again on the final head. Use when the user says "finalize pr", "finalize-pr", "get this review-ready" or "finish this PR (don't merge)". STOPS at a green, reviewed, ready PR. The human owns the merge (that is /ship-pr).
---

# finalize-pr

First read [Repository and skill paths](../ship-pr/references/repository.md). It says
which copy of the scripts to run and which repository rules apply. `main` below stands
for the default branch.

## Hard rule: never merge, never deploy

- Never run `gh pr merge`, with any flag, or the REST merge endpoint.
- Never start a deployment.
- Do not mark the ticket done. That happens at the merge.
- "Finished" means all three: the PR is marked ready, required CI is green on the head,
  and the [Kory gate](../ship-pr/references/kory-source-gate.md) holds on the head. An
  absent gate review is not finished: request it once for that head and keep waiting.
- The outage waiver belongs to an authorized `/ship-pr`. Run the waiter without `--ship`.
  It cannot waive a missing review, so in an outage keep waiting and say that the gate is
  pending.
- When the diff holds SQL, runbook commands or snippets, name in the handback what has to
  run again at the merge ([traps](references/review-loop-traps.md)).

"Now merge it" in a later turn is `/ship-pr`. Do not merge from this skill.

## 0. Ticket

Use the ticket the user named, or the one in the branch name or commits. Create one only
when the repository's workflow needs a ticket and none exists. Follow the repository's
tracker rules, or the [work-ticket skill](../work-ticket/SKILL.md). Take the title and description
from the actual diff. Ask for the project when it is unclear.

## 1. Branch

Name the branch the way this repository asks. Stay on a branch that is already right.

- On `main`: `git fetch origin`, then `git checkout -b <branch> origin/main`. Changes that
  are not committed come along.
- On a wrongly named branch: cut the new branch from `origin/main` the same way, then
  `git cherry-pick` the commits left on the old one.
- In a worktree you may not be able to check out `main`. The command above does not need
  it. Do not touch a checkout that another session uses.

## 2. Author self-review before the push

Follow [the author pass](../review-pr/references/author-pass.md) on the commit you will
push. Fix Blockers, commit, then record the pass before `git push`. Each later push needs
a new record, a new comment and a description update. Run the checks this repository's
instructions require.

## 3. Push and open a draft

Push without a rebase: `git push --force-with-lease -u origin <branch>`. Rebase only as
[this rule](../ship-pr/references/rebase-only-when-needed.md) says.

```bash
gh pr create --draft --base main --head <branch> --title "<title>" --body-file <session-folder>/body.md
```

The body holds the author section and what the PR template or `CONTRIBUTING.md` asks. Use
`--body-file`, because `\n` inside a quoted `--body` stays a backslash and an n.
Write the file in [this session's own folder](../ship-pr/references/repository.md#session-folder),
`${TMPDIR:-/tmp}/kory-session-<session id>`, never at a shared path such as `/tmp/body.md`.

Show the full PR URL as soon as it exists, and in every status update after that.

## 4. Loop on the draft until the Kory gate holds

For section 5, the draft is clean when the Kory gate holds on its exact head and
no finding needs a fix. Reportable Warnings can stay open.

Each round:

1. **Read the gate of this head**, with the review body and all inline findings. "No
   inline findings" is not "no findings". CI green is not review clean.
2. **Sort the findings.** A Blocker blocks. Warnings get one fix cycle for the whole PR,
   not one for each round ("One Warning cycle" in the
   [gate reference](../ship-pr/references/kory-source-gate.md)). After it, report a Warning
   and do not push for it. When only reportable Warnings remain, skip steps 4 and 5.
   Go to section 5 when the Kory gate holds on this exact head. If the gate is still
   pending, do step 6. Pass the verdict's `ack=` only if the waiter supplied it.
   Fix nits and clear bugs. When a finding that does not block names a design detail
   that no decision covers, take the safest reading, write it as an assumption in the
   PR body and go on. A Blocker for a change that departs from a decision, or for a major
   change nobody asked for, stays until you change the code so that the conflict is gone,
   or cite a person's live decision on it. Any other decision note is information: do not hold the
   PR or ask the user for it. A `HUMAN ATTENTION:` finding never
   blocks: apply the owner's recorded rules, fix what you can, and list the
   rest in the report. A failed required check is a finding of the same round.
   After the first reviewed version, a round where only the opinion review has findings
   causes no wait and no push. Fix a real opinion Blocker and answer the others in one
   line each ("Opinion-only rounds" in the
   [gate reference](../ship-pr/references/kory-source-gate.md)). When a push is already
   required, include valid later opinion Warnings that have arrived. In an opinion-only
   round without a real Blocker, post the lines and skip steps 4 and 5. Go to section 5 once
   the gate holds. Until then, step 6 waits for the gate only.
3. **When a finding and the code disagree, read the code** on the pushed branch, and the
   path the caller really reaches:

   ```bash
   git show origin/<branch>:<path> | grep -n "<the guard the finding says is missing>"
   ```

4. **Push the batch once**, after step 2 records the commit. Never push to get a review.
5. **Post one PR-level summary** that starts with `🤖`. Do not reply inline. When the push
   fixed Warnings, it has the `Warning fix cycle: used at <sha>` line. The
   summary cites the first kept deviation. Each further one gets its own PR-level comment
   that starts with `🤖`. Follow the citation rule under "Severities" in the
   [gate reference](../ship-pr/references/kory-source-gate.md). Then request the re-review with
   Kory Source's `request_review` MCP tool or a separate PR comment that says only
   `@kory-source re-review`. Do not ask for another reviewer. When every finding of a round is
   a kept deviation, there is no batch to push: post the first citation as its own comment on
   the current head, each further one the same way, then request the re-review.
6. **Wait with `<ship-pr>/scripts/wait-for-pr-feedback.sh <n>`** in the background. How to
   start it and what each verdict means: [Waiting on a PR](../ship-pr/references/ci-wait.md).
   `review-failed` means the review failed without a result: request it once for that head,
   and report the reason when it fails again.
   `waiting-for-kory` means request the review once for that head, start the waiter again
   and say so.

## 5. Mark ready, then CI and the bar again

1. `gh pr ready <n>` when the draft is clean. It can start another CI run on the same sha.
   Check that the run registered before you trust a green read.
2. Wait again. On a required CI failure, a gate Blocker, a gate Warning while the PR's one
   cycle is unused, or a real opinion Blocker, fix and push. On the first reviewed version,
   an opinion Warning that has arrived still gets its one fix cycle here. A cycle used on
   the draft does not start again on the ready PR. Include valid later opinion Warnings
   that have arrived in an already-required push. Report any remaining Warnings. The PR
   stays ready.
3. After every push the new head needs its own gate review. Follow section 4, step 5 after
   each push. After the first reviewed version, when the round has only opinion findings
   and no real opinion Blocker, post one line per finding on the current head. If the
   user's live decision keeps a deviation, cite it as section 4, step 5 says. Do not request
   a re-review, push, or wait for those opinions. The gate and required CI still decide.
   In other rounds where a live decision keeps a deviation and no push is needed, follow
   section 4, step 5 on the current head.

Order and edge cases: [Draft-first loop](references/draft-first-loop.md).

## 6. Report and stop

When the PR is ready, required CI is green and the gate holds on the head:

- Read the gate once more. Answer the opinion findings as "Opinion findings at merge" in
  the gate reference says. After the first reviewed version, only a real opinion Blocker
  needs a push. In an opinion-only round, a finding settled by a cited live decision needs
  no re-review, push, or wait.
- Never push again just to catch up with `main`.
- Report the full PR URL, the CI state, the Kory state, each open Warning with its
  `path:line`, and "ready for your review. I did not merge. `/ship-pr` merges it."

## When a finding does not go away

- It conflicts with the ticket or a decision: follow the owner's decisions, correct the
  code or the ticket text, record it and go on. A missing decision is no such conflict:
  record the assumption. Ask the user only as a last resort, when no correction resolves
  a real conflict. Name the decision, quote both sides and say which corrections you tried.
- Take a Blocker that comes back for a third round to the user too. A Warning that comes
  back after the PR's one cycle goes in the report.
- Go on with the other findings until the user answers.

## Do not

- Push before the author pass is recorded for that sha.
- Mark ready or finish before the Kory gate holds on this exact head and all findings
  that need a fix are resolved.
- Call a finding stale unless an earlier round read it.
- Finalize someone else's PR without being asked.
