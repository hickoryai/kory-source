# Marking older decisions Personal

Imported history is never changed here: everyone who may read it keeps it, and the registry
refuses to make an imported decision Personal this way.

Decisions recorded in the registry itself before the Personal scope existed
(`docs/decision-scope.md`) are all shared too. `python -m mira.registry.scope_backfill`
makes those that are clearly one person's own preference Personal, after that person has
read a preview and approved it.

It is dormant: no server, schedule or request handler imports it. It runs only as the
import operator (`REGISTRY_IMPORT_OPERATOR`) that the corpus policy lists. The policy is
checked again before each change. Only `queue-preview` has a model read anything, through
the import worker queue. An undo queues the conflict check of each decision that it shares
again.

| Command | Changes decisions | Prints |
| --- | --- | --- |
| `queue-preview [--run RUN]` | No | The run, its status and counts |
| `apply --run RUN --approval D` | Yes | The digest, how to undo it, and counts |
| `questions [--answers FILE]` | No | The public wording of each decision that needs an answer |
| `preview [--answers FILE]` | No | The preview, to keep as a file |
| `report --preview FILE [--format json]` | No | The whole preview, for the operator only |
| `report --preview FILE --owner EMAIL [--format json]` | No | One owner's part, and what they record to approve it |
| `apply --preview FILE --approval D` | Yes | The run, how to undo it, and counts |
| `undo --run R --approval D` | Yes | The run and counts |
| `apply` or `undo` with `--dry-run` | No | The same as without it |

## Dry run

Add `--dry-run` to an `apply` or `undo` to see what it would do before you run it:

```
python -m mira.registry.scope_backfill apply --run RUN --approval D --dry-run
python -m mira.registry.scope_backfill undo --run R --approval D --dry-run
```

It changes no record, and creates no registry where there is none. Opening a registry can
bring its tables up to date first, as every command here does. It takes the path of the real
command, with the same locks, and stops before the first write, so it needs the same
operator and the owner's approval first. It refuses an unknown run, and an approval that is
missing, taken back or someone else's, with the same error and exit code 1. After a refused
dry run, the rows that wait for `apply` stay. A decision that it would change counts as
changed for those after it, as in the real run. Like the real `undo`, its dry run tests the
approval only for a decision that it would still change. When all were undone or changed
since, it prints those counts.

It exits with 0 and prints the JSON of the real command: `run`, `counts` and, for an apply,
`undo_with`. A count that is zero is left out:

| Count | In a dry run of `apply` | In a dry run of `undo` |
| --- | --- | --- |
| Would change | `applied` | `undone` |
| Changed since, left alone | `skipped_changed` | `skipped_changed` |
| The registry would refuse it | `refused` | `refused` |
| Already done | `already_done` | `already_undone` |

No name, decision id or wording is in it, or in its log. The counts hold for that moment: the
real command tests each decision again.

## With the queue and the page

This way needs no file and nobody who reads other people's decisions.

1. Run `queue-preview`. It prints an opaque run id and counts. It exits with 1 while
   decisions are unanswered: run it again to go on. `--run` refuses any other run. Only one
   sort runs at a time, and a second one is refused. A job that was killed holds nothing.
2. Each owner with something to answer finds a card above the filters of the Decisions page.
   They type the approval that it shows, or keep everything shared. After that the card shows
   the run, the id of the approval, and how many changes are still to be made.
3. Run `apply` with that run and approval, once for each approval. Again with the same two
   changes nothing. An approval that was not given in that run is refused.
4. `undo` takes the digest that `apply` printed as its `--run`, and the owner's separate
   approval of the undo (see Approval).

**In production** all of these run in the production import workflow, which has to pass the
source `scope-backfill`, the same operator identity, corpus policy, extraction model
(`REGISTRY_EXTRACTION_MODEL`) and worker connection as its other sources, and the run and
approval ids. `apply` and `undo` need its approval of a production change too. Run one at a
time.

**What the worker reads.** Instructions, and the public wording of up to 20 decisions,
numbered. No id, owner or outcome. A text with an email address or the name of its owner,
author or decider is not sent, however short the name: that decision is `unclear`
(`names_a_person`). The queue tests that each decision is shared, reads the same and is of a
repository that is switched on when it takes the prompt, hands it out and sends it. No lock
is held while the worker answers. A decision that the reply leaves out or answers twice is
asked again. The prompt and the reply are deleted from the queue once the job has read the
reply. What a killed job left goes when the run goes on, or when a worker asks for work
after the deadline of that prompt.

