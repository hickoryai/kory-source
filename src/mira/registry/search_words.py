"""The word index that decision word searches read (migration 020).

A word search used to match each query stem with ``LIKE '%stem%'`` over every
decision's whole text. No index can serve that, so the database computed the
text of every row, and a long query (more stems, more matches) filled the
candidate cap with whole bodies. At a production-sized corpus that took longer
than the search deadline.

Instead each decision's words are stored once, in ``registry_search_words``:
one row per (decision, word), saying where the word appears:

- ``original``: 2 in the title, 1 in the summary or body, 0 absent.
- ``plain``: 2 in the plain title, 1 in the plain summary, 0 absent.

A query stem matches a word that starts with it (``search_rank``), which is a
range on the ``word`` index: ``stem <= word <= stem || 'zzz…'``. Words are
``[a-z0-9]+``, so that range holds exactly the words with that prefix under a
binary collation and under the usual language collations alike.

Whose words a viewer may read is decided at query time from the decision row
(``wording_source``, ``typed_by``), so a wording change needs no reindex.

Every write of a decision's text reindexes it in the same transaction. The
registry jobs index rows nothing reindexed (rows copied by the table split,
rows an older release wrote during a rolling deploy) by comparing
``registry_search_docs.updated_at`` with the decision's. Until the first full
pass completes, searches use the former scan (:func:`ready`). After that,
searches read current text for any rows that still need indexing.

``registry_decisions.search_indexed_at`` (migration 046) repeats that time on the
decision's own row. A partial index holds the rows where it differs from
``updated_at``, and any too long for the count's index, so a search learns in one
lookup that nothing is stale and counts its scope from an index alone
(:func:`scope_counts`). MySQL keeps the join.
Only the registry jobs notice index rows that someone deletes by hand.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import closing, contextmanager
from functools import partial
from heapq import nsmallest
from itertools import islice
from typing import Any

from mira.registry import search_postings as _postings
from mira.registry import wording as _wording
from mira.registry.search_rank import Stems
from mira.registry.side_reads import SideReads

logger = logging.getLogger(__name__)

WORDS = "registry_search_words"
DOCS = "registry_search_docs"
_CURRENT_DOC = (
    f"SELECT 1 FROM {DOCS} s WHERE s.object_id = registry_decisions.id "
    "AND s.updated_at = registry_decisions.updated_at"
)
# State row in ``registry_split_state`` once every decision has been indexed.
READY = "search_words_ready_at"
# State row there once ``search_indexed_at`` has been filled and the table vacuumed.
FILLED = "search_indexed_filled_at"
# A decision whose index rows are not known to be current.
_STALE = "search_indexed_at <> updated_at"
# Every column that a search's scope, its repository filter and the test for readable
# wording read, so that the count never visits the table.
_COUNTED = (
    *("status", "corpus_id", "source_system", "wording_source", "typed_by"),
    *("repo", "scope", "scope_owner", "repo_platform", "source_id"),
)
# PostgreSQL refuses an index row of more than 2,704 bytes, and so the save of its
# decision. No rule limits these texts, so the index leaves out a decision where they
# are longer than this together: 600 characters are 2,400 bytes at most.
_FITS = f"{' + '.join(f'LENGTH({name})' for name in _COUNTED)} <= 600"
# A decision that the count index cannot answer for. ``scope_counts`` joins if there is one.
_NOT_COUNTED = f"({_STALE} OR NOT ({_FITS}))"
# The predicates are word for word the ones the queries use, so PostgreSQL can use both.
COUNT_INDEXES = (
    "CREATE INDEX IF NOT EXISTS registry_decisions_search_scope ON registry_decisions "
    f"({', '.join(_COUNTED)}) WHERE {_FITS}",
    "CREATE INDEX IF NOT EXISTS registry_decisions_search_stale ON registry_decisions (id) "
    f"WHERE {_NOT_COUNTED}",
)
# Longer tokens (digests, encoded blobs) are not words anyone searches for.
MAX_WORD = 48
# The top of a stem's word range: higher than any word that starts with it.
_TOP = "z" * MAX_WORD
_WORD = re.compile(r"[a-z0-9]+")
# ``readable`` for a caller that may read every decision's original wording.
EVERYTHING = "1 = 1"
# Stems that fit the bits of a signed 64-bit integer.
_MAX_BITS = 62
# Times the wanted matches read at first, to find that many readable ones, and
# the fewest of those to check at a time.
_READ_AHEAD = 5
# The same when at most this share of the scope is hidden from the viewer.
_READ_AHEAD_FEW_HIDDEN = 2
_FEW_HIDDEN = 0.2
_CHUNK = 50
# Checked beyond those still needed, on PostgreSQL. Hidden words push some matches out of
# the best, and each further round asks every statement again with nothing beside it. This
# many more in the first round costs less than one such round.
_SPARE = 300
# Decisions whose words are read per statement.
_DETAILS = 500
# What ``_batch`` reads. The search has these locks already, from finding its matches. A
# TRUNCATE that waits for them would make a side read wait as well, and the search would
# wait for that read. With this a side read fails at once, and the search repeats it.
_LOCK_BESIDE = f"LOCK TABLE registry_decisions, {WORDS} IN ACCESS SHARE MODE NOWAIT"
# Decisions reindexed per statement batch, and index rows per INSERT.
_BATCH = 100
_ROWS_PER_INSERT = 400
# Decisions whose ``search_indexed_at`` is filled per statement.
_FILL_BATCH = 500
# Arbitrary constant: the advisory lock that keeps one catch-up pass at a time.
LOCK_KEY = 1282_5020

_ready_cache: dict[int, bool] = {}
_filled_cache: dict[int, bool] = {}


class Timer:
    """Step times of one indexed search, logged as one line. Numbers only, never text."""

    def __init__(self) -> None:
        self._last = self._start = time.monotonic()
        self.steps: dict[str, float] = {}
        # What the ``candidates`` step spent its time on. Each may run several times.
        # Side reads add theirs from other threads, so parts can overlap.
        self.parts: dict[str, float] = {}
        self._lock = threading.Lock()
        self.counts: dict[str, int] = {}
        # Where the matches were counted, and why there.
        self.matcher = ("sql", "scope")

    def mark(self, step: str) -> None:
        now = time.monotonic()
        self.steps[step] = now - self._last
        self._last = now

    @contextmanager
    def part(self, name: str) -> Iterator[None]:
        started = time.monotonic()
        try:
            yield
        finally:
            spent = time.monotonic() - started
            with self._lock:
                self.parts[name] = self.parts.get(name, 0.0) + spent

    def add(self, **counts: int) -> None:
        for name, count in counts.items():
            self.counts[name] = self.counts.get(name, 0) + count

    def log(self, **counts: int) -> None:
        steps = ", ".join(f"{k} {v:.3f}s" for k, v in self.steps.items())
        with self._lock:
            parts = ", ".join(f"{k} {v:.3f}s" for k, v in self.parts.items())
        facts = ", ".join(f"{k}={v}" for k, v in {**counts, **self.counts}.items())
        logger.info(
            "Decision word search: %.3fs (%s); %s; candidates: %s; matcher=%s reason=%s",
            time.monotonic() - self._start,
            steps,
            facts,
            parts or "none",
            *self.matcher,
        )


def word_parts(
    title: str, summary: str, body: str, plain_title: str, plain_summary: str
) -> dict[str, tuple[int, int]]:
    """Each word of a decision's text -> (original, plain) place codes."""
    out: dict[str, list[int]] = {}

    def add(text: str, slot: int, rank: int) -> None:
        for word in _WORD.findall(str(text or "").lower()):
            if len(word) > MAX_WORD:
                continue
            places = out.setdefault(word, [0, 0])
            if places[slot] < rank:
                places[slot] = rank

    add(title, 0, 2)
    add(summary, 0, 1)
    add(body, 0, 1)
    add(plain_title, 1, 2)
    add(plain_summary, 1, 1)
    return {word: (places[0], places[1]) for word, places in out.items()}


