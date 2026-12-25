# Roadmap

The Roadmap shows dated work toward company goals. A roadmap arrives as loaded
data. One state function (`src/mira/registry/roadmap_state.py`) feeds every
view, count, verdict and list.

## Words

| Word | Meaning |
|---|---|
| Company initiative | The top level of the tree. Its owner is called the sponsor. |
| Initiative | Work below a company initiative: an owner, a goal and perhaps a measure. |
| Checkpoint | A step with a date, inside an initiative. |
| Deliverable | Something that must work before a milestone is met. |
| Milestone | A dated point for a whole process, sometimes with a decision. |
| Leader | The one person per roadmap who approves new systems. |
| Item | A checkpoint or a deliverable, in the API and the tables. |

## States

| State | Rule |
|---|---|
| To come | None of the states below. |
| Briefed | The brief is approved. |
| Building | Briefed, work packet parts 1 to 5 are Ready, and linked work is under way (below). |
| Shipped | It has a shipped time. |
| In use | Shipped, the user test passed, and a proof that meets its level is 30 days old or less. |
| Met | In use, and the initiative's measure is at target. |

`Late` is a flag: past the current date and not yet Shipped.

## Verdicts

**Track** counts an initiative's checkpoints, or its deliverables when it has no
checkpoint.

- `Off track`: one is late by more than 14 days, or the next milestone's
  forecast is after its date.
- `Behind`: one is late by 14 days or less, or one has been shipped and unused
  for more than 14 days.
- `Not started`: nothing is due and nothing is building or further.
- `On track`: otherwise. An item due today that has not shipped is not late yet,
  and the fact says it is due today.

**Target** compares the measure with a straight line from its start value on
`starts_on` to its target on `ends_on`.

- `No measure`: none is defined, or no value is recorded.
- `Not started`: before `starts_on`.
- `Target met`: the value reached the target.
- `Below target`: the progress from start to target is under 90% of the
  progress expected today.
- `On target`: otherwise.

A parent shows its worst child and names it. Items a parent holds itself count
too. A milestone does the same over its deliverables.

**Forecast** of an item: its shipped day; when late, 14 days from today; else its
date. It is 7 days after any needed item that slips. A milestone, and each
initiative's effect on it, takes the latest forecast of its deliverables.

**Date conflict**: an item is due before something it needs and neither shipped.
The load file can also carry a written conflict.

## Views

The Roadmap page has one tab per loaded roadmap. It shows real time only.

- **Overview:** Today (everyone or one person), four answers, the timeline, the
  initiatives grouped by company initiative, and the fleets.
- **Initiatives:** filters, sorting, a side panel and one page per initiative.
- **Milestones, Calendar, Graph, Team and fleets:** placeholders for now.

The timeline's history comes from the daily snapshots, so it starts with the
first one. The work packet page and the actions that change a roadmap are not
built yet.

## Loading

    python -m mira.registry.roadmap_import FILE [FILE...] [--dry-run]

- It needs an import operator approved by the corpus policy, named in
  `REGISTRY_IMPORT_OPERATOR`, like the other registry commands.
- All files load in one transaction. A refused file loads nothing. One load
  runs at a time.
- `--dry-run` does the whole load and rolls it back. It applies no migration and
  is refused until the Roadmap tables exist.
- A second load of the same `roadmap.key` updates by key.
- A load never writes or clears shipped times, briefs, proofs, user tests or
  work packet content.
- A load changes only its own measure values, conflict notes and links. One that
  something else wrote stays and is counted as `kept`.
- A date or an owner changes only when the file's own value changed, so a later
  change made elsewhere stays. The same holds for a `proposed` mark cleared in
  place. A stored decision result answers the question it was recorded for: when
  the file changes the question, the result is set aside, and it comes back if
  the file brings that question back. One result is set aside at a time. Each
  changed item or milestone date and each changed item or initiative owner is
  kept in history.
- A row that the file no longer lists is removed. A row with history is kept and
  named in `kept_items`, `kept_initiatives` or `kept_milestones`. A kept row
  is off the plan: no view or verdict counts it until a file lists it again.
  A measure value the file stops listing is removed too, so keep every value
  the file should still count. A kept item loses the conflict note the file
  made.
- `removed_needs` names each item of another roadmap that needed a removed item.
- `work_not_found` and `map_jobs_not_found` name links whose other end is not in
  the registry yet. The links are stored and apply when it arrives.

Roadmap files hold an organization's own names and dates. Keep them outside this
repository and the image.

## File format `kory-roadmap/1`

Dates are `YYYY-MM-DD`. Keys are letters, digits, `.`, `:`, `-` or `_`. People
are dashboard usernames.

