# The planning graph

`GET /api/registry/plan/graph` answers the whole graph behind the zoomable
planning views at once: tickets, epics, map processes and jobs, roadmap
initiatives and items, and each ticket's decisions. It is read only and needs a
signed-in dashboard account.

## Window

`window` is `30`, `90`, `365` (days) or `all`; the default is `90`. It applies
to finished (done or canceled) tickets only. One that last moved before the
window is not sent as a row. Every group counts the tickets it left out in
`left_out`: epics, processes, jobs, initiatives and roadmap items. The top-level
`left_out` gives the `total`, and those in `no_epic`, on `no_job` and on
`no_item`. A finished ticket with no known last move is sent.

A finished ticket with children is always sent under `epics`, with its parent,
jobs and items, however old it is. No `left_out` count includes it.

## A decision's link

With `decision=<id>` the answer also holds `linked`: that `decision` and the
`row` its link opens, by the row's identity, or empty. It is picked from every
ticket, so it can name a row the window leaves out.

A row that records the decision under its own id comes first, then one that
records it under its key in lower case. A key stands for its ticket as it does
for `decisions`: only when no stored work item has that id. Where the decision
names a ticket, only a row with that key is taken, and none when a retired item
of that key records it. The name alone is taken only when the reader can tell
which ticket every recording item is. A key can name two tickets: where only the
key, as a name or an alias, picks between them, `row` is empty.

## What a reader sees

Tickets, decisions and every count of them pass the same reader check as the
Work, Map and Decisions pages. Retired tickets are not part of the graph. Item
states and initiative verdicts are the Roadmap's own.

A decision belongs to a ticket when its `ticket` field names it, in any case, or
a `records` link from the ticket that is in force points at it.

A job's `decisions` count here can differ from the Map page's. The Map page
reads only the `ticket` field, as stored in upper case, so it misses a decision
that is only linked or whose key is in lower case. It also counts the decisions
of a retired ticket placed on the job, which this read does not.

## Shape

Empty fields are left out of rows. A job is named `map/job`, an item
`roadmap/item`, and a ticket by its key.

| Part | Fields |
|---|---|
| `tickets` | `key`, `id`, `title`, `state`, `parent`, `jobs`, `items`, `moved` (epoch seconds), `age` (days), `pr` (`url`, `state`) |
| `epics` | Tickets with children: `key`, `id`, `title`, `state`, `parent`, `jobs`, `items`, `left_out` |
| `maps` | `key`, `name`, `processes` (`id`, `title`, `group`, `left_out`), `jobs` (`id`, `process`, `activity`, `title`, `decisions`, `left_out`) |
| `roadmaps` | `key`, `name`, `initiatives` (`key`, `name`, `parent`, `track`, `target`, `jobs`, `left_out`), `items` (`key`, `initiative`, `title`, `kind`, `state`, `word`, `late_days`, `idle`, `unlinked`, `date`, `milestone`, `jobs`, `left_out`) |
| `decisions` | A row's `id`, else its `key`, to the ids of its live decisions, newest first, for the tickets and epics sent |
| `decision_rows` | A decision id to `plain_title`, `plain_title_written`, `author_kind`, `author`, `authority_tier`, `agent_attribution`, `created_at`, `source_created_at` |

An item is `idle` when it is not shipped, work is linked to it, none of its linked
tickets is open and nothing is under way (no live session and no open or unreleased
pull request). An item with nothing linked is `unlinked` and never `idle`. Both come
from the Roadmap's state function and count all linked work, as `state` does. A
pull request or session of a switched-off repository counts for neither.

Two work items can have the same ticket key. Their rows then also carry `id`, the
stored work id. So does a row whose key is the same text as such an id. A row is identified by `id` when it has one and by `key`
otherwise; `parent` and `decisions` use that identity.

A job's `decisions` counts those of all its placed tickets, left out ones too.
`decisions` holds ids. `decision_rows` holds what the zoom views' decision lists
show of each: the title the reader may read, and who decided it and when. Read the
rest of a decision's wording from the Decisions or Work routes.
A ticket with several pull requests shows one: open before merged before closed.

The answer is compressed with gzip for a client that accepts it.

## Cost

`python -m scripts.bench_plan_graph` times the read on synthetic data.