def word_range(term: str) -> tuple[str, str]:
    """The ``word`` range a stem matches: every indexed word that starts with it."""
    term = term[:MAX_WORD]
    return term, term + _TOP


def _marks(count: int) -> str:
    return ", ".join("?" for _ in range(count))


def reindex(db: Any, ids: Iterable[str]) -> int:
    """Rewrite the index rows of these decisions from their stored text.

    Run inside the caller's transaction, so a write and its index commit
    together. A decision that no longer exists loses its rows. Returns how
    many decisions were indexed.
    """
    wanted = list(dict.fromkeys(i for i in ids if i))
    done = 0
    for start in range(0, len(wanted), _BATCH):
        batch = wanted[start : start + _BATCH]
        marks = _marks(len(batch))
        with db.transaction():
            lock = " FOR UPDATE" if db.server else ""
            rows = db.execute(
                "SELECT id, title, summary, body, plain_title, plain_summary, updated_at "
                f"FROM registry_decisions WHERE id IN ({marks}){lock}",  # noqa: S608
                batch,
            )
            db.execute(f"DELETE FROM {WORDS} WHERE object_id IN ({marks})", batch)  # noqa: S608
            db.execute(f"DELETE FROM {DOCS} WHERE object_id IN ({marks})", batch)  # noqa: S608
            values: list[tuple[str, str, int, int]] = []
            for rid, title, summary, body, p_title, p_summary, _ in rows:
                for word, (original, plain) in word_parts(
                    title, summary, body, p_title, p_summary
                ).items():
                    values.append((rid, word, original, plain))
            for at in range(0, len(values), _ROWS_PER_INSERT):
                chunk = values[at : at + _ROWS_PER_INSERT]
                db.execute(
                    f"INSERT INTO {WORDS} (object_id, word, original, plain) VALUES "  # noqa: S608
                    + ", ".join("(?, ?, ?, ?)" for _ in chunk),
                    [v for row in chunk for v in row],
                )
            if rows:
                db.execute(
                    f"INSERT INTO {DOCS} (object_id, updated_at) VALUES "  # noqa: S608
                    + ", ".join("(?, ?)" for _ in rows),
                    [v for row in rows for v in (row[0], float(row[6] or 0))],
                )
                if not db.mysql:
                    # Only where it differs: a new row version discards the kept
                    # answers about this decision (``wording.text_stamps``).
                    db.execute(
                        "UPDATE registry_decisions SET search_indexed_at = updated_at "
                        f"WHERE id IN ({marks}) AND {_STALE}",  # noqa: S608
                        batch,
                    )
            done += len(rows)
    return done


