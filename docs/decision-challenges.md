# Changes to another author's area

A repository or organization decision applies to everyone. When an agent saves one in an
area that its person did not build, Kory Source asks that person first. Until they answer,
nothing is saved. The code is in `mira.registry.challenges` and `mira.registry.area_authors`.

## Who is asked

The area of a new decision is the live shared decisions tied to the same files, symbols or
concepts, and people's decisions that share words with it. At most 8 are compared, the
same number as in the existing conflict check. If nothing is tied, the word matches decide.

A person is an author of the area, and is not asked, when one of these holds:

| Source | Rule |
|---|---|
| Decisions | They made one of its live decisions, or their agent recorded it for them. With tied decisions, only those count. |
| Changes | They wrote 20% or more of the pull requests merged to its files in the past 365 days. |
| Owner lists | They own its page or monitors in the last list that `set_area_owners` stored. |

"Changes" counts merged pull requests that Kory Source reviewed, because only those have
their files stored. A GitHub login counts for a person when an administrator linked them.
When the decision names no file, the files of the area's decisions are used.

Nobody is asked when no source names an author, when the save is Personal, or when the
caller's token names no person. A save with a repository-scoped token is not asked about
either: it may not answer a comparison, so its save goes on as when the check cannot run. A
Personal decision never makes an author and is never compared, named or counted.

## The steps

1. `put_decision` answers with `saved: false`, `challenge: "compare"`, an `id` that starts
   with `chl_`, and `pending_work`. Sending the same save again returns the same challenge,
   also when both calls arrive at once or quote different messages. The submitted fields
   must match. Changing a field such as `source` makes it a different save.
   When the second save sees an equal confirmation committed since its first read, it
   returns that stored decision with `existing: true`. If several equal confirmations
   committed in that interval, it returns the first one, ahead of the ordinary quote key.
   The committed record is visible even if the writer's acknowledgment is delayed or lost.
   If the second save's first read queues until after the confirmation becomes visible,
   the second save may open one extra question. This can happen whether the confirming
   COMMIT starts before or after the second request arrives.
   If the first read fails or exceeds half a second, the area check
   still runs within its original deadline. A slow or failed area check lets the save
   go on without a question.
2. The agent answers `pending_work` through `complete_text_decision_check`, with the id as
   `job_id`. If no decision is changed, the last answer saves the new one
   (`saved: true`, `challenge: "no_change"`).
3. Otherwise the answer has `challenge: "ask_person"` and `changes`. Each names a decision,
   its author, the relation, the clause on both sides and the effect. The agent asks.
   When the reply has `next_result_offset`, the agent first reads the other changes with
   `complete_text_decision_check` and that `result_offset`.
4. The person answers with `resolve_conflict` and that id. `supersede` saves the decision
   for everyone, `keep` drops it, and `defer` leaves the question open. Only the person
   whose agent sent the decision can answer, with the same proof as for any conflict.

A held decision is not a decision: no search, review or push check reads it. It is deleted
when it is answered, 2 hours after the last new comparison answer, or 7 days after the question. The
agent clean-up job of each server deletes what is past its time, also when nobody calls.

An earlier decision can change while a save is held. If any of them was edited since it was
compared, or the caller may no longer read one that is being compared, nothing is saved and
the agent sends `put_decision` again. The save checks this once more in its own transaction,
under a lock on each of those decisions. If the person's access no longer covers a decision
that the question names, the confirmation is refused and the question stays.

## A direct replacement and a switch to shared

Two other changes are held by the same rules, limits and answers. For both, the decision
itself is no part of its area, so it makes nobody an author.

**`supersede_decision`.** The decision to be replaced is always part of the area and, once
the agent has answered, always one of the `changes` with `reverses`, whatever it found.
It counts as a direct tie when the decisions share a file, symbol or concept. Without a
direct tie, a word match counts toward authorship when it matches both decisions.
The person is still asked when the agent reports that the comparison failed. A
repository-scoped token may not answer a comparison, so its call goes straight to the
question, which then names only the decision to be replaced. A comparison of the same
replacement that waits for an unrestricted token gives way to that question.
Decisions that the person already answered about are not compared again. `supersede` makes
the replacement, `keep` leaves both decisions as they are. A call that is refused, such as
one for an unknown id, is refused at once. Nothing is asked when either decision is
Personal: only its owner can then make the call, and it changes nothing for anybody else.
A session's quoted owner words do not skip the question, as for a save.

**Personal to Repository or Organization on the Decisions page.** This is asked only of the
decision's own person. An admin who corrects someone else's scope is not asked.

1. The page has no agent, and no model runs on the server. So Kory Source sends an agent
   message to the newest live session of that dashboard account. It holds the `chl_` id and
   no text. Accounts that differ only by case count as different people.
