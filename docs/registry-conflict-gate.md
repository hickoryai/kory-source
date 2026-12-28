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
inherit it. `defer` lets the session continue editing and leaves the record
as it is. A merge never resolves a conflict (HAI-12825). Push and PR creation
stay blocked until someone answers `keep` or `supersede`.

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
unanswered candidates after five minutes, then every hour. Reason `personal` is
final: a Personal decision is not sent to a judge on another person's computer
(`docs/decision-scope.md`).

A change to another author's area is asked about before it is saved
(`docs/decision-challenges.md`). It never appears here and never blocks a push.

`unresolved` is the bit the hook blocks on. It stays true after `defer`:
the conflict remains in the list with `answer` set to `defer`. It becomes
false only after this session's record is answered `keep` or `supersede`.
Another session's answer does not clear it.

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
  editing. Push and PR creation stay blocked until someone answers `keep`
  or `supersede`. The conflict stays open for merge.

## Prompt counter

```
GET /api/registry/conflict-prompts
```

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
