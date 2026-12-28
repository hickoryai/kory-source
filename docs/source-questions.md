# Source questions: "Does PR #X override any prior decisions?" (HAI-12825)

Read-only, cited answers over the provenance in
[decision-provenance.md](decision-provenance.md). Only approved complete-corpus
readers get an answer; everyone else gets the same `404` / `not found` for every
PR, object and evidence id.

## Surfaces

| Surface | Call |
|---|---|
| Dashboard | Registry → **Ask the source**; object panels show **Evidence and attribution** and **Decision history**. |
| HTTP | `GET /api/registry/prs/{owner}/{repo}/{number}/decisions[?expected_head_sha=]` |
| HTTP | `POST /api/registry/questions` `{question, repo?, pr_number?, paths?, symbols?, as_of_commit?}` |
| HTTP | `GET /api/registry/objects/{id}/evidence`, `/objects/{id}/history`, `/evidence/{evidence_id}`, `/coverage` |
| MCP | `explain_pr_decisions(repo, pr_number, expected_head_sha?)`, `ask_source_question(question, repo?, pr_number?, paths?, symbols?, as_of_commit?, detail?, judge?, judgment_token?, judgments?)`: short by default, see [decision-search.md](decision-search.md) |

Dashboard calls derive access from the session's account id; MCP calls from the
verified JWT `sub`, re-checked against the current policy on every call. The
gateway's `kory.source` capability and the caller's `kind` and model are
necessary to reach the tool but never sufficient for corpus data.

## How a PR is judged

1. **Freeze.** The review API's GET-only `SnapshotReader` captures base, head,
   merge base, title, body and the changed files, with renames and deletions
   read from the frozen diff. If `expected_head_sha` differs from the frozen
   head, the answer says so and is `insufficient_evidence`.
2. **Candidates.** Decisions anchored on any old or new changed path (live
   anchors and historical anchor evidence); decisions stated in the PR's own
   imported description, comments and reviews; decisions recorded on tickets
   the PR names, labeled `linked ticket (unanchored)`.
3. **Graph.** `history_graph.walk` follows every `supersedes`, `corrects`,
   `conflicts_with`, `compatible_with`, `constrains`, `derived_from` and
   `relates` edge both ways, expands each node once, and reports depth/node
   limits and hidden links. It does not use `chain()`'s first edge.
4. **Per-decision verdicts.**

   | Verdict | Means |
   |---|---|
   | `confirmed_supersession` | An active `supersedes`/`corrects` edge from a PR decision that a person stands behind: either a person's recorded action or words (a lifecycle event with a human approver, cited by the edge's receipt), or a newer record that is a person's (tier `explicit_human`). A legacy `decided_by` alone is not proof (→ `insufficient_evidence`). |
   | `agent_supersession` | An active edge where an agent's newer record replaced an agent's record. No person stands behind it. Not an override of a person's decision. |
   | `conflict` | The PR's decision conflicts with it. Behavior may change contrary to it; that is not authorization. |
   | `compatible` | Recorded as compatible. |
   | `no_supported_override_found` | The PR touches its anchored code; nothing recorded overrides it. |
   | `insufficient_evidence` | Uncertain anchor, ticket-only link, or missing evidence. |

   Rejected, withdrawn, kept-existing and superseded-existing links are audit
   history: listed under `inactive_links`, never a current verdict.

   **Revision binding.** The PR's own decisions count only from a description
   revision imported at the frozen head (conversation comments have no head;
   reviews and inline comments must be on that head). A moved head
   (`expected_head_sha`), a stale import, or an unimported description makes
   the overall verdict `insufficient_evidence`, whatever the findings say.

5. **Overall verdict** is the strongest finding, except that a global
   `no_supported_override_found` is never returned while coverage is
   incomplete (GitHub import for the repo not `complete`, unavailable patches,
   truncated graph, hidden links, head race): that becomes
   `insufficient_evidence` with the limits listed.