2. That agent answers the comparison through `complete_text_decision_check`. Any agent of
   the same person may. If no decision is changed, the last answer shares the decision.
3. Otherwise the page shows the `changes`, and the person answers there or through their
   agent with `resolve_conflict`. `keep` leaves it Personal, also before the comparison ends.

The check does not hold the switch when it cannot run: with no live session that can
receive messages, the decision is shared at once. When no agent finishes the comparison
within 5 minutes of the switch, the agent clean-up job shares it. A question that the
person does not answer in 7 days is deleted, and the decision stays Personal. So does the
decision of an account that is removed while its switch waits.

`GET /api/registry/objects/{id}/scope-question` gives the owner the state of a waiting
switch, and `POST` answers it with the question's `id` and a `choice`. To everybody else
nothing waits. The earlier author gets a notice only once the decision is shared.

If either decision of a replacement, or the one to be shared, is edited or ends while the
change is held, the change is not made and has to be sent again.

A confirmed replacement or switch adds a `change_confirmed` version to the decision's
history. Who decided it, and when, stay as they were.

## Plans and tickets

`check_text_decisions` looks for the same areas before a text is filed. It uses the
decisions the text names, and for each paragraph or list item the decisions on the files it
names and people's decisions that share words with it. A file is looked up in the repository
that the agent's session registered and in those that the text names. With neither,
only words are matched. Among decisions that share words, one for
a single other repository is left out when the session's repository is known. A decision that
names no repository holds in each. A repository with the same name on another platform is
another one. The author rules above hold for each
area and for each file, so an author of one topic is still told about another. At most 8
decisions are compared in one text. The comparison reads their exact words, and a result
quotes hand-typed words only to the person who typed them. Those words are not searched, and
a Personal decision never takes part.

Each clash is screened like any other: a small one is a note and holds nothing. With the
decision checks off (see [decision-checks-on.md](decision-checks-on.md)), the 24 decisions
that a text is compared with include these.

A finding on one has `other_author: true` and the author's name. The person whose text it is
can answer its `conflict_id` with `supersede` in `resolve_conflict`. That lets these exact
words pass and changes no decision. As with any clash, a newer
decision of the ticket's owner on the same ticket settles it when it covers the same point.
It also ends when the text changes, when the earlier decision ends, or when a new check of
the text no longer finds it. A decision that a person already narrowed or widened is still
compared, together with the change they confirmed. That change holds for everyone, whoever
confirmed it. So text within it passes, and text that goes further is found. A change with
repository scope covers only text about that repository.

The comparison is told which repository the session registered, and what is kept of it counts
only there. An answer to a `conflict_id` counts in each of the person's texts with these
words. Only when the decision has a confirmed change with a narrower repository scope does an
answer stay in the repository where it was given. When the session registered none, it stays
in that session.

The search may take 2 seconds. If it takes longer or fails, the check goes on with what was
found by then, and `area` in the result has the status `not_run`. A finding from an earlier
check of the same text stays until its decision was compared again, also when better matches fill the
list: that decision comes first.

## What a confirmed change does

| Relation | Earlier decision |
|---|---|
| `reverses` | Superseded by the new one. |
| `narrows`, `widens` | Stays in force. A `conflicts_with` link with the status `kept_both` ties the two. |

The new decision, its links and the notices commit together, or none of them does. The
background check does not open an answered conflict again, so the push stays free.

Each earlier author gets a notice. It stays on the Decisions page until they dismiss it,
and their next agent session gets it once as an agent message when it registers. Nothing
goes to Slack or email. A notice is not shown while the new decision is not live, or while
either decision is Personal. If the message cannot be sent, the next session gets it.

## Time limits

No model runs on the server. The lookup may take 2 seconds, inside the save's own limit
(`docs/decision-save-limits.md`). If it takes longer or fails, the save goes on as before,
and the background conflict check still judges it. The one exception is a question whose
own write was sent but not confirmed in time: then the save answers that it timed out, and
sending it again finds the question or starts over. A comparison that the agent reports as
failed does not hold the save either. Only a direct replacement is still asked about then,
because the call itself names what it replaces.

## Page and monitor owners

`set_area_owners` replaces the list of one `source` (`page` or `monitor`) for one
repository. Only an import operator of the corpus policy may call it. A path that ends in
`/` covers the files under it. An empty or malformed list is refused whole, so a failed
send leaves the last list in use.

Use `owner/name` for GitHub or a platform-qualified name such as `gitlab:example/bakery`.
An existing unqualified owner list applies to GitHub. Pull request history also supplies
ownership evidence only for GitHub files.