def pending(db: Any, limit: int) -> list[str]:
    """Decisions whose index rows are missing or older than the decision."""
    rows = db.execute(
        f"SELECT d.id FROM registry_decisions d LEFT JOIN {DOCS} s "  # noqa: S608
        "ON s.object_id = d.id "
        "WHERE s.object_id IS NULL OR s.updated_at <> d.updated_at LIMIT ?",
        (limit,),
    )
    return [r[0] for r in rows]


def ready(db: Any) -> bool:
    """Whether every decision has been indexed once, so searches may use the index."""
    return _recorded(db, READY, _ready_cache)


def filled(db: Any) -> bool:
    """Whether searches may count without the join. Never true on MySQL.

    This only picks the faster read. ``scope_counts`` joins whenever a row is not
    known to be current, so a late or early answer here changes no result.
    """
    return not db.mysql and _recorded(db, FILLED, _filled_cache)


def _recorded(db: Any, name: str, cache: dict[int, bool]) -> bool:
    key = id(getattr(db, "wording_cache_key", None) or db)
    if cache.get(key):
        return True
    try:
        rows = db.execute("SELECT value FROM registry_split_state WHERE name = ?", (name,))
    except Exception:  # noqa: BLE001 - a database without migration 020 scans as before
        logger.debug("search word index state unreadable", exc_info=True)
        return False
    found = bool(rows and float(rows[0][0] or 0) > 0)
    if found:
        cache[key] = True
    return found


def mark_ready(db: Any, now: float) -> None:
    """Record that every decision is indexed; searches then read the index."""
    _record(db, READY, now)


def mark_filled(db: Any, now: float) -> None:
    """Record that ``search_indexed_at`` is filled; searches then count without the join."""
    _record(db, FILLED, now)


def _record(db: Any, name: str, now: float) -> None:
    with db.transaction():
        if not db.execute("SELECT 1 FROM registry_split_state WHERE name = ?", (name,)):
            # Any positive value; a fresh registry records the earliest one.
            db.execute(
                "INSERT INTO registry_split_state (name, value) VALUES (?, ?)",
                (name, max(now, 1.0)),
            )