**What is stored.** `registry_scope_backfill` holds ids, owners, digests, outcomes, reasons
and answers, and no wording. A preview shows only once its run is complete, and a later run
replaces it. It is deleted when the last owner with candidates has answered, or at once when
there is none. An approval copies that owner's candidates to rows that wait for `apply`,
which deletes them when it is done. No answer grants nothing.

**Who reads it.** The job, and the owner of a row on the page. The server takes the owner
from the sign-in. There is no parameter for it and no view for admins. Titles and summaries
are read from the decisions that are still shared when the page asks.

**An approval** is the owner's own Personal decision, saved together with the rows that wait.
One whose preview was replaced, was answered already, or names a decision that changed is
refused, and nothing is saved. `apply` tests each decision again. Retiring the approval stops
it.

## With files

1. Run `questions` and have them answered (see Questions).
2. Run `preview` with the answers and keep what it prints. It exits with 1 while a decision
   has no answer: run `questions` with the same answers to get the rest.
3. Run `report` and read it yourself. It names the decisions of several people, so do not
   send it to an owner. It counts the candidates by owner.
4. For each of those owners, run `report --owner` and send that person only their own.
5. An owner who agrees records the decision that their report ends with (see Approval).
6. Run `apply` with the preview and the id of that decision, once for each owner who agreed.
   Keep the run that it prints.
7. If it was wrong, the owner approves the undo, and you run `undo` with that run.
8. Delete the files.

## Questions

`questions` prints one JSON object per line: first the instructions, then each decision that
the fixed rules leave open, with its id, a digest and the wording that anyone may read. A
decision without public wording is not asked. A scope change of a decision waits until its
line is out, so write them to a file.

The operator has them answered with whatever they may use for shared decisions, and passes
the answers as a file, one JSON object per line. An answer counts only for the exact wording
that it was about.

## Preview

It reads the live shared decisions that were recorded in the registry itself. Each gets one
outcome, and the first rule that fits decides:

| Outcome | When | Then |
| --- | --- | --- |
| `no_known_owner` | The registry does not name exactly one owner | Stays shared |
| `product` | It has a code anchor, a pull request or a merge commit | Stays shared |
| `unclear` | It replaces or is replaced by a decision, has an open conflict or area question, its scope was changed before, another person's shared decision says the same in public, or nobody else may read its wording | Stays shared, listed |
| `product` or `unclear` | The answer says so, is under 0.9 sure, or cannot be read | Stays shared; `unclear` is listed |
| `candidate` | The answer says personal preference, at 0.9 or more | `apply` makes it Personal |

The same text by another person counts only as far as its public wording shows: a match of
hidden words is not reported.

What it prints holds ids, owners, outcomes and digests, and no wording. `preview` stores
none of it.

## Report

It holds counts by outcome, reason and owner, up to ten example candidates (the surest and
the least sure) and every unclear decision.

With `--owner`, all of that is of that person's decisions alone. It has no decision,
wording, name or count of anyone else, and no decision without a known owner. Only this
report ends with a text to approve. It has none while the preview is unfinished, or once one
of that person's candidates changed: run a new preview then.

The text is read when the report is printed, and only from decisions that are still shared.
A Personal decision is not in a report at all. A scope change of a decision that the report
names waits until the report is printed, so write a long one to a file, not to a pager.
Titles and summaries are escaped, so the Markdown shows them literally.

## Approval

`--approval` names a live decision that says only `Approve scope backfill R`, or for an undo
`Approve scope backfill undo R`. R is a digest of that person's candidates in that preview,
so an approval covers what their report counted and nothing else. The registry works the
text out itself when it writes, and holds the lock of the approval meanwhile: retiring it
stops the rest.

It counts only when the owner typed it under their own sign-in. An agent's record does not
count. Neither does one that an agent worded for a person, even with a matching quote,
because the person may have said yes to something else. The registry knows which account
signed in, not who sat at it: a tool that holds a person's own sign-in could record one too.

## Apply

It locks each candidate and tests it again: the same revision, words, public wording, scope
and owner, and none of the rules above. One that fails is counted `skipped_changed` and stays
shared. The rest change as the page's Scope control changes them, with the same checks,
evidence audience and `scope_changed` history. The history event also names the run. Running
it again changes nothing, and goes on after a stop. When two overlap, each decision changes
once.

## Undo

It finds the changes of a run in the history of the decisions, and gives each one its
earlier scope back, with one more `scope_changed` event and the conflict check that a switch
to shared queues. It leaves a decision Personal, counted `skipped_changed`, when anyone
changed it or chose its scope again, recorded evidence for it or linked it to code since, or
when its repository is switched off. No approval works twice: an apply must be the first
change of a decision's scope, and an undo needs it to be still the only one. One that a Personal decision replaced is `refused`, as on the page. A new
preview lists undone decisions as `unclear`, so they do not become Personal again.
