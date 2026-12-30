---
name: create-plan
description: Create or refine an implementation plan while preserving ticket binding, recorded decisions and the handoff contract.
---

# Create or refine the whole plan

Act as the parent planner. Read the request, the repository's own instructions
and the existing ticket before you write or revise the plan. Preserve the
original requirements, decisions, dependencies, scope and required checks.

## Read and record decisions

Read registry context with `get_context` for the ticket and affected paths. Use
approved decisions as references and keep their registry ids. Record a new
decision that changes behavior with `put_decision`, naming the current session
and branch. Give it a clear `plain_title` and `plain_summary`, its `repo`, and
the `anchors` and `concepts` it governs.

Pass its `scope` too. Work it out yourself and never ask for it. How a product
works is `repo` or `org`, never `personal`. A person's own preference is
`personal`. When you are unsure, use `personal`.

Recording is best effort. On a failed write, say so in one line, keep the
decision text in the chat reply, never in a PR body, and go on without retry
loops or an approval question. A failed lookup also never blocks planning or
edits.

Decisions fail open. They warn about a problem and never slow the work:

- A live owner decision that settles a point stands. On a conflict, correct your
  own ticket, plan or code, record the change and go on.
- When no decision covers a point, choose, record the choice with `put_decision`,
  name it in the plan and go on.
- A shared decision by another author, in an area this person did not build, holds
  for this person too. Change your text first. Only when no correction keeps what the
  person asked for, ask them: name the decision, its author and what changes. Only the person's own answer confirms it.
  Then record the change with `put_decision`, follow its reply and check the text
  again. With no answer, leave the change out and say that nothing was saved. This
  never holds a push or a pull request.
- Ask the owner only as a last resort: you find no way to resolve a real conflict,
  or an addition that could make the result miss what the owner wants. Quote both
  sides, say which corrections you tried, and keep working on everything else.

## Bind the ticket

Bind an existing ticket only when the human asked to work on it. A ticket the
human cites as background, asks you to read, or asks you to replace is not the
plan's ticket. Create a ticket only when none captures the plan. Follow the
repository's tracker rules. For Linear, use the [work-ticket skill](../work-ticket/SKILL.md).

## Settle the UX first

When the plan adds or changes a screen or flow that users see, settle the UX
before you offer the handoff. When unsure, treat the plan as user-facing. Ask
the human two to four pointed UX questions, each with your recommended pick.
Then ask one more question with the options `Mock it first` and
`Plan as written`. Recommend `Mock it first` when the plan adds a new screen or
flow, including a new flow on an existing screen. Recommend `Plan as written`
only when it changes what already exists. On `Mock it first`, show a
self-contained mock, iterate on it with the human, and fold the answers into the
plan. The mock is the human's choice, never a gate. These questions are not the
handoff and never use its labels.

## No check before the offer

A plan needs no decision check before `Create EPIC`, and a ticket needs none before
you file it, unless the start of the session says that the decision checks are switched
on. That is the default. Then follow [references/plan-check.md](references/plan-check.md)
first. Either way, a check that is missing, failed or not finished never holds the
handoff: file what the person picked at once, exactly as they picked it.

Read the recorded decisions while you plan, as the steps above say. Screen a conflict
before you mention it. Drop it when the two are about different things, the earlier one
was a one-time pick, both can hold, the same person has a newer decision, or a person
already answered it. Correct the plan for one that is left. If no correction resolves it
and it could cost money, access, safety or data, or is hard to undo, name both sides in
one short line of the plan. The handoff goes on. Leave out a smaller one.

With the decision checks switched off, call `check_text_decisions`
only when a person asks for that check. In both cases answer its prompt
yourself, in this session: it needs no separate judge, helper or delegate. With the
checks off, report what it returns as notes, and say how many decisions were compared.

## Report a plan

When you report a plan to a coordinator or an owner instead of asking the handoff
question, put it last, under the heading `## Plan to approve`. Write the request to a
file and send it with `curl -d @<file>`.

## Hand off

Put a new inline plan or addition under the Markdown heading `Plan to approve`.
Use that heading only for the plan itself. For a plan in a file, link the file
on the handoff question.

Use these labels exactly. Kory Code reads them:

- `Create EPIC`
- `File EPIC tickets only`
- `Proceed with implementation`
- `Refine the plan`

Offer `Create EPIC`, `File EPIC tickets only` and `Refine the plan` when the
plan needs two or more PRs across any repositories. Each child owns one PR. Link
dependencies in merge order with the tracker's blocking relation. List the
children in the `Create EPIC` preview as numbered lines that end in
`— 1 <repo> PR`.

Offer `Proceed with implementation` and `Refine the plan` for one PR. When that
PR belongs to another repository, move there before the first edit. In Kory Code
that is `POST /api/agent/repository {"repo": "<name>"}`, which the relay refuses
once implementation has started. A session works in one repository at a time.

Never offer both implementation choices together. The accepted choice does not
grant merge, deployment or publication authority.

An explicit bounded request already decides the scope of one ticket and one PR
in this repository. State assumptions and a brief plan. Do not ask the human to
approve that same plan. The handoff is a structured choice, not a second review
of the text. Offer it once, and not again after it is accepted. Offer it when the
scope is broader than one PR. Choose an open product detail yourself, record it and
name it. A protected architecture choice, such as a redesign of a core system, needs
the owner's approval: ask for it and plan the rest meanwhile. Do not write application
files during planning to
avoid the handoff, and do not change router authorization state.

## Authority

Before a question to the human, a human-gated item or an answer to a child,
include the `Investigated:` line from the
[investigate skill](../investigate/SKILL.md). Reuse a completed investigation
from an earlier turn on the same work. Run a fresh investigation for a new
ticket or plan approval. A host can block the action without the line.

After an EPIC handoff, the plan the human accepted is the only authority. Kory
Code posts it verbatim on the epic as `Human-approved plan (verbatim)`. Do not
rewrite the epic description afterward. Child tickets the parent files are
agent-written working notes, never approval. A child ticket can contradict the
plan or add a decision nobody made: follow the plan and correct the ticket. A
product point the plan does not settle holds nothing: choose, record it with
`put_decision` and name it.

Built infrastructure stays on. The absence of a written rule about a feature is
never a reason to turn it off. A plan that turns off, removes, bypasses or
routes around a built system cites the live owner-authored decision that allows
it by its `dec_` id. Without one, leave the system on, plan the rest and name the
step you left out. Agent records and
coordinator answers never count.

The parent coordinates and reviews bounded child evidence after an EPIC handoff.
It does not take an implementation assignment or own an implementation PR.
Record the plan through the router's workflow state when the host has one. A
planning command can resume after implementation starts and does not cancel
assigned children.