6. **Citations** per decision: exact quotes with evidence ids and offsets,
   source revision (URL, type, commit/base/head, content hash, import run),
   every attribution role with original and normalized labels plus
   `unknown_fields` / `inferred_fields`, and a separate importer/extractor
   section. Legacy rows are marked legacy with unknown quote and approval.
7. **Receipts**: each judged edge is a `relationship` receipt (the stored edge
   plus every relationship-evidence record); a confirmed supersession adds an
   `approval` receipt (the lifecycle event and its human approver attribution)
   or a `person_record` receipt (the newer record, its author and tier).
8. **Narrative**: deterministic sentences over the findings, each listing the
   quotes (both endpoints) and receipts it rests on. `validate_citations`
   refuses an id not in the answer, a relationship verdict without a
   relationship receipt, and a confirmed supersession without an `approval`
   or `person_record` receipt. No model writes the answer.

## Other questions

- Repo plus paths or symbols: decision history for that code, oldest first by
  ancestry, with citations. `as_of_commit` is not supported yet: the answer is
  `insufficient_evidence` with a limit saying these are current records, never
  presented as what held at that commit.
- Anything else, or a PR number without a repository: `needs_context`, naming
  what is missing. The service never guesses a repository and never runs an
  open-ended agent task. Over MCP the reply also has the best decision matches,
  and the caller can judge them.

## Judge the matches of a question

A decision that no code anchor points at is found by its words, not by its
paths. Over MCP the calling agent can judge those matches on its own seat. The
service runs no model for it.

**First call.** Pass `judge: true` and a `repo`.

- Without paths or symbols the answer is `needs_context` with up to 8 `matches`
  and a `judge_task`.
- With paths or symbols the search runs beside the file history. The history's
  answer is unchanged, and the hits are in `unjudged_matches`.
- `matches_left_out` is `{count, at_least}`: the readable matches among the ranked
  ones that were not offered. The count stops at 200 matches, offered ones
  included, and `at_least` says that it did.
- With `as_of_commit`, `judge_task.limits` and the cited answer say that the
  matches are current records, not what held at that commit.
- Without `judge`, a question with paths or symbols does no search. Without a
  repository there are matches but no task.

`repo` is not a filter. Matches come from every repository the caller may read,
and each shows its own. The asked repository's and organization-wide records are
listed first. When a person's ruling would be left out, it takes the place of
the weakest agent record that matches the words less well.

**Second call.** Answer `judge_task` and call again with the same `question`,
its `judgment_token`, and `judgments`: a list of `{decision_id, relation,
question_clause, decision_clause}`. `relation` is `reverses`, `narrows`,
`widens`, `compatible` or `unrelated`. The clauses are exact quotes. The token is
signed for that caller, question and set of decisions, and lasts two hours.

The service reads each decision again as the caller may read it now, checks the
quotes, and returns a `decision_judgment` with `judged_by: "caller"`. It checked
the quotes, not the reasoning.

| `decisions[].judgment` | Means |
|---|---|
| `conflict` | A person's record that the question goes against. Only this makes the verdict `conflict`. |
| `differs_from_agent_record` | The question goes against an agent's record. It settles nothing. |
| `compatible` | The record applies and agrees. |

`unrelated_matches` and `unjudged_matches` are never citations. A false quote,
or a decision whose words, author or scope changed since the offer, leaves that
decision unjudged with a `fault`. An offered decision that the caller can no
longer read keeps the answer partial and is not named. The verdict is `compatible` only when a person's record agrees, no
judged record differs, and nothing is left unjudged.

| `judgment_status` | Means |
|---|---|
| `unjudged` | There are matches, and nobody judged them. |
| `partly_judged`, `judged` | Some or all of the offered matches were judged. |
| `no_match` | The search found nothing. |
| `search_failed` | The search did not finish. It is not evidence that nothing exists. |
| `judgment_expired` | The token is too old. Ask the question again. |

