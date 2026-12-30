# Marking older decisions Personal

Decisions recorded before the Personal scope existed are all shared
(`docs/decision-scope.md`). `python -m mira.registry.scope_backfill` makes the ones that
are clearly one person's own preference Personal, after that person has read a preview and
approved it.

It is dormant: no server, schedule or request handler imports it. It runs only as the
import operator (`REGISTRY_IMPORT_OPERATOR`) that the corpus policy lists. The policy is
checked again before each decision.

| Command | Changes decisions | Prints |
| --- | --- | --- |
| `questions --model M` | No | The public wording of each decision that needs an answer |
| `preview --model M [--answers FILE]` | No | The preview run id, its status and counts |
| `report --run R [--format json]` | No | The whole preview, for the operator only |
| `report --run R --owner EMAIL [--format json]` | No | One owner's part, and the digest they approve |
| `apply --preview-run R --confirm DIGEST --approval D` | Yes | The apply run id and counts |
| `undo --run A --approval D` | Yes | Counts |
| `discard --run R` | No | How many rows it dropped |

## Order of work

1. Run `questions` and have them answered (see Questions). M names who answers, such as a
   model.
2. Run `preview` with the same M and the answers. If its status is `incomplete`, a decision
   changed or has no answer. Run both again: they go on where they stopped.
3. Run `report` and read it yourself. It names the decisions of several people, so do not
   send it to an owner. It counts the candidates by owner.
4. For each of those owners, run `report --owner` and send that person only their own.
5. An owner who agrees records the decision that their report ends with (see Approval).
6. Run `apply` with the preview run id, the digest from their report and the id of that
   decision. Run it once for each owner who agreed.
7. If nobody else will agree, run `discard`.
8. If it was wrong, the owner approves the undo, and you run `undo` with the apply run id.

## Approval

`--approval` names a live decision that says only `Approve scope backfill DIGEST`, or for an
undo `Approve scope backfill undo A`. It counts only when a person typed it under their own
sign-in. An agent's record does not count. Neither does one that an agent worded for a
person, even with a matching quote, because the person may have said yes to something else.
The registry knows which account signed in, not who sat at it: a tool that holds a person's
own sign-in could record one too.

DIGEST is of that person's own candidates, so it covers what their report counted and
nothing else. An undo covers their decisions in that apply run. Those of other people wait.
The approval is read again before each change, so retiring it stops the rest.

## Questions

This command calls no model and queues no work. `questions` prints one JSON object per line:
first the instructions, then each decision that the fixed rules leave open, with its id, a
digest and the wording that anyone may read. A decision without public wording is not asked.
A scope change of a decision waits until its line is out, so write them to a file.

The operator has them answered with whatever they may use for shared decisions, and passes
the answers as a file, one JSON object per line. An answer counts only for the exact wording
that it was about. Without `--answers`, `preview` sorts by the fixed rules alone. The file is
the operator's to delete.

## Preview

It reads the live shared decisions of the operator's corpus and those recorded in the
registry itself. Each gets one outcome, and the first rule that fits decides:

| Outcome | When | Then |
| --- | --- | --- |
| `no_known_owner` | The registry does not name exactly one owner | Stays shared |
| `product` | It has a code anchor, a pull request or a merge commit | Stays shared |
| `unclear` | It replaces or is replaced by a decision, has an open conflict or area question, its scope was changed before, another person's shared decision says the same in public, or nobody else may read its wording | Stays shared, listed |
| `product` or `unclear` | The answer says so, is under 0.9 sure, or cannot be read | Stays shared; `unclear` is listed |
| `candidate` | The answer says personal preference, at 0.9 or more | `apply` makes it Personal |

The same text by another person counts only as far as its public wording shows: a match of
hidden words is not reported.

One preview of a corpus runs at a time. A second one stops at once. If a preview crashes,
its lock expires 15 minutes after its last write.

A decision that a finished preview of the same corpus, model and rules sorted is not sorted
again unless its revision, its words or its public wording changed, or that preview's rows
were dropped (see What is stored).

## Report

It holds counts by outcome, reason and owner, up to ten example candidates (the surest and
the least sure) and every unclear decision.

With `--owner`, all of that is of that person's decisions alone. It has no decision,
wording, name or count of anyone else, and no decision without a known owner. Only this
report ends with a digest, which names the exact set of changes that this person can
approve: the candidates that the report counts, and those already changed under it. An
unfinished preview has none and cannot be applied. A candidate that changed since the
preview is dropped from it by this report, so a digest from an earlier one no longer counts.

The text is read when the report is printed, and only from decisions that are still shared.
A Personal decision is not in a report at all. A scope change of a decision that the report
names waits until the report is printed, so write a long one to a file, not to a pager.
Titles and summaries are escaped, so the Markdown shows them literally.

## Apply

The policy must still list the operator. The registry checks the owner's approval itself,
in the same transaction as the change. It locks each candidate and tests it again: the same revision, words,
public wording, scope and owner, and none of the rules above. One that fails is counted
`skipped_changed` and stays shared. The rest change as the page's Scope control changes
them, with the same checks, evidence audience and `scope_changed` history. The history
event also names the apply run. Running it again changes nothing, and goes on after a stop.
When two runs overlap, the first result of each decision stands, so `undo` still finds it.

## Undo

It gives each decision of that apply run its earlier scope back, with one more
`scope_changed` event and the conflict check that a switch to shared queues. It leaves a
decision Personal, counted `skipped_changed`, when anyone changed it, recorded evidence for
it or linked it to code since, or when its repository is switched off. One that a Personal decision replaced is `refused`, as on the page. A new
preview lists undone decisions as `unclear`, so they do not become Personal again.

## What is stored

`registry_scope_backfill` (migration 056) has one row per sorted decision: ids, revision, a
digest of the words and of their public copy, outcome, reason code, owner, earlier scope,
confidence, model and what was done. It holds no wording. The rows are temporary:

- When `apply` leaves no candidate waiting, only the rows of decisions it changed stay.
  `undo` needs them.
- `discard` does the same at once, for a preview nobody will apply.
- A preview that was not written to for 30 days is dropped the same way by the next command.
- `undo` drops the row of each decision it restores, once no candidate waits.

A later preview sorts a decision whose row was dropped again. What stays for good is the
`scope_changed` history of each changed decision, and one `registry_import_runs` row per
preview, with counts and no decision's owner.
