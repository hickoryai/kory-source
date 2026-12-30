# Marking older decisions Personal

Decisions recorded before the Personal scope existed are all shared
(`docs/decision-scope.md`). `python -m mira.registry.scope_backfill` makes the ones that
are clearly one person's own preference Personal, after the owner has read a preview.

It is dormant: no server, schedule or request handler imports it. It runs only as the
import operator (`REGISTRY_IMPORT_OPERATOR`) that the corpus policy lists. The policy is
checked again before each decision.

| Command | Changes decisions | Prints |
| --- | --- | --- |
| `preview` | No | The preview run id, its status and counts |
| `report --run R [--format json]` | No | What the owner reads, and the digest |
| `apply --preview-run R --confirm DIGEST` | Yes | The apply run id and counts |
| `undo --run A` | Yes | Counts |

## Order of work

1. Run `preview`. If its status is `incomplete`, run it again: it goes on where it stopped.
2. Run `report` and give it to the owner. Wait for their yes.
3. Run `apply` with the preview run id and the digest from that report.
4. If it was wrong, run `undo` with the apply run id.

## Preview

It reads the live shared decisions of the operator's corpus and those recorded in the
registry itself. Each gets one outcome, and the first rule that fits decides:

| Outcome | When | Then |
| --- | --- | --- |
| `no_known_owner` | The registry does not name exactly one owner | Stays shared |
| `product` | It has a code anchor, a pull request or a merge commit | Stays shared |
| `unclear` | It replaces or is replaced by a decision, has an open conflict or area question, its scope was changed before, another person recorded the same text, or nobody else may read its wording | Stays shared, listed |
| `product` or `unclear` | The classifier says so, is under 0.9 sure, or gives an unreadable answer | Stays shared; `unclear` is listed |
| `candidate` | The classifier says personal preference, at 0.9 or more | `apply` makes it Personal |

The classifier gets only the wording that anyone may read. An import worker answers it, as
for owner corrections, so the policy's `owner_corrections.mode` must not be `off`. A
decision without public wording is not sent. Three calls in a row that fail stop the
preview. The same text by another person counts only when the operator may read that record.

One preview of a corpus runs at a time. A second one stops at once. If a preview crashes,
its lock expires 15 minutes after its last write.

A decision that a finished preview of the same corpus, model and rules sorted is not sorted
again unless its revision, its words or its public wording changed.

## Report

It holds counts by outcome, reason and owner, up to ten example candidates (the surest and
the least sure), every unclear decision, and the digest. The digest names the exact set of
changes. An unfinished preview has none and cannot be applied.

The text is read when the report is printed, and only from decisions that are still shared.
A Personal decision is not in a report at all. A scope change waits while the report reads
that decision. Titles and summaries are escaped, so the Markdown shows them literally.

## Apply

It asks no model. The policy must still admit it: with `owner_corrections.mode` at `off`,
nothing more changes. It locks each candidate and tests it again: the same revision, words,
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
`owner_corrections.mode` at `off`, so a change can always be taken back. One that a Personal decision replaced is `refused`, as on the page. A new
preview lists undone decisions as `unclear`, so they do not become Personal again.

## What is stored

`registry_scope_backfill` (migration 056) has one row per sorted decision: ids, revision, a
digest of the words and of their public copy, outcome, reason code, owner, earlier scope, confidence, model and what
was done. It holds no wording, and its rows are never deleted. The preview also has a row in
`registry_import_runs`, and its classifier prompts are in `registry_import_work`, like those
of every import.