No question, task or judgment is stored. The signing key is one random value in
the dashboard's `settings` table, made on first use, so every replica accepts
the same tokens. If it cannot be read, or `repo` is too long for
a token, the reply has the matches and no task.

## Check a ticket or plan

The MCP tool `check_text_decisions(text, session, ticket?, kind?)` reports what a ticket
or plan has to do with recorded decisions. With the
[decision checks on](decision-checks-on.md), the default, agents check each text first. The
hooks refuse to file a ticket or offer `Create EPIC` only while the check of that exact text has
a finding, also one that an unfinished check already returned. A check that is missing, failed
or not finished and has returned no finding lets the action go on with a note.
Nothing waits for an outage. With the checks switched off it is optional: filing a ticket, offering a plan and
starting work never need it, and nothing waits for it. `kind` accepts `ticket` and `plan` and defaults to
`plan`. The check compares the text with the live decisions closest to it that the verified
session's owner made or said, from any session, that the caller may read. That
includes statements imported from session transcripts. An agent's record never
counts. A new session with no messages of its own gets the same check. By default every such
decision is compared. With
[`KORY_SOURCE_DECISION_CHECKS=off`](decision-checks-on.md) in the server the 24 closest are
compared: those that share the most words with the text, then the newest. `left_out` counts the
others, and `checks_on` says which of the two it was.
The scope and the cited agent records take prompts of their own.
The gateway must bind the session chain and owner to the call with verified
`decisionEvidence`. Missing, invalid, or mismatched evidence returns `not_run`
with reason `unverified_session` and `chain_trusted: false`.

The submitting agent judges the comparisons itself, in its own session. It needs no separate
judge, helper or delegate. Both submission
and completion use the existing registry `POST /mcp` connection and its
evidence-bound registry credential. Use the current signed
`decisionEvidence` on each call. A refreshed credential may contain more
session events. It can still access the job when the registry caller,
verified person and session, and registry access scope match.

- `check_text_decisions({text, session, ticket?, kind?})` creates a job and returns its
  pending judge work in `structuredContent`.
- `complete_text_decision_check({job_id, answers?})` gets the current job
  without submitting answers when `answers` is omitted. Otherwise pass an
  array of `{work_id, text}` completions or
  `{work_id, error}` failures. The accepted failure values are
  `timeout`, `seat_exhausted`, `workstation_outage`, and `model_mismatch`.
  Nothing replaces an accepted answer. An accepted answer replaces a
  failure only while `state` is `running`. A failure on the last open task ends
  the check in that call.

Both tools return `{id, state, pending_work, pending_work_remaining, decision_check}` for a job.
`state` is `running` or `succeeded`. Every work item is
`{work_id, prompt, model, fault?}`. Run the prompt as provided and
send its JSON output as the answer's `text`. The prompt specifies the answer, such
as a verdict for each decision ID, including compatible decisions. A reply holds one
work item, and `pending_work_remaining` counts the others. Submit its answer to
receive the next one, until `state` is `succeeded`. A poll without answers
returns the current item again. An unknown or unauthorized job produces an MCP
tool error.

The judge can always rule:

- No clock runs while it works. Every call keeps the job, and a job is deleted
  two hours after its last call.
- An answer that does not rule on its whole task comes back with `fault`, which
  says exactly what was wrong. Its valid verdicts, additions and citations are
  kept, so a correction may hold only the rest. After three returns the task counts as failed.
- The check ends when every task has an answer or a failure. A reported failure
  is an outage: the check ends `not_run`. The agent goes on and says that the text was
  not checked.
- No request or text is too large. One reply is at most 16,000 bytes, so that
  every coding tool shows it whole, and a larger item arrives in fragments.
- Decisions with identical wording are sent once, and the verdict counts for
  each of them.

