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
hooks refuse to file a ticket or offer `Create EPIC` only while a check of that exact text has
a finding. A check that is missing, failed or not finished and has returned no finding lets the
action go on with a note. With the checks switched off it is optional: filing a ticket, offering
a plan and starting work never need it. `kind` accepts `ticket` and `plan` and defaults to
`plan`. The check selects relevant live decisions and recorded statements from the verified
session owner's readable corpus. It applies investigation word matching across the whole
corpus per sentence or list item. It uses word rarity and ruling length to order each
search, ignores generic check vocabulary, and combines ranks across the text. It fits
whole rulings into the prompt in this order: explicitly cited decisions, retained findings on this exact text,
ticket and ancestor decisions newest first, then search results in rank order. A
record that does not fit is skipped so a smaller one can still be selected. About
half the space beside the submitted text is reserved for ranked matches. Scope refers
to decisions by ID, using the same wording as the comparisons. An agent’s record is
never an owner decision.
A new session with no messages of its own gets the same selection.

With [`KORY_SOURCE_DECISION_CHECKS=off`](decision-checks-on.md) in the server at most the 24
first decisions of that order are compared. `left_out` counts the decisions that were not
compared, and `checks_on` says which of the two it was.

Each conflict is then [screened](registry-conflict-gate.md#which-conflicts-a-person-sees), with
steps that the same answer gives. One that is small, about something else or already answered is a
note. It is never a retained finding, so it stops no filing, now or later. A conflict with no valid
screening holds the text while the checks are on, and its answer is not kept, so the next check
judges it again.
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

- `check_text_decisions({text, session, ticket?, kind?})` returns a terminal verdict
  if the answers are already kept. Otherwise it returns the first part of one prompt
  in `pending_work`. The submitted text and the compared decisions occupy up to three
  replies of about 16 KB each. A ticket request too long to fit there adds as many parts
  as it needs, so the scope question always reads all of it. More parts are more parallel
  reads, never more answers.
- When `open_work` lists the other parts, read them in parallel. Send
  `complete_text_decision_check({job_id, answers: [{work_id}]})` once per listed ID.
  A very long list is cut: `open_work_after` then names its last ID, and
  `answers: [{"after": "<that id>"}]` lists the IDs that follow. Repeat while there is one.
  Join the prompt strings in ascending `prompt_part` order with no added characters.
- Answer once using `complete_text_decision_check({job_id, answers: [{work_id, text}]})`.
  Use `answer_work_id` as the answer's `work_id` when there are multiple parts.
  Put comparison verdicts under `comparisons` and provide the requested `scope`, `citations`
  and `settlements` sections in that same JSON answer. A settlement must cite a later
  same-ticket owner decision and an exact supporting quote. The reply reports valid
  settlements in `settled` and unresolved clashes in `contradictions`.
- Report a failure using `{work_id, error}` for `timeout`, `seat_exhausted`,
  `workstation_outage` or `model_mismatch`. An invalid or partial answer ends unchecked.
  Any valid findings still count.
- Only text that exceeds the combined prompt budget on its own returns `prompt_too_large`.
  If the text fits but no matching ruling fits beside it, the result is `no_decision_fits`.
  Report the limit and continue without splitting the check or opening an approval card.
  Other missing, failed and unfinished checks also let work continue. An omitted or
  otherwise unchecked ruling cannot clear a previously observed finding.
- A request record that reaches the prompt only in the added parts, under
  `request_history`, is read for the scope question and is not compared as a ruling. It
  still counts in `priority_omitted`.
- A clash cannot be settled with an incomplete set of same-ticket decisions.
- A job started before the upgrade can still continue under its previous protocol. Its work
  items are separate prompts, and each `work_id` gets its own answer. An item that is too
  large for one reply comes as `item_fragment`, with a piece of the item's JSON in `text`.
  Call the tool again with `fragment_offset` set to `next_offset` until that is null. Join
  the pieces in order, decode the JSON and answer the item's `work_id`.
- Call `read_text_filing_findings` immediately before you file or offer the text, also
  after a clean check. A finding stops the filing. If the read is unavailable, go on.

A conflict that is only a note needs no settlement. The owner's own newer decision on the
ticket also settles a clash with a rule on production data approval, access control or
secrets, with an explicit prohibition of the exact action, and one that was not screened. An
agent's record never does. This holds for the check of a plan or ticket only: the review of
the pull request still blocks code that breaks such a rule.

A completed job has an empty `pending_work` array and a `decision_check` of
`{status, reason, reasons, total, checked, complete, chain_trusted, contradictions, agent_requirements, settled, notes, scope, left_out, checks_on}`.
`reasons` lists everything that left the check incomplete, and `reason` is the first of them.
`total` and `selected` count the decisions selected for judgment. `corpus_total` counts
the readable live owner corpus. `priority_omitted` counts cited, previously found,
or ticket-lineage decisions that did not fit, counting each once. `request_omitted`
is zero, because the scope question reads every request decision. It is above zero only for
a job from an earlier release, whose scope then ends as `not_run` with `request_truncated`.
`citation_omitted` counts omitted sentences citing agent records. These counts also accompany the prompt. A complete verdict
covers the selected set. The separate `scope` field says whether the owner's ticket
request was available and judged. A ruling may be missed if it shares few or no
meaningful word stems, ranks below the cutoff, or is too large to fit. Use the
verdict to report findings and quote the selected count when reporting a clean check.
While work is pending, `decision_check` is null. Invalid session evidence on submission
returns the check object directly with `status: not_run` and
`chain_trusted: false`. Each result page includes the overall check status
and counts. It lists contradictions first, followed by agent requirements,
settled clashes and notes. `contradictions_remaining`, `agent_requirements_remaining`,
`settled_remaining` and `notes_remaining` count the rows left to read.
`stopping_contradictions_remaining` counts the contradictions among them that stop work. Pass `next_result_offset` as
`result_offset` to `complete_text_decision_check` until the offset is null.
The registry deletes the job's submitted text and answers when judging ends, retains a small terminal record for finding checks and for result paging. A legacy
job may close after its last result page.
The next valid submission prunes jobs left idle for two hours.

Each accepted answer is kept for 14 days, so that a check that starts again, such as after a
restart, does not repeat it. It counts only for the same verified person, credential, access, ticket, `kind` and
text part, and only while the decision's words and the judge's instructions are unchanged. A
check that another credential submits for the same person is judged on its own. A running check
keeps the instructions it started with.
Every check selects from the live decisions again. A new or changed decision is judged
if selected, and a changed ticket request repeats the scope comparison when it fits. A finding is kept like any
other answer, so a check that starts again reports it without asking. A check that is already
running reports only its own answers, and the newest answer for the same words is the one that is
kept. A failed answer, or a finding
with an invented quote, is not kept. The table `registry_text_check_verdicts` holds hashes,
verdicts, decision IDs and the positions of quotes, never words.

`basis` on a reply is `{owner, token, covers}`: a hash of the verified person, a hash of exactly
what this check compares, and the tokens of the earlier checks of this text that already held
everything not cleared here. They count for every credential of the same person. That is each decision with no "none" verdict, in its present
words, and the owner's request or the citations until they are judged clean. It is a comparison
of sets, not of times, so an old decision that becomes visible later is not covered. `covers`
is empty once anything was found, also when another credential's check of this text found it and
the point is not cleared here. The registry keeps the hashes that this needs for 28 days, because
an owner can pick days after the check. A finding is kept for 28 days from the last check that it
still stops, so it outlives every approval given after it. A check that clears it does not renew it. When a reply has no room for every token, `basis` has
`covers_cut: true`. Then `answers: [{"covered_by": ["<token>"]}]` returns in `covers` those of the
given tokens that count, whatever their age or number, or the first of them that fit. One is enough
to keep a pick. A check that ended unfinished stays for that question, and each reply looks again at
what was found since. A reply to a read, or
one with no room for it, has no `basis`. After any other reply without one, nothing is covered.
`revision` grows with each reply, so that a client can drop one that arrives late. A very small
reply can leave it out. For current hooks, a positive `basis.finding` reports a retained finding
without exposing the underlying answer. Unknown coverage by itself does not block filing.
See [the shared hook](shared-tooling.md#plan-and-ticket-check).

A result row that does not fit can still arrive as an `item_fragment`. Read its
remaining pieces with `fragment_offset`. Prompt parts use the work IDs above.

`checked` counts selected decisions with a valid verdict. A complete verdict covers the
selected decisions and any other judgment tasks issued with the prompt. The scope
field reports missing request evidence separately.
When the owner has no readable record, the reply can end immediately with `no_owner_decisions`.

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
contradiction without an exact quote of the text stays a finding with an empty `conflict_id`,
and its answer is not kept, so the next check judges it again. `supersede` replaces the author's own decision. Another author's stays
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
a pass of the scope. Read `scope.status` and the `status` of the whole check apart: when
decisions were selected and each was compared, the check is `ran` with an empty `reasons`, also when
`scope.status` is `not_run`. When the scope comparison cannot start, `scope.reason` is one of:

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
