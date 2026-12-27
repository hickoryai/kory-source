# Registry contradiction gate

The hickory-ai push hook (out of this repository) calls this contract before
`git push` and `gh pr create`. It asks whether the current agent session still
holds a conflict with a person's decision. This service does not install that
hook.

Every decision is a record of what was said, labelled with who said it. When
an agent writes a record, it is checked against people's decisions at write
time. A conflict is an active `conflicts_with` link from the new record to the
person's record. An agent's record never replaces a person's decision on its
own.

An answer is stored on the new record's session. A second session does not
inherit it. A merge never resolves a conflict (HAI-12825).

## Which conflicts a person sees

By default every conflict that is still open stops work. A push is blocked while
`session_conflicts` says `unresolved: true`. Conflicts settled as notes stay notes, and the
owner's switch below still applies. The rest of this section describes
`KORY_SOURCE_DECISION_CHECKS=off`, where only the conflicts marked **stop** do. See
[decision-checks-on.md](decision-checks-on.md).

A judge that finds a conflict also answers fixed steps about it, and Kory Source stops at
the first one that settles it (`registry/screening.py`):

| Step | Result |
|---|---|
| The two statements rule on different things | note |
| The earlier one was a one-time pick, not a lasting rule | note |
| A person can follow both | note |
| The same person has a newer decision that asks for this | note, unless the older one is a protected rule or prohibits exactly this. For two records. A text check asks a [follow-up judge](source-questions.md#check-a-ticket-or-plan) instead. Both records stay; a person marks one as replaced with `supersede_decision` |
| It breaks a rule on production data approval, access control or secrets | **stop** |
| A person already answered these exact words with `supersede` | note |
| The owner switched the decision checks off | note |
| It does exactly what a person explicitly prohibited | **stop** |
| A person already answered it, or the same decision on the same ticket | note |
| It could cost money, access, safety or data, or is hard to undo | ask once, stops nothing |
| Anything else | note |

Only `stop` holds work. A conflict nobody screened is a note. The upgrade queues open conflicts
of an earlier release for screening, and until then they stop nothing. A missing
decision, an unfinished check and an unknown ticket never stop anything. Notes are kept in
the log and in `registry_conflict_screens`.

An answer holds in every session, for the work of the person it was about. Another person's work
gets its own question. When nobody knows whose work a record is, the answer holds for that
record alone. An answer that accepts work nobody asked for settles no contradiction. `supersede`
on a clause of a text replaces only the answering person's own decision; `replaces` in the
reply says whether it did. To replace another author's decision for everyone, use
`supersede_decision`. A question that was answered does not come back, also when
the same ticket words it differently. A prohibition passes only on `supersede` of those exact
words, or on the owner's switch.

## The owner's switch

The owner can switch the decision checks off for their own work, like turning off merge
protection. It works at once, stays on until they turn it off (or for the `minutes` they
give), and never covers production data approval, access control or secrets.

- Dashboard: the switch on the Decisions page, or `PUT /api/registry/check-override`
  with `{"on": true, "minutes": 60}`. `GET` shows the state and the newest 50 uses.
- Chat: the MCP tool `override_decision_checks`. It needs one verified message in
  which the owner orders it. A question, a condition, a quoted line or a remark about it is not
  enough. The message may hold nothing else but a greeting or thanks, because another sentence could
  limit the order or take it back. A time such as `for 2 hours` is kept. Any other limit, such as `until the release`
  or `for this ticket`, is refused, because the server cannot keep it. A quote that only an
  agent passes on is refused.

Each switch and each check it passed is recorded in `registry_check_override_uses`.

## Assumption

A review-time hit does not write a registry object. The review finding is the
whole output of that path. Writing a reviewer-generated record would add
agent-authored churn to the registry. The finding quotes both registry ids
when a conflicting record already exists, and otherwise the person's record id
plus the PR clause. It always quotes both clauses, at blocker severity.

## Does this session hold an unresolved conflict?

MCP tool `session_conflicts`. The caller is a registry JWT (`Authorization:
Bearer`), agent or human. Agent tokens can read. They cannot answer.

```json
{ "session": "sess-a" }
```

Response `structuredContent`:

```json
{
  "session": "sess-a",
  "unresolved": true,
  "conflicts": [
    {
      "object_id": "reg_…",
      "existing_id": "reg_…",
      "session": "sess-a",
      "relation": "narrows",
      "new_clause": "does not grant engineers edit on Artifact-made Apps",
      "existing_clause": "engineers hold full collaborator rights on every Interactive App",
      "answer": null
    }
  ],
  "pending_checks": ["reg_…"],
  "unfinished_checks": [
    { "object_id": "reg_…", "conflict_check": "failed", "reason": "timeout" }
  ]
}
```

`pending_checks` lists this session's live records whose conflict check has
not finished. A decision write returns before a seat judge answers, and the
background recheck records the verdict within seconds to a minute. A conflict it
finds appears in `conflicts` then. A hook that must not push before every check
finished polls until `pending_checks` is empty.

`unfinished_checks` lists records whose judging stopped without a full verdict
(`partial`, `failed` or `not_run`, with the stored reason). An empty
`conflicts` next to an entry here means the record was not fully checked, not
that it was checked clean. The recheck retries the
unanswered candidates after five minutes, then every hour.

`unresolved` is the bit the hook blocks on. It is true only while a conflict whose
`action` is `stop` is not settled. `keep` and `supersede` clear it, `defer` does not. Another session's answer does not, except a `supersede` to the same words of the same person's work, which never clears a protected rule. `override` says whether the owner's switch is on.

HTTP, same body, dashboard session required by `/api/*` like the other
registry reads:

```
GET /api/registry/session-conflicts?session=sess-a
```

The query parameter is the session id. It is not a path segment, because a
session id may contain `/`.

## Answering

MCP tool `resolve_conflict`, human JWT only. The author of the new record
cannot answer. HTTP is admin-only, same as confirm and retire:

```
POST /api/registry/objects/{id}/resolve
{ "choice": "keep" | "supersede" | "defer" }
```

- `keep`: the new record becomes `retired` with reason
  `conflicts_with_existing`. The person's record stays live.
- `supersede`: the new record stays `recorded`, an active `supersedes` link
  is added, and the old one becomes `superseded`. `decided_by` is the person
  who answered.
- `defer`: the new record stays `recorded` and the session can continue
  editing. The question does not return. A conflict that stops work still blocks a push.

## Prompt counter

```
GET /api/registry/conflict-prompts
```

It counts judge calls. It is not the number of cards a person saw.

MCP tool `conflict_prompt_counts` returns the same object:

```json
{
  "prompts": 4,
  "answers": { "keep": 1, "supersede": 0, "defer": 1 },
  "by_session": [{ "session": "sess-a", "prompts": 2 }]
}
```

`prompts` counts seat judge calls, including review-time calls. Review-time
calls are keyed `review:{owner}/{repo}#{pr}`. `answers` is the current
keep / supersede / defer split, one row per answering session.
