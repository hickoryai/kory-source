# Decision scope: who a decision is for

Every decision has one scope.

| Scope | Stored as | Who reads it |
| --- | --- | --- |
| Personal | `personal` | Its owner, their own agents, and admins on the dashboard |
| Repository | `repo` | Everyone who reads the registry |
| Organization | `org` | Everyone who reads the registry |

Corpus access (`docs/decision-history-import.md`) and hidden wording
(`docs/decision-wording.md`) still apply on top. Scope never widens either one.

## The one access rule

`mira.registry.access` holds the rule once, for SQL (`personal_sql`) and for a
loaded row (`personal_visible`). `visible_sql` and `visible`, which every read
uses, include it. A new read path that uses them needs nothing more.

An `AccessContext` says whose Personal decisions the caller may read:

- `people`: the caller's own identities. A dashboard session gives its username
  and email. A registry token gives its `owner` claim, and a person's token also
  its `sub`.
- `all_personal`: true only for an admin signed in to the dashboard. An admin's
  token or agent reads only that admin's own.

A context that names nobody reads no Personal decision. That covers reviews, the
review gate, imports, background jobs and an agent token with no `owner`.

Nobody else can learn that a Personal decision exists. Counts, page totals,
search, history and conflict states are the same with and without it, and
asking for it by id gives the answer for an unknown id.

## Fields

Migration `051_personal_scope.sql` adds `scope_owner` to the five record tables.
It holds the owner of a Personal record, trimmed and in lower case, and is empty
on every other record. The migration changes no stored scope.

`put_decision` accepts `scope: "personal"`. The service sets `scope_owner` from
the token: the person, or the person the agent acts for. The caller cannot name
an owner, and a token that names nobody is refused.

Agents work the scope out and never ask for it. How a product works is `repo` or `org`.
A person's own preference is `personal`, and so is anything unclear. When `put_decision`
gets no scope, it stores the decision as Personal. A token that names nobody has no owner
to keep it for, so its save without a scope is stored as `repo`, as before. The default is
in the MCP tool only. An import or another part of the service names its own scope.

## What a Personal decision may touch

- It cannot supersede, correct or win a conflict against a decision that other
  people follow. It can replace its owner's own Personal decisions.
- It is attached only to concepts that already exist, because everyone reads
  concept names. Other names are left out.
- Its verification evidence is Personal too. One evidence record cannot be
  written for both a Personal decision and a shared one. When a scope is
  corrected later, evidence for several decisions is Personal while any of them
  is. If those belong to two people, only admins on the dashboard read it.
- A source text it came from, such as a chat transcript, is private with it: the
  text and its payload open only for someone who may read every Personal decision
  linked to that source. So when a shared decision came from the same source, other
  people lose the source text behind it, and its link in the evidence list. The
  shared decision keeps its title, summary and quote, and an approval stays proven.
  There is no shortened version of the text.
- Its conflict check reads shared decisions and its owner's own. A shared
  decision is never checked against a Personal one, and never shows a conflict
  with one.
- Its text is never sent to a judge on another person's computer (a review
  worker's or a requester's seat). There the check ends as `not_run` with reason
  `personal`. A judge that runs inside the service still checks it.
- An import that updates the record keeps it Personal.
- Retiring a decision that replaced it makes it apply again for its owner. The
  person who retired that one, if they may not read it, is told nothing about it.
  Its conflict check then follows the rule above.
- Its pull request never says which pull request built its ticket, so it moves no
  other decision on that ticket.

## Correcting a scope

The decision panel shows a Scope control to the decision's owner and to admins.
It calls `POST /api/registry/objects/{id}/scope` with `{"scope": "personal"}`,
`"repo"` or `"org"`. The owner is the author of a person's record, or the person
whose agent recorded it. An imported author counts only when it is an email
address, because another system's account name can equal someone else's name here.
A record that names a session id belongs to the person whose session it is.

When the owner shares their own Personal decision in an area that another person built, one
of their agents compares it first (`docs/decision-challenges.md`). The route then answers
`{"held": {...}}` instead of the decision, while the comparison runs or a question waits for
the owner. Only a comparison that finds changes needs the owner's answer. When it finds none,
fails or does not come in time, the decision is shared without one.

An admin who makes a decision Personal does not become its owner. The change is
refused when no owner is known, or when the decision already replaced a shared
one. A decision that a Personal one replaced can be shared only after that one.
Both still hold after the replacement is retired, because the restored decision's
history says that something replaced it.
A Personal decision that becomes shared is checked for conflicts again, because
decisions recorded meanwhile were not compared with it. Each change adds a
`scope_changed` version to the decision's history.

A scope change, and a retirement, holds the locks of the decision and of every
decision it replaced or that replaced it. Recording a replacement or evidence holds the locks of all
the decisions it names. So does the owner-correction pass while it queues two
decisions for an import worker, and the service again when the worker claims them.
The worker gets only shared ones: the service reads their scope once more right before
it sends the text. A change after that cannot recall it. These writes take locks in one order: decisions by id,
then the lock for replacement links or the evidence records by id. An import locks
its rows in the order it reads them. If the two block each other, one is rolled
back and starts again.

Older decisions kept the shared scope they had. An operator can mark the clear personal
preferences among them, after their owner reads a preview and approves it: `docs/personal-scope-backfill.md`.

## Limit

If a Personal decision holds words its owner typed, and another record copies
those words, the copy stays hidden as `docs/decision-wording.md` describes. A
reader of the copy sees that some words are hidden, not where they came from.