```json
{
  "format": "kory-roadmap/1",
  "roadmap": {"key": "library", "name": "River Libraries", "timezone": "Pacific/Auckland",
              "starts_on": "2031-02-03", "leader": "sam@example.com"},
  "people": [{"id": "pat@example.com", "name": "Pat"}, {"id": "sam@example.com", "name": "Sam"}],
  "initiatives": [{
    "key": "lending", "name": "Easy borrowing", "goal": "Readers borrow without waiting",
    "owner": "pat@example.com",
    "initiatives": [{
      "key": "desk", "name": "Quick front desk", "goal": "Nobody queues at a desk",
      "owner": "pat@example.com", "starts_on": "2031-02-03", "ends_on": "2032-01-30",
      "measure": {"name": "Visits without a queue", "unit": "%", "start": 0, "target": 100,
                  "source": "Door tally", "values": [{"on": "2031-04-04", "value": 40}]},
      "map_jobs": [{"map": "library", "job": "j1"}],
      "items": [
        {"key": "cp-cards", "kind": "checkpoint", "title": "Cards printed", "date": "2031-02-14",
         "proposed": false, "work": ["LIB-1"]},
        {"key": "dl-shelf", "kind": "deliverable", "title": "Shared shelf list",
         "date": "2031-05-16", "milestone": "M1", "exit": "Every branch sees one list.",
         "needs": [{"item": "other-roadmap/dl-card", "result": "reader number"}]}
      ]
    }]
  }],
  "milestones": [{
    "key": "M1", "name": "Borrow at any branch",
    "summary": "A book taken from one branch goes back at another.",
    "date": "2031-05-16", "proposed": false,
    "decision": {"question": "Keep the paper slips?", "owner": "pat@example.com"},
    "journey": [{"title": "A book is found", "items": ["dl-shelf"]}]
  }],
  "conflicts": [{"item": "dl-shelf", "text": "the scanners arrive later", "until": "2031-08-22"}]
}
```

`leader` is one of the `people`. A proposed new system goes to this person.

An initiative holds either initiatives or items. Only one without initiatives has
a measure. `needs` names an item of the same roadmap, or `roadmap/item`. That
other roadmap must be loaded already or be in the same run.

## Read API

All routes are `GET` under `/api/registry/roadmaps` and need a signed-in
dashboard user. Every such user sees the whole roadmap and the same states.
Ticket keys and titles and decision ids follow the corpus rules, also inside
stored packet text and on sessions. Workstations and
sessions are those the Agents page shows.

| Route | Returns |
|---|---|
| `` | The roadmaps. |
| `/{key}/today?person=&since=yesterday\|friday` | Needs you, changes, next 7 days. |
| `/{key}/overview?person=` | The four answers, Needs you, changes, timeline, table, fleets. With `person`, only what they own, except Needs you. |
| `/{key}/initiatives?filter=all\|needs\|behind\|below\|no_owner&person=` | The grouped table. |
| `/{key}/initiatives/{initiative}` | One initiative's page. |
| `/{key}/milestones` | Milestones. |
| `/{key}/milestones/{milestone}` | Journey, deliverables, critical path. |
| `/{key}/items/{item}/packet` | The eight work packet parts. |
| `/{key}/calendar?start=&end=` | Items and milestones in a range. |
| `/{key}/graph?milestone=` | Deliverables, needs, critical path. |
| `/{key}/team` | People, their initiatives, workstations and sessions. |
| `/{key}/people/{person}` | One person's section. |

## Snapshots

The hourly registry job writes one row per day and per week for each roadmap.
"Changed since" compares today's facts with the last daily row on or before the
asked day. Before the first such row, `changes.available` is `false`.

## Signals from agent work

An item is named `roadmap-key/item-key`. Its work is:

1. the tickets in the load file's `work` list;
2. any ticket whose body has a line `Roadmap-Item: roadmap-key/item-key`;
3. the child work of those (`link_work` `parent_of`, or the Linear parent);
4. the ticket of a session that registered with that `roadmap_item`. This link
   stays after the session ends, and a load keeps it.

Its pull requests are those whose head branch holds one of those ticket keys,
whose body has the `Roadmap-Item:` line, or that a session naming the item
reported in `pr`. One that neither has reported yet is not counted. They arrive from the GitHub App webhook and from
`observe-merge`. A pull request from a fork is ignored by the webhook. Pull
requests that closed before this release are not read.

**Under way** is any of: linked work in progress or in review, a live session on
the item, a linked pull request that is open, or one merged and not yet released.

**Shipped** needs at least one linked pull request, and every linked pull request
that was not closed unmerged merged and reported released. A ticket's state is
not a condition. The shipped time is the last release time. It is written once
and not cleared, so with several pull requests an item ships when all that are
linked so far are released. The rule is `released_at` in `roadmap_state.py`.

These signals never record a user test, a proof or a measured value, so they
never set In use or Met.

### Reporting a release

    POST /api/registry/observe-deploy
    Authorization: Bearer <token from POST /api/registry/token>

    {"repo": "example/library",
     "commit_shas": ["<full 40 or 64 hex SHA>"],
     "deployed_at": "2031-05-16T10:00:00Z"}

Call it when a production release is live. `commit_shas` lists the commits in
the release, 1 to 1000 per request. A pull request is released when its merge
commit is listed, so a merge reported with a short `merge_sha` never matches.
The sign-in rule is that of `observe-merge`: a token whose `repos` claim covers
`repo`. `deployed_at` must be a time that has passed. **Whoever holds an agent API key for a repository can report a release
of it.** A repeated report changes nothing. The answer is
`{"commits": n, "pull_requests": n, "shipped_items": n}`: what was new.

## Facts that nothing writes yet

Briefs, proofs, user tests and work packet content have tables and are read by
the state function. No route or tool writes them in this release, so until one
does no item reads Briefed, Building, In use or Met.
