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
caller's token names no person. A Personal decision never makes an author and is never
compared, named or counted.

## The steps

1. `put_decision` answers with `saved: false`, `challenge: "compare"`, an `id` that starts
   with `chl_`, and `pending_work`. Sending the same save again returns the same challenge.
2. The agent answers `pending_work` through `complete_text_decision_check`, with the id as
   `job_id`. If no decision is changed, the last answer saves the new one
   (`saved: true`, `challenge: "no_change"`).
3. Otherwise the answer has `challenge: "ask_person"` and `changes`. Each names a decision,
   its author, the relation, the clause on both sides and the effect. The agent asks.
4. The person answers with `resolve_conflict` and that id. `supersede` saves the decision
   for everyone, `keep` drops it, and `defer` leaves the question open. Only the person
   whose agent sent the decision can answer, with the same proof as for any conflict.

A held decision is not a decision: no search, review or push check reads it. It is deleted
when it is answered, 2 hours after the last comparison, or 7 days after the question. The
agent clean-up job of each server deletes what is past its time, also when nobody calls.

## What a confirmed change does

| Relation | Earlier decision |
|---|---|
| `reverses` | Superseded by the new one. |
| `narrows`, `widens` | Stays in force. A `conflicts_with` link with the status `kept_both` ties the two. |

The new decision, its links and the notices commit together, or none of them does. The
background check does not open an answered conflict again, so the push stays free.

Each earlier author gets a notice. It stays on the Decisions page until they dismiss it,
and their next agent session gets it once as an agent message when it registers. Nothing
goes to Slack or email. A notice is not shown while the new decision is not live.

## Time limits

No model runs on the server. The lookup may take 2 seconds, inside the save's own limit
(`docs/decision-save-limits.md`). If it takes longer or fails, the save goes on as before,
and the background conflict check still judges it. A comparison that the agent reports as
failed does not hold the save either.

## Page and monitor owners

`set_area_owners` replaces the list of one `source` (`page` or `monitor`) for one
repository. Only an import operator of the corpus policy may call it. A path that ends in
`/` covers the files under it. An empty or malformed list is refused whole, so a failed
send leaves the last list in use.
