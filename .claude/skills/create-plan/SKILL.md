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

## Check the plan before the offer

A shared hook refuses a `Create EPIC` offer while the Kory Source check of the exact
plan text has a finding. Nothing else about the check holds the offer. Check each
ticket text the same way.

1. Write the plan to a Markdown file. Name its full path in the handoff question,
   so the hook reads the same text the check read.
2. Call `check_text_decisions` with that text, `kind: "plan"` and `ticket` set to
   the plan's ticket. Without `ticket` the check cannot finish. Answer its work
   prompt yourself, as steps 2 to 4 of the next section say. The check needs no
   separate judge, helper or delegate.
3. The check is clean only with `status=ran`, `complete=true`, every selected
   decision compared (`checked` equals a `total` above zero), `chain_trusted=true`, a
   `scope` that ran, no finding and no further page. `not_run` is unchecked,
   never a pass.
4. On a finding, correct the text and check it again, also when it has `other_author`
   set. Ask only for the last resort above. That question does not offer
   `Create EPIC`. If `area.status` in the result is `not_run`, other authors'
   decisions were not all compared. Say so in one line and go on.
5. If the check is missing, cannot run or is not finished, go on. Do not wait and
   do not ask. Say in one line what was not checked, finish the check when it can
   run, and correct the plan or ticket if it finds something.
6. Immediately before the offer, also after a clean check, call
   `read_text_filing_findings` with
   `{"texts": [{"text_hash": "<sha256>", "kind": "plan", "ticket": "<ticket>"}]}`.
   The hash is of the exact text, trimmed and with LF line endings. `ticket` is an
   empty string when there is none. Add `job_id` only when a check of the text gave
   one. Make this call also when there was no check. Do the same, with `kind`
   `ticket`, before each ticket is filed. A finding means step 4. If the read is unavailable, go on.

## Check your own plan

Do this when you report a plan to a coordinator or an owner instead of asking the
handoff question, such as at a plan checkpoint.

1. Write the exact plan to a Markdown file. Call `check_text_decisions` with that
   text, `kind: "plan"` and `ticket` set to its ticket.
2. Read the prompt in `pending_work`, or the private file named by the shared hook.
   If `open_work` lists more parts, read them in parallel. Make one
   `complete_text_decision_check` call per ID with `answers: [{"work_id": "<id>"}]`.
   Join the prompt strings in `prompt_part` order without adding characters.
   A check that reuses all its answers may return its result immediately.
3. Answer the entire prompt yourself in this session. Compare the text as written,
   and report any clash. The same answer covers scope, citations and settlements.
4. Send the JSON in one `complete_text_decision_check` call, using `answer_work_id`
   or the first `work_id` when there is one part. If the check ends with
   `prompt_too_large`, report the size limit without an approval card. Read any
   further result pages before reporting clean.
5. Start the report with one of these lines. Give the counts the check returned.
   - `Plan check: clean, 12 of 12 decisions compared`, only for a check that is
     clean as step 3 of the section above says.
   - `Plan check: findings, 12 of 12 decisions compared`
   - `Plan check: not checked, none compared: <reason>`. Use it when the
     check cannot run or finish. Having no separate judge is never a reason. Name
     the real reason. Give the counts instead of `none compared` when some were compared.
6. Fix a finding and check the new text. List each one that is left: the plan's
   own clause, then the decision as `[<plain_title>](<url>)` with its
   `plain_summary`, from `get_live_decisions` with its `ids`. Without a `url`, give
   the title alone. Never quote `decision_clause` or any other stored wording.
7. Put the plan last, under the heading `## Plan to approve`, exactly as checked.
   If the report is too long, shorten the plan and check it again. Do not drop a
   finding.
8. Write the request to a file and send it with `curl -d @<file>`, so that the
   hook can read it.

The hook refuses the report when the line is missing, gives no reason for
`not checked`, or is not what the check said, and when it cannot read a plan
report. Correct the report and send it again. It sends a true `findings` or
`not checked` line, so do not hold a report or the work for an unfinished check.
Correct the plan if the check finds something later.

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

Before any question to the human, human-gated item or answer to a child, run
the [investigate skill](../investigate/SKILL.md) on it in the same turn and add
its `Investigated:` line. A host can block the action without that line.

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
