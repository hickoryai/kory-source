# Review verdicts

## Confirmation evidence

First read what people already said yes to. One yes settles a major change:

- **This session's chat and card picks**, when this session wrote the change or spawned the one that did. Read the person's own messages and answers, not an agent's summary of them.
- **Recorded decisions** for this pull request, its branch, its ticket and its session: `search_decisions` with `tickets`, and with `session`.

A yes counts when it asks for or accepts this change. It does not have to name every detail. A yes to something else settles nothing. A yes never lifts a lasting rule on production data approval, access control or secrets, or an explicit prohibition of that exact action, unless the person ruled on that rule.

## Assigning verdicts

- `changed-with-approval`: this diff contains the later human decision, and that decision resolves an earlier human decision. Do not use this verdict on the earlier record. An extrapolation that a later human decision approved is also this verdict, even when `explain_pr_decisions` says `compatible`. Do not also emit `compatible`. `relation` is `extrapolates`. `decision_id` is that approving registry id only. `approval` is `human`. `approver` is `decided_by` when that value is a name or email. Otherwise `approver` is empty. `pr_clause` is the new text verbatim. Set `author_kind` from the logical-analysis test on the extrapolating record. That record is `agent`, including a linear-import record whose text says `Kory Code provenance: agent-authored`. When only the frozen diff introduces the behavior, `author_kind` is `unknown`. Still run that test on the approving human decision. Do not copy that classification onto the extrapolation row. `authority_tier` is empty. Do not copy `author_kind` or `authority_tier` from the approving human decision. `human_clause` is that decision's verbatim text and does not make the row a human decision.
- `implicitly-superseded`: this diff is the authorized override, and this row is the earlier record it resolved. Do not use this verdict on the later record.
- `contradicted-without-approval`: when an agent record, a record by an unknown author, or the frozen diff narrows, widens, or reverses a human decision, and no human decision resolves it. The diff clause is `pr_clause`. An agent record is not required. Otherwise this verdict does not apply. When a ticket, a session, a pull request, or a question pick shows that a person asked for the later behavior, record that person as the maker. The agent that wrote the ask down is the recorder. The agent record stays an agent decision. The ask resolves an earlier human decision as any later human decision does, and then do not emit this verdict. That holds only when the evidence shows that the ask came after the decision. An ask with no date, or whose order cannot be shown, resolves nothing. An ask alone also never resolves a lasting rule on production data approval, access control or secrets, or a decision that explicitly prohibits that exact action. In each of these cases still emit this verdict, unless a person's recorded decision resolves the clash. A recorded decision resolves the clash only when it shows that a person ruled on the earlier decision or its rule: it names it, replaces it, or answers a question that showed both sides. A ticket or a record that only repeats the request is still an ask.
- `extrapolates`: the frozen diff or an agent record introduces a major change far beyond the request that no human decision asked for or approved, as [Major changes](#major-changes) defines it. `major_change` names what makes it major. A smaller addition never gets this verdict. `relation` is `extrapolates`. `pr_clause` is that new text, verbatim. `file_anchor` is the path, or the path and the symbol. `decision_id` is the nearest human decision the change claims to serve. It may be empty. `approval` is `none`. This verdict wins over `compatible` for that unapproved major change, even when `explain_pr_decisions` says `compatible`. Do not emit both verdicts for the same row. Set `author_kind` from the logical-analysis test on the extrapolating record. That record is `agent`, including a linear-import record whose text says `Kory Code provenance: agent-authored`. When only the frozen diff introduces the behavior, `author_kind` is `unknown`. Leave `authority_tier` empty. Do not copy `author_kind` or `authority_tier` from the cited human decision. When `decision_id` is empty, leave `human_clause` empty and use an empty `chain`. When `decision_id` is set, put that human decision's verbatim text in `human_clause`. That citation does not make the row a human decision. Do not use this verdict for an implementation detail that carries out an approved human decision. When a ticket, a session, a pull request, or a question pick shows that a person asked for the behavior, record that person as the maker. The agent that wrote the ask down is the recorder. The agent record stays an agent decision. Do not emit this verdict for that person's ask.
- `compatible`: `relation` is `none`, or `explain_pr_decisions` says `compatible`. Do not use this verdict for an unapproved extrapolation. Do not use this verdict for an extrapolation a later human decision approved.
- `insufficient-evidence`: the registry could not support a relation. Do not guess one.

`decision_changes` is true when a row for this diff has verdict `contradicted-without-approval`, `extrapolates`, `changed-with-approval`, or `implicitly-superseded`. A past override that this diff does not contain stays in `chain` only. It does not set `decision_changes`. Otherwise `decision_changes` is false.

When `decision_changes` is false, set `summary` to `No decision changes`.

## Major changes

An extrapolation is a major change far beyond the request that the frozen diff or an agent record introduces and no human decision asked for or approved. It is major when the person who made the request would be surprised to find it and would want to review its design first. Each of these is major when the request does not name it and can be met without it. A general wish, such as "make it secure", does not call for one:

- `service`: a new service, server, worker, public endpoint surface, or outside system that has to be run or relied on.
- `pipeline`: a new build, deploy, release, or data pipeline, or a new power for an existing one, such as changing production settings or access.
- `scheduled_job`: a new job that runs on a schedule or on its own in the background, including one that deletes or changes stored data.
- `data_store`: a new database, bucket, queue, or other store of record, or a conversion of stored data that cannot be undone. A new column, log line, cache, or file of passing local state is not one. A new file that the application uses as the authoritative store for records is one. For example, a live drafts file remains the store of record when it has a read-only backup. An ordinary setting, such as a display preference, is not one, even when it is saved in a new file.
- `credential`: a new secret or key, a new place that can use an existing one, or a new way to grant people or systems access.
- `other`: another change of the same weight.

Read the whole diff and the pull request's description for each kind, also when the main feature was requested.

A smaller addition is not an extrapolation and never gets an `extrapolates` row, even when nobody asked for it and a person can see it. Examples are a message, a layout, a limit, a default, a retry, an edge case, a check inside an existing tool, a setting, a log line, a test, and a change to written guidance. Many small additions together are not a major one.

Size matters only for `extrapolates`. Check every change against the live decisions, however small it is. A small default, setting, or message that goes against one is `contradicted-without-approval`, with its `screening`. That a decision does not mention an addition is not a contradiction.

## Screening steps

Most contradictions are notes. These answers decide which few block. The existing
statement is the person's decision, and the new statement is the diff.

Work through these steps for each conflict and give the answers as "screening":
- "same_subject": true only when both statements rule on the same thing. Shared words, a shared
  feature name or a shared topic are not enough.
- "standing_rule": true when the existing statement is a lasting rule. False for a one-time pick,
  such as a card tap that filed one ticket, approved one plan or merged one change.
- "both_hold": true when a person could follow both statements at once, so the new one refines
  the existing one or adds to it.
- "prohibits_exact_action": true only when the existing statement explicitly forbids an action by
  name and the new statement does that same action. A one-time ban counts for what it named.
  Approving or picking something forbids nothing else.
- "protected": "production_data" when the existing statement requires approval before production
  data is changed, "access_control" when it limits who may do or see something, "secrets" when it
  protects credentials or keys, and the new statement breaks it. Otherwise "none".
- "stakes": a list of what a wrong choice would cost: "money", "access", "safety", "data",
  "hard_to_undo". An empty list when it could simply be changed back.