def _fill_batch(db: Any) -> int:
    """Record on up to ``_FILL_BATCH`` decisions that their index rows are current.

    One statement tests that and writes it. It skips a row that a save holds: the
    save records its own. Returns how many rows it wrote.

    The test for current index rows is outside the inner read. Inside it, PostgreSQL
    joins and sorts every remaining decision again for each batch.
    """
    skip = " FOR UPDATE SKIP LOCKED" if db.postgres else ""
    return db.execute_rowcount(
        "UPDATE registry_decisions SET search_indexed_at = updated_at WHERE id IN ("  # noqa: S608
        f"SELECT id FROM registry_decisions WHERE {_STALE} ORDER BY id LIMIT ?{skip}) "
        f"AND EXISTS ({_CURRENT_DOC})",
        (_FILL_BATCH,),
    )


def _any(db: Any, predicate: str) -> bool:
    """Whether any decision is ``_STALE``, or ``_NOT_COUNTED``.

    PostgreSQL expects most rows to match this predicate. Without the order it then
    expects a scan of the table to meet one at once, and reads all of it for none.
    Only the partial index gives the order without a sort or a look at every row.
    """
    return bool(
        db.execute(f"SELECT 1 FROM registry_decisions WHERE {predicate} ORDER BY id LIMIT 1")  # noqa: S608
    )


def _vacuum(db: Any) -> None:
    """Let the count skip the table again after the fill rewrote every row.

    On a connection of its own, so that saves do not wait for the registry's.
    """
    if not db.postgres:
        return
    from mira.db.postgres import connect

    with closing(connect(db._url)) as conn:
        conn.execute("SET statement_timeout = 0")
        conn.execute("VACUUM (ANALYZE) registry_decisions")


def catch_up(db: Any, *, budget_seconds: float = 20.0, now: float | None = None) -> dict:
    """Index decisions nothing reindexed yet, in short committed batches.

    One instance at a time. Marks the index ready once a pass finds nothing
    left. Then fills ``search_indexed_at`` where it is missing: on every row
    once, and later on rows that an older release saved during a deploy.
    Returns ``{"indexed": n, "filled": n, "pending": more_left, "total": decisions}``.
    """
    started = time.monotonic()
    indexed = marked = 0
    more = False
    with db.import_lock(LOCK_KEY) as locked:
        if not locked:
            return {"indexed": 0, "pending": True, "locked": True}
        while True:
            ids = pending(db, _BATCH)
            if not ids:
                break
            indexed += reindex(db, ids)
            if time.monotonic() - started >= budget_seconds:
                more = bool(pending(db, 1))
                break
        if not more and not ready(db):
            mark_ready(db, time.time() if now is None else now)
        while not more and not db.mysql:
            count = _fill_batch(db)
            marked += count
            if count < _FILL_BATCH:
                # A row that a save held is left for the next pass.
                if not filled(db) and not _any(db, _STALE):
                    _vacuum(db)
                    mark_filled(db, time.time() if now is None else now)
                break
            more = time.monotonic() - started >= budget_seconds
        _postings.prune(db, time.time() if now is None else now)
    total = db.execute("SELECT COUNT(*) FROM registry_decisions")
    return {
        "indexed": indexed,
        "filled": marked,
        "pending": more,
        "total": int(total[0][0]) if total else 0,
    }


def scope_counts(
    db: Any,
    where: str,
    params: Sequence[Any],
    readable: str = EVERYTHING,
    readable_params: Sequence[Any] = (),
    timer: Timer | None = None,
) -> tuple[int, bool, int]:
    """How many decisions are in scope, whether any has no current index rows, and
    how many have original wording the viewer may not read (see ``candidates``).

    Usually no decision at all is stale. One lookup in a partial index tells that, and
    then an index alone answers the rest. If any may be stale or has too long a source
    id or name for that index, or before the first fill, one read joins the index rows
    and answers all three. Run both statements in one snapshot. ``timer`` logs which way
    it went, as ``joined``.
    """
    joined = not filled(db) or _any(db, _NOT_COUNTED)
    if timer is not None:
        timer.add(joined=int(joined))
    if not joined:
        [(total, may_read)] = db.execute(
            f"SELECT COUNT(*), COUNT(CASE WHEN {readable} THEN 1 END) "  # noqa: S608
            f"FROM registry_decisions WHERE ({where}) AND {_FITS}",
            [*readable_params, *params],
        )
        return int(total), False, int(total) - int(may_read)
    [(total, current, may_read)] = db.execute(
        "SELECT COUNT(*), COUNT(s.object_id), COUNT(d.may_read) FROM "  # noqa: S608
        f"(SELECT id, updated_at, CASE WHEN {readable} THEN 1 END AS may_read "
        f"FROM registry_decisions WHERE {where}) d "
        f"LEFT JOIN {DOCS} s ON s.object_id = d.id AND s.updated_at = d.updated_at",
        [*readable_params, *params],
    )
    return int(total), int(current) < int(total), int(total) - int(may_read)


