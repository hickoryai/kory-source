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
| MCP | `explain_pr_decisions(repo, pr_number, expected_head_sha?)`, `ask_source_question(question, repo?, pr_number?, paths?, symbols?, as_of_commit?)` |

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
  open-ended agent task.

## Check a ticket or plan

Call the MCP tool `check_text_decisions(text, session, kind?)` before filing a
ticket or approving a plan. `kind` accepts `ticket` and `plan` and defaults to
`plan`. The check compares the text with live owner decisions recorded in the
current session or its verified parent sessions and readable by the caller.
The gateway must bind the session chain and owner to the call with verified
`decisionEvidence`. Missing, invalid, or mismatched evidence returns `not_run`
with reason `unverified_session` and `chain_trusted: false`.

A successful submission returns the requester review job's `id`, `state`,
`execution_mode`, and `status_url`. Resolve a relative `status_url` against the
MCP server's origin. The submitting client polls that URL with its
evidence-bound registry bearer token, runs each `pending_work` prompt on its
own requester seats, and posts each answer to
`/api/reviews/{id}/work/{work_id}` using the
[review work protocol](review-api.md#requester-work). Send the prompt as
provided. This check uses `auto` with a 60-second deadline per work item.
Only the submitting registry identity with the same session evidence and
registry access scope can poll or answer. The completed check is available
in `decision_check` on the job.

Each contradiction reports the `dec_` ID, relation (`narrows`, `widens`, or
`reverses`), confidence, and excerpts subject to the usual wording privacy
rules. The check reads the first 20,000 characters (`truncated` signals a cut),
compares at most the eight newest candidates, and returns excerpts of up to 300
characters. `checked` counts completed comparisons. `omitted` is 1 when at
least one additional candidate exists and 0 otherwise. An empty candidate set
returns `ran` with `reason: no_owner_decisions`.

When a candidate is omitted or a comparison fails, the check returns `not_run`
and includes any contradictions it found. Up to two comparisons can wait for
answers at once. If every work item expires without a client answer, the
check reports `no_judge`. A client-reported timeout or a timeout after a
partial answer reports `judge_timeout`. The job itself retains the review
API's deadline and interruption states. The tool reports
`review_execution_unavailable` or `review_queue_full` if submission fails.

## Never

Questions and text checks never import, approve, supersede, re-anchor, post
to GitHub, or write to Linear. Tests assert every provenance table's row count
is unchanged after a question.
