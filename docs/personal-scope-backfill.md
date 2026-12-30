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
| `preview` | No | The preview run id, its status and counts |
| `report --run R [--format json]` | No | The whole preview, for the operator only |
| `report --run R --owner EMAIL [--format json]` | No | One owner's part, and the digest they approve |
| `apply --preview-run R --confirm DIGEST --approval D` | Yes | The apply run id and counts |
| `undo --run A --approval D` | Yes | Counts |
| `discard --run R` | No | How many rows it dropped |

The corpus policy must also switch it on, with `"scope_backfill": true`. The default is off,
and the switch for owner corrections (`owner_corrections`) does not count. While it is off,
`preview` and `apply` refuse to run and import workers get no text of this pass.

## Order of work

1. Run `preview`. If its status is `incomplete`, run it again: it goes on where it stopped.
2. Run `report` and read it yourself. It names the decisions of several people, so do not
   send it to an owner. It counts the candidates by owner.
3. For each of those owners, run `report --owner` and send that person only their own.
4. An owner who agrees records the decision that their report ends with (see Approval).
5. Run `apply` with the preview run id, the digest from their report and the id of that
   decision. Run it once for each owner who agreed.
6. If nobody else will agree, run `discard`.
7. If it was wrong, the owner approves the undo, and you run `undo` with the apply run id.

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

## Preview

It reads the live shared decisions of the operator's corpus and those recorded in the
registry itself. Each gets one outcome, and the first rule that fits decides:

| Outcome | When | Then |
| --- | --- | --- |
| `no_known_owner` | The registry does not name exactly one owner | Stays shared |
| `product` | It has a code anchor, a pull request or a merge commit | Stays shared |
| `unclear` | It replaces or is replaced by a decision, has an open conflict or area question, its scope was changed before, another person's shared decision says the same in public, or nobody else may read its wording | Stays shared, listed |
| `product` or `unclear` | The classifier says so, is under 0.9 sure, or gives an unreadable answer | Stays shared; `unclear` is listed |
| `candidate` | The classifier says personal preference, at 0.9 or more | `apply` makes it Personal |

The classifier gets only the wording that anyone may read. An import worker answers it, as
for owner corrections, once the policy switches `scope_backfill` on. A
decision without public wording is not sent. Three calls in a row that fail stop the
preview. The same text by another person counts only as far as its public wording shows: a
match of hidden words is not reported.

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
approve. An unfinished preview has none and cannot be applied.

The text is read when the report is printed, and only from decisions that are still shared.
A Personal decision is not in a report at all. A scope change of a decision that the report
names waits until the report is printed, so write a long one to a file, not to a pager. Titles and summaries are escaped, so the Markdown shows them literally.

## Apply

It asks no model. The policy must still admit it: with `scope_backfill` off, nothing more
changes. It locks each candidate and tests it again: the same revision, words,
public wording, scope and owner, and none of the rules above. One that fails is counted
`skipped_changed` and stays shared. The rest change as the page's Scope control changes
them, with the same checks, evidence audience and `scope_changed` history. The history
event also names the apply run. Running it again changes nothing, and goes on after a stop.
When two runs overlap, the first result of each decision stands, so `undo` still finds it.

## Undo

It gives each decision of that apply run its earlier scope back, with one more
`scope_changed` event and the conflict check that a switch to shared queues. It leaves a
decision Personal, counted `skipped_changed`, when anyone changed it, recorded evidence for
it or linked it to code since, or when its repository is switched off. It works with
`scope_backfill` off, so a change can always be taken back. One that a Personal decision
replaced is `refused`, as on the page. A new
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

A later preview sorts a decision whose row was dropped again. The classifier prompts in
`registry_import_work` are deleted when the preview ends. What stays for good is the
`scope_changed` history of each changed decision, and one `registry_import_runs` row per
preview, with counts and no decision's owner.