After the comparisons, a follow-up prompt can determine whether a strictly newer
decision by the owner on the same ticket settles a specific clash. The
`settled` list, when present, holds these clashes with their supporting decision
IDs in `settled_by`. They hold nothing. The other clashes stay in `contradictions` and, with the
decision checks on, still block filing. This judge is not asked about a clash that is
only a note, or that the person already accepted. The owner's own newer decision on the
ticket also settles a clash with a rule on production data approval, access control or
secrets, with an explicit prohibition of the exact action, and one that was not screened. An
agent's record never does. This holds for the check of a plan or ticket only: the review of
the pull request still blocks code that breaks such a rule.

A completed job has an empty `pending_work` array and a `decision_check` of
`{status, reason, reasons, total, checked, complete, chain_trusted, contradictions, agent_requirements, settled, notes, scope, left_out, checks_on}`.
`reasons` lists everything that left the check incomplete, and `reason` is the first of them.
`total` counts the selected decisions. While work is
pending, `decision_check` is null. Invalid session evidence on submission
returns the check object directly with `status: not_run` and
`chain_trusted: false`. Each result page includes the overall check status
and counts. It lists contradictions first, followed by agent requirements,
settled clashes and notes. `contradictions_remaining`, `agent_requirements_remaining`,
`settled_remaining` and `notes_remaining` count the rows left to read. Pass `next_result_offset` as
`result_offset` to `complete_text_decision_check` until the offset is null.
The registry deletes submitted text and answers when judging ends, keeps
the result while it is being read, and closes the job after the final page.
The next valid submission prunes jobs left idle for two hours.

If a single work item or result row cannot fit, the page includes
`item_fragment` with a piece of the item's JSON in `text`. Call the completion
tool with `fragment_offset` set to the fragment's `next_offset` and keep
the same `result_offset` for fragments of a result row. When
`next_offset` is null, concatenate the pieces and decode the item. Answer the
decoded work item or follow the final fragment page's `next_result_offset`
for more result rows.

