# Roadmap

The Roadmap shows dated work toward company goals. A roadmap arrives as loaded
data. One state function (`src/mira/registry/roadmap_state.py`) feeds every
view, count, verdict and list.

## Words

Initiative and sub initiative are working names on screen and in the tool text. Keys,
routes, tables and the file format call both levels `initiative`, and so does the rest of
this page where it means either level.

| Word | Meaning |
|---|---|
| Initiative | The top level of the tree. Its owner is called the sponsor. |
| Sub initiative | Work below an initiative: an owner, a goal and perhaps a measure. |
| Checkpoint | A step with a date, inside a sub initiative, or an initiative that has none. |
| Deliverable | Something that must work before a milestone is met. |
| Milestone | A dated point for a whole process, sometimes with a decision. |
| Leader | The one person per roadmap who approves new systems. |
| Item | A checkpoint or a deliverable, in the API and the tables. |
| Owner side | An item's owner (or, when the item has none, the owner of the entry that holds it), then the sponsor of its initiative, then the roadmap's leader. |

## States

| State | Rule |
|---|---|
| To come | None of the states below. |
| Briefed | The brief is approved. |
| Building | Briefed, work packet parts 1 to 5 are Ready, and linked work is under way (below). |
| Shipped | It has a shipped time. |
| In use | Shipped, the user test passed, and a proof that meets its level is 30 days old or less. See [Proof and values](#proof-and-values). |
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
  initiatives, with sub initiatives grouped under theirs, and the fleets.
- **Initiatives:** filters, sorting, a side panel and one page per initiative.
- **Milestones:** each milestone's journey, deliverables, decision and what it
  needs.
- **Work packet:** the eight parts of one item, its next action and its history.
  "Open work packet" in an item's side panel leads here.
- **Calendar:** two weeks, month, quarter and year, counted from today. A day
  opens a panel with everything dated on it.
- **Graph:** deliverables in columns by milestone, the needs between them and the
  path that decides a date.
- **Team and fleets:** each person's initiatives, boxes, live sessions and what
  shipped this week, the items with no owner, and a section per person. A session
  names an item only through its ticket; otherwise it reads `No agent work
  linked`.

The timeline's history comes from the daily snapshots, so it starts with the
first one.

The pages change nothing. Each action on them is a prepared chat message to copy
into an agent chat; the agent then uses the tools below.

## Child tickets

A ticket filed under an item's ticket counts on that item, at every depth. The
parent is the ticket mirror's parent link or a `parent_of` link. A child with its
own link to an item (the load file, a session, or a `Roadmap-Item:` line in its
body) counts only there, and its children follow it. An inherited
ticket counts like a linked one: in progress or in review it is work under way,
and a live session on it is an agent on the item. No state and no definition of
done changes.

The work packet lists the linked tickets, then the inherited ones, newest first,
each with the parent it comes through (not named when you may not see it). It
counts done and open tickets among those you may see. Canceled and duplicate
tickets are in neither count.

An inherited ticket created after the item's ticket was linked is marked **Added
later**. Nothing is marked under a link made before the link time was recorded,
or for an imported ticket with no source creation time.

## Changing a roadmap

Changes are made only through agent tools. There are no edit forms that save and
no write routes for them. Proof and measured values are sent in: see
[Proof and values](#proof-and-values).

| Tool | Does |
|---|---|
| `get_roadmap` | Lists roadmaps, or one roadmap's needs, initiatives and milestones with their versions. |
| `get_roadmap_decision_contexts` | For a list of tickets: the roadmap layers above each one's item, and what waits on it. At most 100 tickets in one call. |
| `get_roadmap_milestone` | One milestone, with its version and history. |
| `get_work_packet` | One item's eight parts, with versions and history. |
| `set_roadmap_owner` | Assigns or clears an owner or sponsor. |
| `move_roadmap_date` | Moves an item or milestone date. |
| `edit_work_packet` | Writes part 1, 2, 3, 4, 5 or 7. Parts 6 and 8 are read only. |
| `review_work_brief` | Approves requirements or agent setup; approves or sends back a brief. |
| `review_new_system` | Approves a proposed new system or screen location, or names an existing one. |
| `record_user_test` | Records pass or fail for a shipped item. |
| `record_milestone_decision` | Records the answer to a milestone's question. |
| `set_roadmap_measure` | Sets the measure and target of a sub initiative, or of an initiative that has none. |

### Who may change what

Only a token of kind `agent` can change a roadmap; any other is refused. Reads
are open as before. A gateway that wraps these tools must sign Roadmap writes as
`kind=agent` with the `owner` and `session` claims.

A change is made for the person in the agent token's verified `owner` claim.
That email address must be the `id` of one of the roadmap's people, ignoring
case, so a roadmap that agents change uses email addresses as ids. The token
must also name an agent session. A name passed as an argument grants nothing,
and neither does being a dashboard admin.

| Change | Who |
|---|---|
| Owner of an item or of a sub initiative | The leader, or the sponsor of the top-level initiative that contains the item or sub initiative. |
| Sponsor of an initiative | The leader. |
| Item date | Owner side. A reason is required. |
| Milestone date | The leader. A reason is required. |
| Packet parts 1 to 5, not yet approved | Any person of the roadmap. |
| Packet parts 1 to 5, once approved | Owner side. |
| Naming the tester and script (part 7) | Owner side. |
| Proposing a new system or screen location | Any person of the roadmap. |
| Approving or refusing that proposal | The leader only. |
| Approving requirements, setup or a brief; sending a brief back | Owner side. |
| User test result | The tester named in part 7, or the owner side. |
| Milestone decision result | The decision's owner, or the leader. |
| Measure and target | The initiative's owner, its sponsor or the leader. |

### Rules of a change

- It names the version it read. A stale version is refused.
- Text that holds `[hidden]` is refused: saving it would lose the real text.
- A `decision_id` must be a decision the caller can read.
- Editing approved content clears its approval.
- Part 1 counts as approved once the brief is. Editing it leaves the brief
  approved.
- A user test result keeps the tester part 7 names. When someone else records
  it, the packet shows who.
- Empty requirements, setup or a brief cannot be approved.
- Recording a milestone decision result answers the current question. A result
  a load set aside for an earlier question stays set aside.
- A brief that proposes a new system waits for the leader. Once approved, it
  waits for approval as a brief. A proposal that waits can only be dropped by the
  leader.
- A brief that was sent back shows "No brief yet" with the note, until it is
  edited.
- Approving records the person the agent acts for. The tools tell an agent to
  approve only when that person said so; the server cannot check that.
- Each change writes one `roadmap_events` row: the person, the agent, the session
  id, that it came through an agent, the reason, the decision id and the values
  before and after. The work packet page shows an item's rows.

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
- An item, initiative or milestone changed by a tool has history, so it is kept.
- A measure name, unit, start, target or source set by a tool stays until the
  file's own measure changes, or the file leaves the initiative unable to hold
  one.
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
              "starts_on": "2031-02-03", "leader": "sam@example.com",
              "brands": ["North", "South"]},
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
| `/{key}/decisions/{ticket}/context` | The layers above a decision's ticket, and what waits on that work. Empty when no item counts the ticket. |
| `/{key}/decision-contexts?ticket=&ticket=` | The same for up to 100 tickets in one read, keyed by ticket. More are refused with status 400. |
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
3. the child tickets of those, as under [Child tickets](#child-tickets);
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
It is stamped when a fact arrives. A session's report never waits for another
roadmap write: it is put by and linked by the next one, at the latest the hourly
job. A link made by editing a ticket is picked up
by the next hourly job.

A pull request counts only once the webhook has shown it is from this repository,
so a repository needs the GitHub App. A merge report links a session only when
its `pr` names that pull request; a session with no `repo` must give the full URL.

`KORY_SOURCE_ROADMAP_SIGNALS=off` turns these signals off: status follows tickets
only. Facts are still recorded and count when it is on again.

Sessions and pull requests of a switched-off repository are not counted, but an
unreleased pull request there still holds Shipped back.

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

## Proof and values

Proof that staff use an item, and the values of a measure, are sent in. A person
or a feed sends them; nothing reads them from another system yet.

| Tool on `/mcp` | Route | Each record |
|---|---|---|
| `record_roadmap_proof` | `POST /api/registry/roadmap-proof` | `item`, `brand`, `week` (its Monday), `count`, `source` |
| `record_roadmap_value` | `POST /api/registry/roadmap-values` | `initiative`, `value`, `at` (ISO-8601 with offset), `source` |

`batch` is the sender's name for one call, at most 200 characters. A retry with
the same name is not applied again, so it cannot undo a later correction. The
name cannot be reused for other records.

Both take the same body. A route takes a bearer token from
`POST /api/registry/token`.

```json
{"roadmap": "library", "repo": "example/repository",
 "batch": "usage-2031-05-12-1",
 "records": [{"item": "dl-shelf", "brand": "North", "week": "2031-05-12",
              "count": 14, "source": "usage log"}]}
```

A call holds up to 500 records. It is stored whole or not at all, and the answer
counts the records `stored`, `unchanged` and `ignored`.

### Who may send

Any token whose `repos` claim covers the `repo` the call names, as for a release
report. A roadmap record names no repository, so such a token can send to every
roadmap. No agent session and no person of the roadmap is needed. A dashboard
sign-in and a token without `repos` cannot send. The rule is `check_sender` in
`roadmap_feed.py`. Each record stores the sender and the key's `owner`, and each
call writes one history row for each item or initiative it changed.

### Proof

- The level is in part 3 of the work packet: `proof_brands` brands must each
  reach `proof_uses` uses in one week. Set both or neither. Changing them clears
  the brief's approval. Without a level, records are stored and none counts.
- A rule such as "5 days in a row" is entered as 5 uses in a week by one brand.
  The order of the days is not checked.
- A roadmap file may list `roadmap.brands`. An unknown brand is then refused, and
  the pages show the total. Without a list any brand is accepted.
- There is one record for each item, brand, week and source. A new count replaces
  the old one, and 0 takes it back. Sources are not added: the highest count of a
  brand in a week is used.
- Whether a week passes is worked out on read, so it follows the current level.
  Its proof is dated the day the last record that reached the level arrived, and
  never later than the week's Sunday.
- Proof older than 30 days falls back to Shipped.

### Measured values

- One value is kept for each calendar day in the roadmap's timezone: the one
  measured latest. An older one is `ignored`, and a different value or source
  at the same instant is refused.
- A load keeps a value sent this way.
- A value shows its age. Age does not change the Target verdict.

### Entering one by hand

The measure card and part 8 of the work packet have a small form. It prepares a
chat message to copy; the agent then calls the tool. The page saves nothing.