def candidates(
    db: Any,
    terms: Sequence[str],
    where: str,
    params: Sequence[Any],
    readable: str,
    readable_params: Sequence[Any],
    cap: int,
    *,
    stale: bool,
    total: int = 0,
    hidden: int = 0,
    recount: Recount | None = None,
    ahead: Callable[[list[str], SideReads], None] | None = None,
    timer: Timer | None = None,
) -> list[dict]:
    """The best-matching decisions in scope, with the words that matched.

    ``where`` is the search's scope over ``registry_decisions`` with no word
    predicate. ``readable`` is true for a row whose original wording the viewer
    may read. The decisions that match the most query stems in text the viewer
    may read come first, up to ``cap``. ``stale`` is from ``scope_counts``, read
    in the same snapshot: usually every decision's index rows are current, and
    knowing that saves testing it on each match. ``total`` and ``hidden`` are from
    there too. They pick the faster read and never change the answer. Each comes
    back as a dict with ``id``,
    ``words`` (readable words that match a stem), ``title_words`` (those in a
    title), ``person``, ``confidence`` and ``created_at``.

    ``recount`` takes such rows and returns them with only the words the viewer
    may read, for text in which someone else's words are hidden. The cut to
    ``cap`` counts what it returns. ``ahead`` is told which decisions ``recount``
    gets next, before their words are read, so that it can begin.
    """
    if not terms:
        return []

    timer = timer or Timer()
    test = (readable, readable_params)
    exact = readable == EVERYTHING and recount is None
    stems = Stems([term[:MAX_WORD] for term in terms])
    hits: dict[str, int] = {}
    side = SideReads(db)
    # On the same data MySQL took about twice as long this way and SQLite slightly longer.
    indexed = _indexed_decisions(db) if db.postgres and total > 0 else 0
    wide = indexed > 0 and total * 2 >= indexed
    times = 1 if exact else _READ_AHEAD
    if wide and hidden <= total * _FEW_HIDDEN:
        times = min(times, _READ_AHEAD_FEW_HIDDEN)
    first = times * cap
    # The wide read counts every indexed decision, so allow for those the scope drops.
    inner = max(first, -(-first * indexed // total)) if wide else first
    # The copy of the index that counted the matches, which also knows their words.
    memory: _postings.Found | None = None
    kept = [term[:MAX_WORD] for term in terms]
    spent = 0

    def read(rows: Sequence[Sequence[Any]]) -> list[dict]:
        nonlocal memory, spent
        ids = [r[0] for r in rows]
        if memory is not None:
            spent += memory.cost(kept, len(ids))
            if spent > _postings.MAX_READ:
                memory = None
        if ahead is not None:
            ahead(ids, side)
        found = list(_details(side, ids, terms, test, timer, memory).values())
        if exact:
            return [{**f, "hits": hits[f["id"]]} for f in found]
        return recounted(found, stems, recount)

    def top(limit: int) -> tuple[list[tuple], bool]:
        # Only the first read is wide. If the scope or hidden words took too many
        # of the best, the next one reads every match.
        nonlocal memory
        with timer.part("matches"):
            found = None
            if wide and limit == first:
                found, reason = _postings.find(db, kept, inner, side)
                timer.matcher = ("sql" if found is None else "memory", reason)
                memory = found
            elif timer.matcher[0] == "memory":
                timer.matcher = ("memory", "widening")
            rows, more = _top_matches(
                db,
                terms,
                test,
                (where, params, stale),
                limit,
                wide=wide and limit == first,
                inner=inner,
                found=found,
            )
        hits.update((r[0], r[1]) for r in rows)
        return rows, more

    with side:
        spare = _SPARE if db.postgres and not exact else 0
        best = best_matches(top, read, cap, first, spare)
    # The index and the current text are disjoint and read in the same snapshot.
    # Apply the candidate cap across both so stale postings cannot crowd out
    # stronger current matches or influence the final rank.
    dirty = (
        _unindexed_matches(db, terms, where, params, readable, readable_params)
        if stale
        else iter(())
    )
    while batch := list(islice(dirty, cap)):
        best = nsmallest(cap, (*best, *recounted(batch, stems, recount)), key=_candidate_order)
    return best


Recount = Callable[[list[dict]], list[dict]]


def recounted(rows: list[dict], stems: Stems, recount: Recount | None) -> list[dict]:
    """``rows`` with only readable words, and how many stems those match. Drops the rest."""
    out = []
    for row in recount(rows) if recount else rows:
        hits = stems.held(row["words"]).bit_count()
        if hits:
            out.append({**row, "hits": hits})
    return out


def best_matches(
    top: Callable[[int], tuple[Sequence[Sequence[Any]], bool]],
    read: Callable[[Sequence[Sequence[Any]]], list[dict]],
    cap: int,
    limit: int | None = None,
    spare: int = 0,
) -> list[dict]:
    """The best ``cap`` rows, by how many stems match in text the viewer may read.

    ``top(limit)`` returns ``(id, hits, confidence, created_at)`` best first, and
    whether there may be more after them. Those counts may include hidden words,
    so they are never too low. ``read`` returns the rows with their true counts.
    Walk the matches in that order and stop when no later one can still be among
    the best. ``limit`` is how many to ask for at first, if not a few times ``cap``.
    ``spare`` is how many to read at a time beyond those needed. It saves rounds and
    never changes the answer: a row read too many is only one more to pick from.
    """
    best: list[dict] = []
    done, limit = 0, limit or _READ_AHEAD * cap
    while True:
        rows, more = top(limit)
        while done < len(rows):
            following = _match_order(rows[done])
            settled = sum(_candidate_order(row) <= following for row in best)
            if settled == cap:
                return best
            # At least this many more are needed.
            chunk = rows[done : done + max(cap - settled, _CHUNK) + spare]
            done += len(chunk)
            best = nsmallest(cap, (*best, *read(chunk)), key=_candidate_order)
        if not more or (len(best) == cap and _candidate_order(best[-1]) <= _match_order(rows[-1])):
            return best
        limit *= _READ_AHEAD


def _indexed_decisions(db: Any) -> int:
    [(count,)] = db.execute(f"SELECT COUNT(*) FROM {DOCS}")  # noqa: S608
    return int(count)


def _details(
    side: SideReads,
    ids: Sequence[str],
    terms: Sequence[str],
    test: tuple,
    timer: Timer,
    memory: _postings.Found | None = None,
) -> dict[str, dict]:
    """Each decision's tie-break fields and its readable words that match a stem.

    Every batch after the first may be read at the same time as the first. With
    ``memory`` the first also has every decision that it knows the words of. The rest,
    which changed since the copy, are usually too few for a second batch.
    """

    def read(db: Any, batch: list[str], memory: _postings.Found | None = None) -> dict[str, dict]:
        with timer.part("words"):
            if db is not side.db:
                db.execute(_LOCK_BESIDE)
            return _batch(db, batch, terms, test, memory)

    changed = [i for i in ids if memory is None or i in memory.changed]
    batches = [changed[at : at + _DETAILS] for at in range(0, len(changed), _DETAILS)]
    first = batches[0] if batches else []
    if memory is not None:
        first = [*first, *(i for i in ids if i not in memory.changed)]
    later = [side.begin(partial(read, batch=batch)) for batch in batches[1:]]
    found = read(side.db, first, memory) if first else {}
    for result in later:
        found |= result()
    return found


def _batch(
    db: Any,
    ids: list[str],
    terms: Sequence[str],
    test: tuple,
    memory: _postings.Found | None = None,
) -> dict[str, dict]:
    """``_details`` of one batch.

    Reading the words from the index rows takes one lookup for each decision and stem.
    ``memory`` has the same words, but not where they are. A word is in some text of its
    decision, so that matters only for the titles, and for the plain texts where the
    viewer may read no others. Those texts are short and in the row that is read anyway.
    """
    readable, readable_params = test
    held = (
        memory.words([term[:MAX_WORD] for term in terms], ids, db.check_search_deadline)
        if memory is not None
        else {}
    )
    texts, text_params = "", []
    if held:
        # Never the text that the viewer may not read.
        texts = (
            f", CASE WHEN {readable} THEN title ELSE '' END, plain_title, "
            f"CASE WHEN {readable} THEN '' ELSE plain_summary END"
        )
        text_params = [*readable_params, *readable_params]
    found: dict[str, dict] = {}

    listed, bound = _wording._id_list(ids)
    for rid, may_read, a_kind, tier, confidence, created_at, *shown in db.execute(
        f"SELECT id, CASE WHEN {readable} THEN 1 ELSE 0 END, author_kind, "  # noqa: S608
        f"authority_tier, confidence, created_at{texts} "
        f"FROM registry_decisions WHERE id IN ({listed})",
        [*readable_params, *text_params, *bound],
    ):
        found[rid] = {
            "id": rid,
            "readable": bool(may_read),
            "person": a_kind == "human" and tier == "explicit_human",
            "confidence": float(confidence or 0),
            "created_at": float(created_at or 0),
            "title_words": [],
            "words": [],
        }
        if words := held.get(rid):
            title, plain_title, plain_summary = (str(text or "").lower() for text in shown)
            titles = {*_WORD.findall(title), *_WORD.findall(plain_title)}
            if not may_read:
                shown_words = titles.union(_WORD.findall(plain_summary))
                words = [word for word in words if word in shown_words]
            found[rid]["words"] = words
            found[rid]["title_words"] = [word for word in words if word in titles]
    if rest := [i for i in ids if i not in held]:
        ranges = " OR ".join("(word >= ? AND word <= ?)" for _ in terms)
        range_params = [v for term in terms for v in word_range(term)]
        # PostgreSQL plans this badly for many decisions at once.
        for at in range(0, len(rest), _DETAILS):
            listed, bound = _wording._id_list(rest[at : at + _DETAILS])
            for object_id, word, original, plain in db.execute(
                f"SELECT object_id, word, original, plain FROM {WORDS} "  # noqa: S608
                f"WHERE object_id IN ({listed}) AND ({ranges})",
                [*bound, *range_params],
            ):
                row = found.get(object_id)
                if row is None:
                    continue
                original = int(original) if row["readable"] else 0
                plain = int(plain)
                if original or plain:
                    row["words"].append(word)
                if original == 2 or plain == 2:
                    row["title_words"].append(word)
    return found


def _match_order(row: Sequence[Any]) -> tuple:
    return (-row[1], -float(row[2] or 0), -float(row[3] or 0), row[0])


def _top_matches(
    db: Any,
    terms: Sequence[str],
    test: tuple,
    scope: tuple,
    limit: int,
    *,
    wide: bool,
    inner: int,
    found: _postings.Found | None = None,
) -> tuple[list[tuple], bool]:
    """``(id, stems matched, confidence, created_at, readable)`` of the best matches.

    A word counts wherever the decision has it, readable or not. Also returns
    whether there may be more matches after these.

    A topic of 20 words matches most decisions several times over, and looking
    each one up took longer than counting its words. The word index alone says how
    many stems a decision matches, which is what the order starts with. So with
    ``wide`` the index rows are grouped first, and only the decisions that match as
    many stems as the ``inner``-th best are looked up. All others match fewer, so
    they come later. ``inner`` is ``limit`` scaled up for the decisions that the scope
    then drops. A narrow scope drops most matches, so there the scope is
    applied before the grouping. ``found`` is what that grouping gives, when it was
    done in memory (``search_postings``).
    """
    readable, readable_params = test
    where, params, stale = scope
    may_read = f"CASE WHEN {readable} THEN 1 ELSE 0 END"
    if found is not None:
        current = f"AND EXISTS ({_CURRENT_DOC}) " if stale else ""
        rows = db.execute(
            f"SELECT c.object_id, c.hits, confidence, created_at, {may_read} AS may_read "  # noqa: S608
            "FROM unnest(?::text[], ?::bigint[]) AS c(object_id, hits) "
            "JOIN registry_decisions ON registry_decisions.id = c.object_id "
            f"WHERE ({where}) {current}"
            "ORDER BY c.hits DESC, confidence DESC, created_at DESC, c.object_id LIMIT ?",
            [*readable_params, found.ids, found.hits, *params, limit],
        )
        return rows, not rows or found.counted > inner or len(rows) == limit
    # One bit per stem: a server can add those up per decision in parallel and
    # without a sort, which COUNT(DISTINCT) needs. SQLite has no BIT_OR.
    bits = db.server and len(terms) <= _MAX_BITS
    union = " UNION ALL ".join(
        f"SELECT object_id, {1 << i if bits else i} AS term FROM {WORDS} "  # noqa: S608
        "WHERE word >= ? AND word <= ?"
        for i in range(len(terms))
    )
    union_params = [v for term in terms for v in word_range(term)]
    matched = "BIT_OR(m.term)" if bits else "COUNT(DISTINCT m.term)"
    hits = " + ".join(f"((g.matched >> {i}) & 1)" for i in range(len(terms)))
    hits = hits if bits else "g.matched"
    if wide:
        current = f"AND EXISTS ({_CURRENT_DOC}) " if stale else ""
        rows = db.execute(
            f"WITH counted AS (SELECT g.object_id, {hits} AS hits FROM "  # noqa: S608
            f"(SELECT m.object_id, {matched} AS matched FROM ({union}) m GROUP BY m.object_id) g) "
            f"SELECT c.object_id, c.hits, confidence, created_at, {may_read} AS may_read, "
            "(SELECT COUNT(*) FROM counted) AS counted "
            "FROM counted c JOIN registry_decisions ON registry_decisions.id = c.object_id "
            "WHERE c.hits >= (SELECT MIN(t.hits) FROM "
            "(SELECT hits FROM counted ORDER BY hits DESC LIMIT ?) t) "
            f"AND ({where}) {current}"
            "ORDER BY c.hits DESC, confidence DESC, created_at DESC, c.object_id LIMIT ?",
            [*union_params, *readable_params, inner, *params, limit],
        )
        # These are all the matches only when none fell below the ``inner``-th best and
        # ``limit`` cut none off.
        more = not rows or int(rows[0][5]) > inner or len(rows) == limit
        return [row[:5] for row in rows], more
    current = ""
    if stale:
        # After the grouping: inside it, planners take the updated_at match for
        # a rare one and pick a plan for a few rows.
        current = (
            f"WHERE EXISTS (SELECT 1 FROM {DOCS} s WHERE s.object_id = g.object_id "
            "AND s.updated_at = g.updated_at) "
        )
    rows = db.execute(
        f"SELECT g.object_id, {hits} AS hits, g.confidence, "  # noqa: S608
        f"g.created_at, g.may_read FROM (SELECT m.object_id, {matched} AS matched, "
        f"MAX({may_read}) AS may_read, "
        "MAX(registry_decisions.confidence) AS confidence, "
        "MAX(registry_decisions.created_at) AS created_at, "
        "MAX(registry_decisions.updated_at) AS updated_at "
        f"FROM ({union}) m JOIN registry_decisions ON registry_decisions.id = m.object_id "
        f"WHERE ({where}) GROUP BY m.object_id) g {current}"
        "ORDER BY hits DESC, g.confidence DESC, g.created_at DESC, g.object_id LIMIT ?",
        [*readable_params, *union_params, *params, limit],
    )
    return rows, len(rows) == limit


def _candidate_order(row: dict) -> tuple:
    return (-row["hits"], -row["confidence"], -row["created_at"], row["id"])


def _unindexed_matches(
    db: Any,
    terms: Sequence[str],
    where: str,
    params: Sequence[Any],
    readable: str,
    readable_params: Sequence[Any],
) -> Iterator[dict]:
    ranges = [(term, *word_range(term)) for term in terms]
    after = ""
    while True:
        rows = db.execute(
            f"SELECT id, CASE WHEN {readable} THEN 1 ELSE 0 END, author_kind, "  # noqa: S608
            "authority_tier, confidence, created_at, title, summary, body, plain_title, "
            "plain_summary FROM registry_decisions "
            f"WHERE id > ? AND ({where}) AND NOT EXISTS ({_CURRENT_DOC}) ORDER BY id LIMIT ?",
            [*readable_params, after, *params, _BATCH],
        )
        for rid, may_read, author, tier, confidence, created, title, summary, body, pt, ps in rows:
            db.check_search_deadline()
            if not may_read:
                title = summary = body = ""
            words, title_words, hits = [], [], set()
            for word, (original, plain) in word_parts(title, summary, body, pt, ps).items():
                stems = {term for term, low, high in ranges if low <= word <= high}
                if stems:
                    hits.update(stems)
                    words.append(word)
                    if original == 2 or plain == 2:
                        title_words.append(word)
            if hits:
                yield {
                    "id": rid,
                    "person": author == "human" and tier == "explicit_human",
                    "confidence": float(confidence or 0),
                    "created_at": float(created or 0),
                    "hits": len(hits),
                    "title_words": title_words,
                    "words": words,
                }
        if len(rows) < _BATCH:
            return
        after = rows[-1][0]