Decisions are grouped into prompts by size. Long text is split into
overlapping parts, and each part is compared with every decision batch.
No portion of the text is discarded. `checked` counts decisions
with a valid verdict for every required comparison. `status` is `ran`, and
`complete` true, only when `checked` equals a `total` above zero and every
[agent record](#agent-records-cited-as-requirements) was judged. The
[scope comparison](#work-the-owner-did-not-ask-for) has its own status, which counts too. When the owner has no
record the caller may read, the check ends as `not_run` with reason
`no_owner_decisions`, at once unless the text names an agent's record to judge.
Failed comparisons yield `not_run` and keep any contradictions already found. The
reason is `judge_timeout` for a reported timeout and `judge_error` for any other failure.

The prompts carry each decision's exact stored words, whoever typed them and
whether or not that is known. Only the verified caller, person and session that
started the job can read them. The result quotes a decision's exact words in
`decision_clause` only to the person who typed it, as the registry token names
them. Anyone else gets a hidden mark with the decision's ID and plain title. The
judge is the caller's own agent, so the prompts tell it to quote the words only
in its answers. The server cannot enforce that.

Each contradiction contains `decision_id`, `relation` (`narrows`, `widens` or
`reverses`), `confidence`, `text_clause`, `decision_clause`, `decision_title`, `author`,
`source_url`, `action`, `step`, `conflict_id` and `answer`. Quotes must appear in the corresponding
prompt statement and follow the registry's wording privacy rules.

By default every real, large conflict that nobody settled is in `contradictions` with `action`
`stop`, and so is work nobody asked for, with relation `unrequested`. A conflict that is small or
about something else is in `notes`. With the checks off, `contradictions`
holds only what is worth a person's time: `action` is `ask` for a large conflict, or `stop` for
a protected rule or an explicit prohibition. Everything else is in `notes`. A note has
`decision_id`, `relation`, `text_clause` and the `step` that settled it, and quotes no decision. See
[registry-conflict-gate.md](registry-conflict-gate.md#which-conflicts-a-person-sees).
The person whose text it is, or the decision's author, answers one with `resolve_conflict`
and its `conflict_id`. `answer` is what that person said to the same words before, or empty.
When it is set the conflict still holds the work: change the text, and do not ask again. A
contradiction without an exact quote of the text goes back to the judge. If it is never
corrected, the finding stays with an empty `conflict_id`. `supersede` replaces the author's own decision. Another author's stays
in force, and only this conflict is settled.

### Agent records cited as requirements

`agent_requirements` lists each agent-authored record that the text cites as a
requirement, such as "the owner requires weekly snapshots (dec_...)", with
`decision_id`, `decision_title` and the `text_clause` that cites it. An agent's
record is not the owner's word, so the text needs an owner decision or must
drop the claim. A plain reference such as "see dec_..." is not a citation.

The submitting agent judges this too. Every sentence that names an agent's record
the caller may read becomes part of one more kind of work item, with its heading
and the line that introduces its list. Other sentences are not sent. Code blocks,
block quotes and HTML comments are not read. The answer is
`{sentence_id: {record_id: {requirement, clause}}}`. It must cover exactly the
records each sentence names, and `clause` must be an exact quote from that
sentence. An invalid answer is sent back to the judge. If it is never corrected, the
check ends as `not_run` with `complete` false, and keeps the valid citations. The rows themselves do not change `status`.
A wrong judgment can list a plain reference or miss a citation.

### Work the owner did not ask for

An addition can contradict no decision and still go beyond the request. Pass
`ticket`, a key such as `ENG-123`, to check for that. For a plan or ticket that is
not filed yet, pass the ticket it would belong to.

The request is every live owner record the caller may read that belongs to that
ticket or to any ticket above it. A record belongs to a ticket when it names the
ticket, or the ticket's work item records it. Records on other tickets, records
tied to no ticket, agent records and conversation messages are not part of it.

For each part of the text, one more work item compares it with the whole request
and answers `{"additions": [{text_clause, request_id, request_clause, confidence}]}`.
Each record carries its date, so work the owner has since cancelled counts as
unrequested. By default each addition is returned in `contradictions` with relation
`unrequested` and step `not_requested`: `text_clause` quotes the added work and
`decision_clause` quotes the closest owner record, or the cancellation. With the checks off, or
once the person accepted it, it is in `notes`, which has no `decision_clause`. An addition
without exact quotes is sent back to the judge. If it is never corrected, it is
dropped and `scope.status` is `not_run`.

`scope` is `{status, reason, tickets}`. `tickets` lists the ticket and those above
it that were read. When `scope.status` is `not_run`, this comparison did not run. That is not
a pass of the scope. The check is then `not_run` too, with the same reason. When it cannot start, `scope.reason` is
one of:

- `no_ticket`: the call named no ticket.
- `ticket_unresolved`: the caller can read no imported ticket with that key. A
  ticket filed a moment ago may not be imported yet.
- `parent_unresolved`: the last ticket in `tickets` may have a parent that is not
  known here. The import stores a parent only once both tickets are imported, and
  marks the child as waiting until then. The mark does not say which link is
  missing, so a missing blocker or related ticket gives this reason too. So do a
  refused link and a parent the caller cannot read.
- `no_owner_request`: the owner has no record on those tickets.

The comparison with recorded decisions still runs in each case.

Limits: a request that nobody recorded on these tickets looks unrequested, and a
broad statement on an epic can excuse an addition to one of its children.

## Never

Questions and text checks never import, approve, supersede, re-anchor, post
to GitHub, or write to Linear. Tests assert every provenance table's row count
is unchanged after a question.

## The timeout log line

A question that passes its budget logs one line. It gives the time of every
stage, marks the one that did not finish, and gives the size in bytes of the
whole answer before it was cut or presented. The size is `unknown` when the
question stopped before its answer was built:

```text
Source question timed out: 25.01s (worker admission 0.00s, database connection 0.01s, anchored 0.31s, graph 0.12s, citations 9.80s, presentation 14.77s unfinished; answer 108455799 bytes) at presentation
```
