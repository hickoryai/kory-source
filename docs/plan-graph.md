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

## What a reader sees

Tickets, decisions and every count of them pass the same reader check as the
Work, Map and Decisions pages. Retired tickets are not part of the graph. Item
states and initiative verdicts are the Roadmap's own.

## Shape

Empty fields are left out of rows. A job is named `map/job`, an item
`roadmap/item`, and a ticket by its key.

| Part | Fields |
|---|---|
| `tickets` | `key`, `title`, `state`, `parent`, `jobs`, `items`, `moved` (epoch seconds), `age` (days), `pr` (`url`, `state`) |
| `epics` | Tickets with children: `key`, `title`, `state`, `left_out` |
| `maps` | `key`, `name`, `processes` (`id`, `title`, `group`, `left_out`), `jobs` (`id`, `process`, `activity`, `title`, `decisions`, `left_out`) |
| `roadmaps` | `key`, `name`, `initiatives` (`key`, `name`, `parent`, `track`, `target`, `jobs`, `left_out`), `items` (`key`, `initiative`, `title`, `kind`, `state`, `word`, `late_days`, `date`, `milestone`, `jobs`, `left_out`) |
| `decisions` | Ticket key to the ids of its live decisions, newest first, for the tickets sent |

A job's `decisions` counts those of all its placed tickets, left out ones too.
Decisions are ids only: read their wording from the Decisions or Work routes.
A ticket with several pull requests shows one: open before merged before closed.

## Cost

`python -m scripts.bench_plan_graph` times the read on synthetic data.
