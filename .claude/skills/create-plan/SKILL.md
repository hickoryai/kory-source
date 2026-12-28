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

Recording is best effort. On a failed write, say so in one line, keep the
decision text in the chat reply, never in a PR body, and go on without retry
loops or an approval question. A failed lookup also never blocks planning or
edits. A real conflict with a recorded human decision is not such a failure:
stop, quote both texts, and ask the person. A detail that no decision covers is
no conflict either: take the safest reading and list it in the plan as an
assumption.

## Bind the ticket

Bind an existing ticket only when the human asked to work on it. A ticket the
human cites as background, asks you to read, or asks you to replace is not the
plan's ticket. Create a ticket only when none captures the plan. Follow the
repository's tracker rules. For Linear, use the [Linear skill](../linear/SKILL.md).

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
you file it. File what the person picked at once, exactly as they picked it. Never add
a question because a check was not run or did not finish.

Read the recorded decisions while you plan, as the steps above say. Screen a conflict
before you mention it. Drop it when the two are about different things, the earlier one
was a one-time pick, both can hold, the same person has a newer decision, or a person
already answered it. If it is still there and could cost money, access, safety or data,
or is hard to undo, name both sides in one short line of the plan. The handoff goes on:
the person rules on it there. Leave out a smaller one.

Call `check_text_decisions` only when a person asks for that check. Answer each
`pending_work` prompt yourself, in this session: it needs no separate judge, helper or
delegate. Report what it returns as notes, and say how many decisions were compared.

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
of the text. Offer it once, and not again after it is accepted. Ask when product
behavior is unresolved, the scope is broader than one PR, or a protected
architecture choice is open. Do not write application files during planning to
avoid the handoff, and do not change router authorization state.

## Authority

Before any question to the human, human-gated item or answer to a child, run
the [investigate skill](../investigate/SKILL.md) on it in the same turn and add
its `Investigated:` line. A host can block the action without that line.

After an EPIC handoff, the plan the human accepted is the only authority. Kory
Code posts it verbatim on the epic as `Human-approved plan (verbatim)`. Do not
rewrite the epic description afterward. Child tickets the parent files are
agent-written working notes, never approval. A child ticket can contradict the
plan or add a decision nobody made. A product decision the plan does not settle
goes back to the human.

Built infrastructure stays on. The absence of a written rule about a feature is
never a reason to turn it off. A plan that turns off, removes, bypasses or
routes around a built system cites the live owner-authored decision that allows
it by its `dec_` id. Without one, the step goes to the owner. Agent records and
coordinator answers never count.

The parent coordinates and reviews bounded child evidence after an EPIC handoff.
It does not take an implementation assignment or own an implementation PR.
Record the plan through the router's workflow state when the host has one. A
planning command can resume after implementation starts and does not cancel
assigned children.
