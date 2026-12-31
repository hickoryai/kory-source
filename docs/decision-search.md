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

## Intent

`search_decisions` and `get_live_decisions` accept an optional `intent`: one
sentence, up to 2,000 characters, on what the caller is about to do and why.
When [Jev screening](../FORK.md#optional-jev-decision-screening) is on, a
first-page search with a `query` is screened against the intent instead of
the query. Only the first 2,000 characters are sent. Word ranking, filters and
cursors never read it. With Jev off it is accepted and ignored.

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
decision's text. One read of the word index alone counts every match. That is
exact for a decision that hides nothing from the reader, and at least the true
count for any other. So the search walks the matches in that order, counts each
one again in the words the reader may read, and stops when no later one can
still be among the best 1,000. On Postgres, when the scope holds at least half
of the indexed decisions, the matches are counted per decision first, and only
the decisions that match as many stems as the last one needed are looked up. A
topic of 20 words matches most decisions, and looking each one up took longer
than counting its words. A narrower scope is applied before the counting, and so
is every scope on SQLite and MySQL, where that is faster. Both ways give the
same results in the same order. On Postgres a search connection may use 16 MB
for each sort or grouping (`work_mem`), or the server's own setting if that is
larger, so that these counts stay out of temporary files. The service then ranks
the best in Python from their matching words, the same way on SQLite, Postgres
and MySQL. Cursors work as before. If the ranked results change between pages,
restart the search.

On Postgres that first count of a wide scope normally runs in the server's own
memory; see [Matching in memory](#matching-in-memory).

Every write of a decision's text reindexes it in the same transaction. The
registry jobs check every minute for decisions the index does not have, or
has at an older `updated_at`, and index them in short batches. These are rows
copied by the table split, or written by an older release during a rolling
deploy. A registry with records uses the former text scan until that backfill
first completes. A new, empty registry uses the index from the start. Each
indexed search logs one `Decision word search` line with its step times.

Before matching, a search counts the decisions in its scope and how many of them
have wording the reader may not read. It also has to know whether any index row is
stale. `registry_decisions.search_indexed_at` holds the `updated_at` that the index
rows were made from. A small index holds only the rows where the two differ, so one
lookup shows that nothing is stale, and the counts then come from a second index
without reading the table. If any row may be stale, the search joins every decision
in scope to its index row instead. It also does so while any decision has a
repository, source id and other scope fields of more than 600 characters together,
because PostgreSQL limits the size of an index row. Both ways give the same numbers, read in the
search's own snapshot, and nothing is remembered between searches. The log line has
`joined=1` when the join ran and `joined=0` when it did not. MySQL always joins.

After the upgrade that adds the column (migration 046), the registry jobs fill it in
batches of 500 that skip rows a save holds, one server at a time. Then they vacuum
the table once and record that the fill is done. Searches join until then. The fill
writes every decision's row, which discards the answers of the next section, so each
server prepares those again when it sees that record.

Decision searches and reads by id use their own pooled read connections, not
the registry's shared connection, so a write, an import, a split pass or the
agent network never makes them wait. They are not counted against the heavy-call
slots that questions and context reads share.

A server keeps up to fourteen of these connections open between searches
(`SEARCH_READER_POOL_SIZE`): enough for six searches at once and their eight
[side reads](#side-reads). Ranked searches and reads by id share these fourteen. Pooled reads
without a search deadline keep up to four of their own (`READER_POOL_SIZE`) and never take
the place of one of the fourteen. A read that finds none open has to connect first. On a remote database
each one took about 80 ms at the median, and one in ten took half a second. So a server
can hold eighteen idle read connections in all.

Ranked decision searches: the service admits three `search_decisions` and three
`get_live_decisions` per process. Each kind has its own slots, so a burst of
`get_live_decisions` from agents and reviews never holds up the search that runs
beside a save. The matches of a source question use the `search_decisions` slots.
A request waits
up to 1.5 seconds for a slot within its five-second budget, then returns a busy
error if all slots of its kind are still occupied. Reads by id (`get_live_decisions` with
`ids`): four per process, a one-second wait for a slot, a three-second budget.
Postgres and MySQL statements have a three-second deadline. SQLite reads also
interrupt statements when the request budget expires. A timed-out read keeps
its slot until the reader exits so retries cannot build up behind a slow query.
Their replies are built on their own threads, not the shared pool.

### Side reads

A wide search checks its 1,000 best matches with statements that do not need each other's
rows: the words that matched, and whether each kept answer about hidden words is still
current. On PostgreSQL it runs them at the same time (`mira.registry.side_reads`): it hands
both halves of the check to other pooled read connections, and reads the words itself. When
those come from the database and not from [memory](#matching-in-memory), it hands over the
second half of them as well. A decision with no kept answer needs its texts too. When at
least 200 have none, as on a server that has just started, one more side read gets those
texts at the same time. All of them see the search's
own snapshot, so the results are the same as from one connection. A server opens at
most eight more connections for this: four that `search_decisions` searches share, and
four for `get_live_decisions`. A read
that finds no free thread runs on the search's own connection, and so does one whose
connection failed, or every read if the database user may not share a snapshot. A side
read of matched words also fails at once if a `TRUNCATE` or schema change is waiting for
the search to release those tables: to wait behind it would hold up the search until its
time limit. The search
waits for a side read no longer than its own time limit, and cancels those that have not
started when it ends. In the log line `words` and `stamps` are the
time their statements took, on any connection.

Hidden words push some of the 1,000 best matches out, and the search then has to check later
ones. So on PostgreSQL it checks 300 more than it needs at once (`_SPARE`). That covers
most searches. Without it they went back for a few at a time, and each round read stamps
again with nothing beside it. The results and their order are the same.

A stamp also covers the attributions that say whose words a source holds. An import adds an
attribution to its source for each decision it finds there, so one source can have
thousands, and one or two of them name its author. A server builds an index of only those
in the background after it starts (`registry_attributions_author` in
`mira.registry.live_indexes`, PostgreSQL only). Without it a stamp reads every attribution of
each source. The stamps are the same.

The scope leaves out records of repositories that an administrator disabled. One test
clears every record of other repositories, however many are disabled.

### Matching in memory

Counting the matches of a topic of 20 words reads most of the word index. On Postgres
13 or later each server keeps a compact copy of that index, one bit or one number per
word and decision, and counts there (`mira.registry.search_postings`, migration 049).
Only the count moves: the database still applies the scope, access and order, so the
results, their order and the totals are the same.

A copy is one snapshot of the index. Triggers on `registry_search_words` record the
decisions that each later transaction changes, in `registry_search_changes`. A search
reads the changes its own snapshot shows, leaves those decisions out of the copy and
counts them from the index rows. For that it reads all their words, 64 decisions at a time,
and looks for the query words itself. From 128 changed decisions on, half of them are a
[side read](#side-reads). A search gets at most 16 million characters of these words, or 8
million in each half. For the decisions after that, and for one with more than 5,000
different words, the database looks for each query word instead. In each half the database
can collect the words of one more batch, under 15 MiB, that it does not send. The search uses the database's count instead whenever
the copy might not be exact, and says why in the log line:

| `matcher=` | `reason=` | Meaning |
|---|---|---|
| `memory` | `exact` | Counted in memory. |
| `memory` | `widening` | The same, then a second read in the database, because the scope or hidden words took too many of the best. |
| `sql` | `scope` | The scope is narrow, or the server is SQLite or MySQL. |
| `sql` | `backend` | This process keeps no copy. |
| `sql` | `loading` | The first copy is not built yet. |
| `sql` | `disabled` | The switch below is off. |
| `sql` | `memory_limit` | There is too little memory, or the copy would be over 192 MiB. |
| `sql` | `snapshot` | The search began before the copy was published. |
| `sql` | `overflow` | 1,024 decisions or more changed since the copy. |
| `sql` | `pruned` | A change the copy may need was deleted. No new copy is built while it would be refused for the same reason. |
| `sql` | `ties` | More than 50,000 decisions match equally well. |
| `sql` | `tracking` | The index was truncated or a trigger was missing or switched off. |
| `sql` | `untracked` | No copy was built, because a trigger is missing or switched off (tried again every 5 minutes), or because the database has no change log. |
| `sql` | `sort_order` | The database's sort order is not supported (see below). Not tried again until the server restarts. |
| `sql` | `words`, `error` | A query word the index cannot hold, or a read or a build that failed. |

The copy also gives the matching words of the 1,000 best matches. In the database that
takes one index lookup for each decision and query word. The ranking also needs to know
which words are in a title, which the copy does not hold, so the search reads the titles
with the rest of the row. Where the reader may read only the plain texts, it reads those and
keeps only their words. Decisions that changed since the copy, and every search that does
not count in memory, still read their words from the index rows, 500 decisions at a time.
If more than 500 of the best matches changed, the rest are a [side read](#side-reads).
A search also reads the index rows when its query words start so many others that going
through them would hold up the server's other requests, such as several words of one
letter. The words are the same.

A separate process with low priority and one connection builds the copy into a file that
the server only maps, so no request waits for a build. It works for 5 ms, then sleeps for
5 ms, and may use 768 MiB. A server builds no copy, and drops the one it has, when its
container uses 6 GiB or 75% of its limit, whichever is lower. After an overflow a new copy
is built once the index has been quiet for 30 seconds, or after 5 minutes of writes that
do not stop. An import in bulk can so keep searches on the database's count for a while.

The registry jobs delete changes older than a day. The database needs a sort order in
which a range of words is the words with one prefix: `C`, `POSIX` or English from the
operating system's library. With any other, the copy is not built.

To count in the database again without a release, run this on the registry's database.
Setting it to 1 turns the copy on again. Only 0 turns it off: without the row it is on.

```sql
INSERT INTO registry_split_state (name, value) VALUES ('search_memory_enabled', 0)
ON CONFLICT (name) DO UPDATE SET value = excluded.value;
```

A release before migration 049 does not start on a database that has it, as with every
migration. On Postgres 12 the migration leaves the copy out, also after a later upgrade of
the server: searches count in the database there. After a dump is restored into a new server, whose transaction numbers start
again, empty `registry_search_changes` and set `pruned` to `'0'` in
`registry_search_memory`. Until then searches count in the database.

### What a save reads beside a search

A save ranks the live decisions that people made by the words they share with it: once
for its [area check](decision-challenges.md) and once for its conflict check. With a seat
judge and Jev on, the save skips the second one, because the background recheck does it
anyway. On PostgreSQL the ranking counts the shared words inside
each of those decisions, in one process. Up to 25 different words are looked up one by one
(`_LOOKED_UP_WORDS`). For a longer text all words of each decision are read once. JIT
compilation is off for this ranking alone. Its cost grows with the number of decisions that
people made, not with the size of the word index, so it leaves the processor to the search
that runs with the save. SQLite and MySQL join the rows of the matching words instead. All
of them find the same decisions, in the same order.

### Words a reader may not see

A bot's text can quote or copy a person's words, and other readers see
`[their exact words are hidden]` there (see
[decision-wording.md](decision-wording.md)). Those words never change another
reader's matches, their order, the count or whether there are more pages. The
marker's own words do not match either. The person who typed the words still
finds copies of them.

Most decisions hide nothing, and a quick test clears those. The rest go through
the same hiding code as every answer. What it leaves is kept in memory
(`mira.registry.readable_words`): one answer for all readers who typed none of
the words in the decision, and one apart for a reader who did. An answer holds
only words its readers may read. It is used again only while the record and its
linked texts are unchanged, and only if no private wording that changed since
shares six words in a row with the record. Every search first brings the private
wording up to date from the database, whichever server instance wrote it.

A server that starts prepares these answers in the background, for up to 300,000
decisions (`KEPT_SHARED`), newest first, on its own thread and for at most about
half of one core. It rests only when its own processor time asks for that. Time spent
waiting for the database does not count. It also stops while a `search_decisions` call runs,
because both need the interpreter and every statement of the search then waits for it. It
stops for at most two seconds in each batch of 500 decisions (`_GIVE_WAY_SECONDS`), so it
ends however many searches run. It does not stop for `get_live_decisions`, which agents and
reviews send all the time. Where a decision holds a person's words, it also
prepares the answer for that person's agents, as long as there is room among the 20,000
such answers it keeps (`KEPT_OWN`). Until it finishes, a search prepares the ones it needs and is
slower.

Each read first runs a quick check of whether the index of private wording is current
(`mira.registry.wording`):

- **SQLite and MySQL** compare the number of private rows, their newest write time and the
  total length of their texts, typists and kinds. SQLite counts characters and MySQL counts
  bytes. The quick check misses an edit that leaves all three values unchanged.
- **PostgreSQL** would unpack every text to count its characters, so it compares the number
  of rows, the newest write time and the stored versions of the rows. Every write to a row
  makes a new version, so every edit is noticed.

When the check notices a change, the read compares each private row with what the index
holds: who typed it, its kind, its write time and the length of each text (characters on
SQLite and PostgreSQL, bytes on MySQL). It reads again only the rows that differ. A save
normally sets a new write time, so the next read finds it. An edit that keeps all of these
is missed on every database, also on PostgreSQL, where the check noticed the write. It waits
for the next full read, which compares the texts themselves.

No timer starts a full read. The first read that finds the index 5 minutes old or older
(`_INDEX_TTL`) does the full read before it answers, so that read already sees the edit.
Reads that arrive meanwhile wait for it or do their own. While
the index is at least 4 minutes old (`_INDEX_REFRESH`) but not yet 5, a read on the
registry's shared connection starts the full read in the background and answers without
waiting for it. Searches use other connections and do not start it early.

A server keeps at most `KEPT_SHARED` shared answers, the most recently used. On PostgreSQL a
search uses a current shared answer without reading the decision's texts. It reads them
when that answer is missing or has to be checked again. A reader who typed words in the
decision also needs an answer of their own, so the search reads the texts when that one
is missing or has to be checked again, even if the shared answer is current. A search
keeps the answers it prepares, also for an older decision that the start skipped.
With more decisions than the limit, answers push each other out and searches read
texts more often, so raise the limit before that. SQLite and MySQL read the texts for
every answer, to check that it still holds.

A review's own searches (its decision check and its prompt tool) are the
exception. They find the same matches, in the order that counts all words, so
the judge loses no candidate. The hidden words are still never in the answer.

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
`matches`: the 5 best short rows for the question's words, each with its `repo`.
They come from every repository. `judgment_status` is `unjudged`, `no_match` or
`search_failed`. With `judge: true` and a `repo` the caller gets up to 8 matches
and a task to judge them: see
[source-questions.md](source-questions.md#judge-the-matches-of-a-question).

## Measuring

`scripts/measure_decision_search.py` runs a fixed query set over a synthetic
corpus and prints the reply bytes, an estimate of the tokens (bytes / 4) and
the owner decision's rank. `--src` points it at another checkout to measure
code before a change.

`scripts/bench_decision_search.py` fills a disposable Postgres database with 130,000
generated decisions and times wide searches on it: each step, then the count and the
whole search with four at once, on new topics, on the same ones again, and while saves
run. Equal digests on two versions mean equal results in the same order.

`tests/test_decision_read_budget.py` holds the budgets on a 20,000-decision
synthetic corpus: a 12-word search under one second, a ticket-filtered read
under half a second, and a read of ten ids under 0.2 seconds, including while
another thread holds a write transaction on the registry connection.

A topic of 15, 20 and 25 words is timed through the whole search with Jev on: the
first read, a simulated Jev delay of 234 ms, and the second read, while another
thread writes. On Postgres each must answer inside the two seconds that a caller
waits for a lookup beside a save.

### Prepare a disposable database for a full search

A server builds two indexes and one set of statistics in the background after it starts
(`mira.registry.live_indexes`). A database that no server has started on does not have
them, also after `fill`. There a full search with Jev on scans every decision for its first
rows, so a replay through a server that skips this step measures times that are too long.
Run this once after the fill, before the first measurement. Use it on a disposable database
only: it writes to the one that you name.

<!-- tests/test_disposable_search_setup.py runs this block as it is. -->
```python
"""python prepare.py postgresql://user@host:port/db"""
import sys

import psycopg

from mira.registry import live_indexes
from mira.registry.db import RegistryDB

url = sys.argv[1]
db = RegistryDB(url=url)
try:
    built = live_indexes.build(db)
finally:
    db.close()
if built is None:
    raise SystemExit("Not built: a server holds the lock. Stop it and run this again.")

with psycopg.connect(url) as conn:
    conn.read_only = True
    index = conn.execute(
        "SELECT 1 FROM pg_index WHERE indrelid = to_regclass('registry_decisions') "
        "AND indisvalid AND indisready AND pg_get_indexdef(indexrelid) LIKE "
        "'%INDEX registry_decisions_newest ON % USING btree (confidence, created_at)'"
    ).fetchone()
    # The row is there before ANALYZE has filled it, so look at a value.
    statistics = conn.execute(
        "SELECT 1 FROM pg_stats_ext_exprs s JOIN pg_class t ON t.relname = s.tablename "
        "AND t.relnamespace = to_regnamespace(quote_ident(s.schemaname)) "
        "WHERE t.oid = to_regclass('registry_decisions') AND s.expr = 'lower(repo)' "
        "AND s.statistics_name = 'registry_decisions_repo_lower' AND s.n_distinct IS NOT NULL"
    ).fetchone()
if not (index and statistics):
    raise SystemExit(f"Not ready: index {bool(index)}, statistics {bool(statistics)}")
print("ready")
```

## Jev records

With [Jev](../FORK.md#optional-jev-decision-screening) on, a search that Jev
added to carries `jev_promoted`: the ids Jev flagged, best first, at most
eight. Every page of that search carries the same list. It can name a record
that is on another page, or one the word search also matched. The field is
absent when Jev is off, fails or flags nothing.

The service also records what each Jev call did:

| Table | One row for | Holds |
|---|---|---|
| `registry_jev_calls` | each Jev call | mode, outcome, latency, whole search time, time from the end of the first read to the answer, pool size, flagged and promoted counts, the word-match ids (up to 200, with the full count), and the ids and scores only Jev added |
| `registry_jev_reads` | each read by id while Jev is on | the decision ids read |
| `registry_conflict_judgments` | each conflict judge verdict, with Jev on or off | the two ids, the verdict, and how the candidate was found: `anchor`, `concept`, `word`, `org_rule` or `jev` |

Records hold ids, counts, scores and timings, never decision wording or query
text. A caller is stored as a one-way hash that pairs a search with later
reads. One background thread writes the records, so no answer waits for them.
If the queue is full or a write fails, the record is dropped and logged.

`python -m mira.registry.jev_report [--days 14] [--follow-up-minutes 30]`
prints the totals as JSON. `after_first_ms` is the Jev call plus the second
read, which reuses the first read's word ranking. `at_deadline` counts the
searches that used the whole search deadline, not counting time spent on Jev. A
search that times out in its first read never reaches Jev and is not recorded.
A follow-up is a read by id that names a row of the
same caller's search within the window. A contradiction is confirmed when a
person answered the conflict with keep or supersede. Callers that share one
identity and name no session count as one caller.
