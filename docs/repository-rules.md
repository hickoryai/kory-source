# Repository rules from Git

Kory Source reviews each pull request with the rules merged on the
repository's default branch. The Rules page in the dashboard is a read-only
browser of those same rules. To change a rule, edit it in Git and merge the
change. Nothing in the dashboard edits repository rules.

## Which rules apply to a file

- The root `AGENTS.md` applies to every file.
- An `AGENTS.md` in a folder applies to files in that folder and below.
- A file gets the root rules plus the rules of every folder above it, never a
  sibling folder's. Rules for `api/` never apply to `apiary/` or `web/`.
- A `CLAUDE.md` is read only for its `@path` import lines. The usual shim,
  `@AGENTS.md`, is not counted twice, and neither is an import of any
  `AGENTS.md` that already applies to the importing folder (such as the root
  one). A file imported from somewhere else takes the importing folder's scope.
- In a diff that touches several folders, each rule file is labelled with the
  changed files it covers.
- A moved file gets the rules of both its old and its new folder, so a move
  cannot take a file out from under a rule.

## Links in a rule file

Links are classified the same way every time:

| Kind | When | Read? |
| --- | --- | --- |
| Instruction | The sentence holding the link starts with Read, Follow, Obey, Apply, Check or Consult; the verb follows a comma or colon ("Before editing, read …"); the verb is right before the link; or the sentence says "full rule", "full contract", "rules in", "rules are/live in", "is the rule", "required reading", or "must read/follow". | Yes, with the linking file's scope. Only the named section when the link has `#anchor` or is followed by `§ "Heading"` or `§2.1`. |
| Illustrative | Anything else, such as "See [the runbook](…)" or "e.g.". | No. Listed on the Rules page. |
| Scope pointer | The target is another `AGENTS.md` or `CLAUDE.md`. | No. That file applies in its own folder. |
| External | A URL. | No. |

Markdown links (inline and reference-style), backticked paths to `.md` files
that exist in the repository, and `@path` lines are all considered. Paths
resolve relative to the rule file first, then to the repository root.

### Caps, and what they leave unread

- **One level.** Links inside a linked document are not followed; each one
  that reads as an instruction is listed, and one that cannot be read
  (missing, outside the repository, a symlink, not Markdown) is a gap. Runbooks link across most of a
  documentation tree, so following them would read far more than the rule file
  asked for.
- **6,000 characters** per linked document or section, and 200,000 per rule
  file. The rest is listed with its size.
- **300 linked documents** per revision.
- **Review budget.** Each review chunk shows up to `MIRA_REPOSITORY_RULE_CHARS`
  characters of rule files (default 96,000) and
  `MIRA_REPOSITORY_RULE_LINK_CHARS` of linked documents (default 24,000),
  broadest scope first.

A missing target, a link outside the repository, a symlink, a section that is
not there, a non-Markdown target, or anything a cap cut is a coverage gap. It
is never dropped silently: the Rules page lists every gap, and a review lists
the gaps that cover its files.

## Keeping rules current

Each registered GitHub repository has one stored snapshot of its rules at the
default branch's head. It is refreshed by:

- the hourly sync;
- a push to the default branch (the GitHub App's push webhook);
- a review that finds the head has moved since the last sync.

A sync replaces the whole snapshot, so merged adds, edits, moves and removals
all show up. It reads the head commit, one recursive tree, and the rule files
and linked documents, with an installation token scoped to that one repository
with `contents: read`. Blobs that did not change are reused. If a rule file
cannot be read, nothing new is stored and the old snapshot is kept and marked.
A linked document that cannot be read is listed as unreadable, and the next
sync reads it again even if the head has not moved.

A push marks its merge as pending until a read covers it. Webhooks can arrive
late or out of order, so a read covers every merge seen before the read began:
it read the branch after them. A late webhook for an older merge is cleared by
the next read, even when the head is already current. A merge seen while a read
is running stays pending for the next read.

Several instances can sync the same repository at once. Each write carries the
time its read began, and the database keeps the read that began last: a slower,
older read never replaces a newer snapshot or marks it as failing, and its
review uses the newer snapshot. A check that found the head unchanged updates
only if the stored snapshot is still at the revision it checked, so a row's
revision always matches its rules. The switch to Git-only rules applies only while
the read whose inventory proved parity is still the latest one and succeeded. If
a later read replaced it or failed, nothing switches, and the next successful
read with parity switches the repository over. This assumes the instances' clocks agree to
within a read's duration.

The Rules page shows the snapshot's revision and whether it is:

| Status | Meaning |
| --- | --- |
| Up to date | The last check matched the default branch. |
| Catching up | A read failed, or a merge no read has covered yet was seen, under 30 minutes ago. |
| Stale | That lasted over 30 minutes, or no check succeeded for 2 hours. |
| Not synced | No snapshot yet. |

The mirror needs `MIRA_GITHUB_APP_ID` and `MIRA_GITHUB_PRIVATE_KEY`. GitLab and
Forgejo repositories have no mirror yet: their reviews say rules are
unavailable and their dashboard rules keep applying.

## One revision per review

A review reads the default branch's head once, on the server, and uses that
revision for every chunk, the self-critique pass, the
`.github/review-rules.yml` checks, and snapshot reviews. It never takes a
revision or rule text from the pull request or from a client. A pull request
that edits, adds, moves or deletes a rule file, or edits a document a rule file
requires, is reviewed with the merged rules; the review says those edits apply
after merge.

If the head cannot be read, the review uses the stored snapshot and says how
old it is. With no snapshot at all, the review says repository rules are
unavailable.

## Moving off dashboard rules

Dashboard rules (global rules and each repository's own rules) can no longer
be created, edited, toggled or deleted; those routes return `410 Gone`. Active
ones keep applying to a repository's reviews until that repository switches to
Git-only rules.

On every sync, each active dashboard rule is checked for a Git equivalent:

| Result | Meaning |
| --- | --- |
| In Git | Every sentence equals a sentence of a whole-repository Git rule (root `AGENTS.md`, its imports, or a document it requires), within the part every review shows. |
| Only in a folder | None of the text is in whole-repository rules, and some is in a nested `AGENTS.md`. Dashboard rules apply to every file, so this is not equivalent. |
| Past the rule budget | The text is in whole-repository rules but past what a review shows. |
| Partly in Git | Some sentences are in whole-repository rules; others are missing or only in a folder. |
| Not in Git | No match. |

Sentences are compared after removing Markdown markup, list markers, case and
spacing. Containment does not count ("use X" is not "don't use X"), and nothing
is fuzzy.

When every active dashboard rule is in Git, the repository switches to Git-only
rules at that revision. From then on its reviews use no dashboard rules and no
`AGENTS.md` text from the indexing-time conventions. The switch is recorded once
and never undone. There is no way to waive a dashboard rule: an unmatched rule
keeps the repository on its current coverage until a merged Git rule covers it.

## What this does not change

- Learned rules (the Learnings page, their approval queue, and the dashboard's
  pending-learnings card) are feedback, not repository rule authoring. They
  work as before.
- `.github/review-rules.yml` checks and the `AGENTS.md` hook-rule mirror
  (`REGISTRY_AGENT_RULES_*`) work as before.
