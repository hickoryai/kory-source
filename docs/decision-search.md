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

The word index (`registry_search_words`) holds each decision's words once,
with where each appears: title, summary or body, plain title, plain summary.
A stem's matches are a range read on that index, not a scan of every
decision's text. SQL picks the 1,000 decisions in scope that match the most
stems in text the reader may read. The service then ranks them in Python from
their matching words, the same way on SQLite, Postgres and MySQL. Cursors work
as before. If the ranked results change between pages, restart the search.

Every write of a decision's text reindexes it in the same transaction. The
registry jobs check every minute for decisions the index does not have, or
has at an older `updated_at`, and index them in short batches. These are rows
copied by the table split, or written by an older release during a rolling
deploy. A registry with records uses the former text scan until that backfill
first completes. A new, empty registry uses the index from the start. Each
indexed search logs one `Decision word search` line with its step times.

Decision searches and reads by id use their own pooled read connections, not
the registry's shared connection, so a write, an import, a split pass or the
agent network never makes them wait. They are not counted against the heavy-call
slots that questions and context reads share.

Ranked decision searches: the service admits two per process. A request waits
up to 1.5 seconds for a slot within its five-second budget, then returns a busy
error if both slots are still occupied. Reads by id (`get_live_decisions` with
`ids`): four per process, a one-second wait for a slot, a three-second budget.
Postgres and MySQL statements have a three-second deadline. SQLite reads also
interrupt statements when the request budget expires. A timed-out read keeps
its slot until the reader exits so retries cannot build up behind a slow query.
Their replies are built on their own threads, not the shared pool.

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

`ticket` finds work that Linear mirrors and work held only in Kory Source. An
answer about a repository also has `guidance`; see
[working from the tools alone](mcp-standalone.md#working-from-the-tools-alone).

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

### Jev off and Jev on

`--jev replay` runs a second, labelled corpus twice through the same code: once
with Jev off and once with Jev on. It prints JSON.

| Input | What it holds |
|---|---|
| Keyword searches | Words an agent types when it knows the topic's vocabulary |
| Paraphrase searches | The same needs, sharing fewer than two stems with the governing decision |
| Negation searches | The answer turns on a word such as "not" or "never" |
| Proposals | Agent decisions that contradict a person's decision, and ones that do not |

The labels are written by hand from the decision text, never from a Jev answer.

| Measure | Meaning |
|---|---|
| `recall_at_5`, `recall_at_10` | Share of searches with the governing decision in the first 5 or 10 rows |
| `displacement` | Word matches that Jev's picks push out of the first 10 rows |
| `gold_in_pool` | How often the labelled decision is among the 24 records Jev reads |
| `missed_by_words_in_pool` | The same, for decisions the word match missed: the most Jev could add |
| `blank_share` | Share of those records Jev sees only as a neutral placeholder |
| `turns_ending_compatible` | Judged candidates that are not the labelled contradiction |
| `jev` | Calls, timeouts and answer times |

The label stands in for the judge, so no model turn is spent. The corpus holds
38 decisions by people. Pool coverage falls as that number grows, because the
pool stays at 24. Its blank share follows from the 6 unworded decisions in the
corpus and does not estimate a real registry's share.

Answers are saved in `tests/fixtures/jev_answers.json`, so replay and CI make no
network call. To record the missing ones, put a key in the environment:

    JEV_API_KEY=... uv run python scripts/measure_decision_search.py --jev live

Live mode sends only the synthetic corpus and never writes the key. Until the
answers are saved, the Jev-on numbers are left out. An answer slower than
production allows counts as a timeout; `--ignore-limits` shows the result
without that limit. A change to the corpus, the questions or the excerpt changes
the requests, so record again after one.

`tests/test_decision_read_budget.py` holds the budgets on a 20,000-decision
synthetic corpus: a 12-word search under one second, a ticket-filtered read
under half a second, and a read of ten ids under 0.2 seconds, including while
another thread holds a write transaction on the registry connection.
