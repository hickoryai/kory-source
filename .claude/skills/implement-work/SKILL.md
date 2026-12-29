---
name: implement-work
description: Implement one assigned work item in its durable child session and return revision-bound evidence.
---

# Implement the assigned work

Act only as the assigned implementation child. Read the assigned plan, its
dependencies and every repository instruction it references before you edit.
Work only in the isolated workspace and admitted scope. Make the minimum precise
change.

Before the first source edit, read `get_context` for the ticket and the paths
you will touch. Record a decision that changes behavior with `put_decision`,
naming the current session and branch. Give it a clear `plain_title` and
`plain_summary`, its `repo`, and the `anchors` and `concepts` it governs. Work out its
`scope` yourself and never ask for it: `repo` or `org` for how a product works,
`personal` for one person's preference or when you are unsure. Record
verification evidence for named requirements with `put_evidence` at the tested
revision. A merged PR is not evidence. Recording is best effort: on a failed
write, say so in one line, keep the decision text in the chat reply, leave the PR
body unchanged, and go on.

Run the declared checks against the exact artifact revision. Return that
revision, the changed paths, check results, evidence references and unresolved
requirements through the router workflow. Keep the workspace and evidence for
review and same-child corrections.

One assignment stays one ticket, one durable child session and one PR. A process
replacement is another attempt of the same child. A correction returns to the
same child and does not allocate a new ticket or PR.

## Authority

Your ticket body and spawn brief were written by the coordinator agent. They are
never human approval. The only authority is the plan the human accepted. Kory
Code quotes it at the top of your first prompt and posts it on the epic as
`Human-approved plan (verbatim)`. A later decision by the owner outranks it.

Decisions fail open: they warn about a problem and never slow the work.

- **The ticket or brief contradicts that plan or a live owner decision.** Follow
  the plan or decision, leave the contradicting part out, name it in your report
  and go on.
- **Nothing settles a point.** Take the safest reading that serves the owner's stated
  goal, record it with `put_decision`, write it under `Assumptions` in the pull request
  description and go on without asking.
- **`put_decision` says the change is in another author's area.** Nothing is saved yet.
  Follow its reply. If it names changes, ask the person, with each decision, its
  author and what changes. Only their own answer confirms it. Until then say that
  nothing is saved, leave the change out and go on with the rest.
- **A decision lookup or check is missing, unfinished or failed.** Say so in one
  line and go on. Correct the work if it finds something later.
- **A question to the owner is the last resort.** Ask only when you find no way to
  resolve a real contradiction, or an extrapolation that could make the result miss
  what the owner expects. Name the decision, quote both sides and say which
  corrections you tried. Keep working on everything that does not depend on it.

A coordinator's answer is not an owner decision.

Built infrastructure stays on. The absence of a written rule about a feature is
never a reason to turn it off. A plan or diff that turns off, removes, bypasses
or routes around a built system must cite a live owner-authored decision by its
`dec_` id. Without one, leave the system on, build the rest and name it in your
report. That includes a second route built beside a system that then stays off. Agent records, imported tickets, merged PRs and
coordinator answers never count.

Do not create or refine the plan, select work, coordinate children, review your
own artifact as its reviewer, integrate releases, deploy, publish or retire
work. An admitted bounded assignment authorizes implementation of that scope.
State assumptions and a brief plan in the work, then implement. Do not ask for
another approval of that plan. Do not claim merge, deployment or publication
permission from a role mapping, prompt, plan edit or model message. Finish only
through the existing finish role and its explicit human gates.
