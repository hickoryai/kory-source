# Decision search over MCP: short ranked results, full records on request

Agents search decisions before they ask a person anything, so a search has to
be cheap. `search_decisions`, `get_live_decisions`, `get_context` and
`ask_source_question` answer with short results by default and give the
whole record only when asked.

## Short rows

Each decision in a search is one short row:

| Field | Meaning |
|---|---|
| `id` | The decision id. Receipts and follow-up reads use it. |
| `title` | The plain title, else the title (at most 100 characters). |
| `summary` | The plain summary, else the summary (at most 160 characters). Empty when it repeats the title. |
| `who` | `{kind, name}`. `kind` is `person` only for a human author at the `explicit_human` tier, the same rule as the dashboard's who filter; otherwise `agent` or `unknown`. |
| `date` | When it was decided (`YYYY-MM-DD`). |
| `status` | `recorded`, `superseded`, and so on. |
| `ticket` | The ticket the decision names, if any. |
| `url` | The decision's page: `MIRA_DASHBOARD_URL` + `/decisions/<id>`. Copy it as is. Left out when `MIRA_DASHBOARD_URL` is unset. |
| `replaced_by` | Ids of the visible records that replace it. Only on records that are no longer live. |

A row is about 80 to 90 tokens. The default page is 5 rows (`limit` up to
200). Rows carry only text the reader may read (see
[decision-wording.md](decision-wording.md)).

`get_live_decisions` groups a search page: each group is
`{count, representative, members}`, where `representative` is a short row
and each member is `{id, status, url}`. `history` lists short rows.

## Full records

- `detail: "full"` on `search_decisions`, `get_live_decisions`,
  `get_context` or `ask_source_question` returns whole records.
- `get_live_decisions` with `ids` always returns whole records.

Full records do not repeat text either: a plain title or summary equal to
the title or summary is left out, and a `wording.text` equal to the body,
summary or title is replaced by `same_as` naming that field.

## Ranking

A word search ranks by relevance:

1. Common English words are dropped from the query. Negations such as
   "never" and "not" are kept.
2. Each remaining word becomes a stem ("imports" becomes "import"), and a stem
   matches a word of the record that starts with it, never the inside of a
   word. "ask" matches "asked" but not "task".
3. Rarer words weigh more, and a word in the title weighs twice as much.
4. A record needs two matched words, every word of a one-word query, or one
   rare word. A single common word does not make the list.
5. At an equal score a person's record ranks first, then higher confidence,
   then newer.

SQL picks up to 1,000 candidates that contain any stem, and the service ranks
them in Python, the same way on SQLite, Postgres and MySQL. Cursors work as
before. If the ranked results change between pages, restart the search.

Ranked decision searches use separate read connections. The service admits
two per process. A request waits up to 1.5 seconds for a slot within its
five-second budget, then returns a busy error if both slots are still occupied.
Postgres and MySQL statements have
a three-second deadline. SQLite searches also interrupt statements when the
request budget expires. A timed-out search keeps its slot until the reader
exits so retries cannot build up behind a slow query.

## Filters

- `tickets: ["ENG-12", "ENG-10"]` matches records that name one of the
  tickets, or that the ticket's work item records. Pass a ticket and its
  parent epic together to read both.
- `session: "<id>"` matches records from that session.

Both filter decision searches only. A `work: true` search refuses them.

## `get_context` for a ticket

Decisions are short rows. Children, dependencies and documents are
`{id, title, status}` (documents: `{id, kind, title, source_url}`). Only the
newest 20 comments come back, each at most 500 characters, with
`comments_total` and `comments_has_more`. `detail: "full"` returns
everything, subject to the answer size limit.

## `ask_source_question`

The default answer is short:

- `answer`: the narrative's sentences;
- `findings` (pull request questions): `{decision, verdict, reasons}`, where
  `decision` is `{id, title, url, quote, source_url}` with one quote, and at
  most 2 reasons;
- `decisions` (path or symbol history): the same fields plus `status`.

Both lists stop at 20 and report the total. `detail: "full"` returns the
graph, every citation and every receipt. A free-text question with no
repository or pull request still answers `needs_context`, and adds
`matches`: the 5 best short rows for the question's words.

## Measuring

`scripts/measure_decision_search.py` runs a fixed query set over a synthetic
corpus and prints the reply bytes, an estimate of the tokens (bytes / 4) and
the owner decision's rank. `--src` points it at another checkout to measure
code before a change.
