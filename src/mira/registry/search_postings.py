"""A copy of the word index in this server's memory, for wide decision searches.

A topic of 20 words matches most decisions, and counting those matches is most of a
search's time in PostgreSQL. This module holds, for each word, which decisions have it,
and counts the stems there. The database still applies the scope, access and order.

The result is exactly what the SQL gives in the search's own snapshot:

- A copy is read in one snapshot. Triggers record every later change of the index rows,
  by transaction (``registry_search_changes``, migration 049). A search leaves out each
  decision changed by a transaction it can see and the copy could not, and counts that
  decision from the index rows. It asks about visibility, never about time, so a
  transaction that commits late is not missed.
- After a copy is read, its row in ``registry_search_copies`` is committed. A search that
  does not see that row is older than the copy, or on another database.
- Old change rows are deleted, and the highest transaction among them is kept in the same
  transaction. A copy that could have needed one of them is refused.

On any doubt the search uses the SQL. A separate low-priority process builds the copy as
one file, which this process only maps, so no request waits for a build and the memory is
not Python objects. Only PostgreSQL has this.
"""

from __future__ import annotations

import json
import logging
import mmap
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import weakref
from array import array
from bisect import bisect_left
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Literal, NamedTuple

from mira.registry.db import DecisionSearchTimeout
from mira.registry.side_reads import SideReads

logger = logging.getLogger(__name__)

_MIB = 1024 * 1024
WORDS = "registry_search_words"
# Row in ``registry_split_state``. Only 0 turns matching in memory off; no row means on.
ENABLED = "search_memory_enabled"
MAX_COPY = 192 * _MIB
MAX_BUILDER = 768 * _MIB
# A search takes no more matches than this out of a copy.
MAX_FOUND = 50_000
# The container's memory use at which the copy is given up, or this share of its limit.
CUTOFF = 6 * 1024 * _MIB
CUTOFF_SHARE = 0.75
# At this many changed decisions a copy is replaced, and at most this many rows are read
# to find them.
MAX_CHANGED = 1024
_MAX_CHANGE_ROWS = 4 * MAX_CHANGED
# A new copy is built when the index has been quiet this long, or this long after the
# old one overflowed.
QUIET_SECONDS = 30.0
LONGEST_WAIT_SECONDS = 300.0
RETRY_SECONDS = 300.0
POLL_SECONDS = 5.0
BUILD_SECONDS = 1800.0
KEEP_CHANGES_SECONDS = 24 * 3600.0
_KEEP_COPIES_SECONDS = 30 * 24 * 3600.0
_PRUNE_BATCH = 5000
# Bytes of postings that one search may go through for the words of its matches, in all its
# reads together. A query word of one letter can start thousands of words, and a search that
# has to look further reads several times. The index rows then take less of this process's
# time, which all its requests share. 4 MiB take about 60 ms, and 1,000 matches of a topic of
# 25 ordinary words are under 1 MiB.
MAX_READ = 4 * _MIB
# What finding one word costs besides, and looking for one decision in the bits of a common
# word, in the same measure.
_WORD_COST = 200
_PROBE_COST = 4
# To count changed decisions, a search reads all their words, so many decisions at a time.
# It gets at most this many characters in all, half of them in each of two parts that run at
# the same time. After that, and for a decision with more words than ``_MOST_WORDS``, the
# database looks for each query word. The database can collect one batch in each part that it
# then does not send, or not whole: under 15 MiB each, as a word has at most 48 characters.
MAX_WORDS_READ = 16 * _MIB
_MOST_WORDS = 5000
_READ_AT_ONCE = 64
# From this many changed decisions on, half of them are a side read.
_SPLIT = 128
# The builder works this long, then sleeps as long.
_SLICE = 0.005
_WORD = re.compile(r"[a-z0-9]+")
# The builder's exit codes that say why there is no copy. Any other is an "error".
_REFUSALS = {3: "memory_limit", 4: "untracked", 5: "sort_order"}

_NOTE = "registry_search_words_changed"
_TRIGGERS = (
    ("inserted", "INSERT", "NEW"),
    ("deleted", "DELETE", "OLD"),
    ("updated_from", "UPDATE", "OLD"),
    ("updated_to", "UPDATE", "NEW"),
)
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS registry_search_changes (xid XID8 NOT NULL, "
    "object_id TEXT NOT NULL, changed_at DOUBLE PRECISION NOT NULL, "
    "PRIMARY KEY (xid, object_id))",
    "CREATE INDEX IF NOT EXISTS registry_search_changes_at ON registry_search_changes (changed_at)",
    "CREATE TABLE IF NOT EXISTS registry_search_memory (id BIGINT PRIMARY KEY, "
    "pruned XID8 NOT NULL)",
    "INSERT INTO registry_search_memory (id, pruned) VALUES (1, '0') ON CONFLICT DO NOTHING",
    f"""
    CREATE OR REPLACE FUNCTION {_NOTE}() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        INSERT INTO registry_search_changes (xid, object_id, changed_at)
        SELECT DISTINCT pg_current_xact_id(), object_id, EXTRACT(EPOCH FROM now())
        FROM changed ON CONFLICT DO NOTHING;
        RETURN NULL;
    END $$
    """,
    *(
        f"CREATE TRIGGER {WORDS}_{name} AFTER {event} ON {WORDS} "
        f"REFERENCING {rows} TABLE AS changed "
        f"FOR EACH STATEMENT EXECUTE FUNCTION {_NOTE}()"
        for name, event, rows in _TRIGGERS
    ),
    # A session that replays rows skips ordinary triggers.
    *(f"ALTER TABLE {WORDS} ENABLE ALWAYS TRIGGER {WORDS}_{name}" for name, _, _ in _TRIGGERS),
    f"INSERT INTO registry_split_state (name, value) VALUES ('{ENABLED}', 1) "
    "ON CONFLICT DO NOTHING",
)
# TRUNCATE empties the table for older snapshots as well, so no snapshot tells of it. With
# this lock held none can run, and the table's file number is the current one, not the
# snapshot's.
_LOCK = f"LOCK TABLE {WORDS} IN ACCESS SHARE MODE"
# That file, and which triggers record changes. ``xmin`` differs once one was switched off
# and on again.
_TRACKING = (
    f"(SELECT pg_relation_filenode('{WORDS}') || '/' || "
    "string_agg(concat_ws(':', t.oid, t.xmin, t.tgenabled), ',' ORDER BY t.oid) "
    f"FROM pg_trigger t WHERE t.tgrelid = '{WORDS}'::regclass AND NOT t.tgisinternal)"
)


class Found(NamedTuple):
    """The decisions that match the most stems, and how many decisions match any."""

    ids: list[str]
    hits: list[int]
    counted: int
    # What these were counted in, and the decisions that it has no current words of. Both
    # hold for the whole snapshot that the search reads.
    copy: Copy
    changed: frozenset[str]
    # Those of ``ids`` that were counted in the copy, with their number in it.
    numbers: dict[str, int]

    def cost(self, stems: Sequence[str], count: int) -> int:
        """What ``words`` costs for ``count`` decisions. A search may spend ``MAX_READ``."""
        return self.copy._cost(stems, count)

    def words(
        self, stems: Sequence[str], ids: Sequence[str], check: Callable[[], None]
    ) -> dict[str, list[str]]:
        """The words of each decision that start with a stem.

        Leaves out the decisions whose words have to be read from the index rows. Look at
        ``cost`` first.
        """
        wanted = set(ids) - self.changed
        known = {self.numbers[i]: i for i in wanted if i in self.numbers}
        # A second, wider search in the database finds others.
        known |= self.copy._numbers(wanted.difference(known.values()))
        # With none to look for, going through the words would find nothing.
        return self.copy._words_of(stems, known, check) if known else {}


class Copy:
    """One built file, mapped read-only. It is unmapped when its last reader is done."""

    def __init__(self, file: BinaryIO) -> None:
        self._map = mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ)
        size = len(self._map)
        length = int.from_bytes(self._map[size - 8 :], "little")
        about = json.loads(self._map[size - 8 - length : size - 8])
        self.id: str = about["id"]
        self.snapshot: str = about["snapshot"]
        self.tracking: str = about["tracking"]
        self.size = size
        self.decisions: int = about["decisions"]
        self.words: int = about["words"]
        view = memoryview(self._map)
        at = about["at"]

        def numbers(name: str, code: Literal["I", "Q"], count: int) -> memoryview:
            start = at[name]
            return view[start : start + count * array(code).itemsize].cast(code)

        self._postings = numbers("postings", "Q", self.words + 1)
        self._word_ends = numbers("word_ends", "I", self.words + 1)
        self._id_ends = numbers("id_ends", "I", self.decisions + 1)
        self._id_order = numbers("id_order", "I", self.decisions)
        self._word_text, self._id_text = at["word_text"], at["id_text"]
        # Why no search may use this copy again.
        self.spent = ""

    def _word(self, n: int) -> bytes:
        start = self._word_text
        return self._map[start + self._word_ends[n] : start + self._word_ends[n + 1]]

    def _id(self, n: int) -> bytes:
        start = self._id_text
        return self._map[start + self._id_ends[n] : start + self._id_ends[n + 1]]

    def _range(self, stem: str) -> range:
        """The numbers of the words that start with ``stem``."""
        first = stem.encode()
        words = range(self.words)
        low = bisect_left(words, first, key=self._word)
        # "{" is the byte after "z".
        return range(low, bisect_left(words, first + b"{", lo=low, key=self._word))

    def _cost(self, stems: Sequence[str], count: int) -> int:
        """About how many bytes ``_words_of`` goes through for ``count`` decisions."""
        cost, bits = 0, max((self.decisions + 7) // 8, 1)
        for words in map(self._range, stems):
            size = (self._postings[words.stop] & ~1) - (self._postings[words.start] & ~1)
            # No more of them than this are common words, which are looked at per decision.
            common = min(size // bits, len(words))
            cost += size + len(words) * _WORD_COST + common * count * _PROBE_COST
        return cost

    def _holders(self, stem: str, check: Callable[[], None]) -> int:
        """The decisions with a word that starts with ``stem``, one bit each."""
        found, few = 0, bytearray((self.decisions + 7) // 8)
        for n in self._range(stem):
            check()
            start, end = self._postings[n], self._postings[n + 1] & ~1
            held = self._map[start & ~1 : end]
            if start & 1:
                found |= int.from_bytes(held, "little")
            else:
                for i in array("I", held):
                    few[i >> 3] |= 1 << (i & 7)
        return found | int.from_bytes(few, "little")

    def _numbers(self, ids: Iterable[str]) -> dict[int, str]:
        """Those ``ids`` that the copy has, by their number in it."""
        found = {}
        for object_id in ids:
            wanted = object_id.encode()
            n = bisect_left(self._id_order, wanted, key=self._id)
            if n < self.decisions and self._id(self._id_order[n]) == wanted:
                found[self._id_order[n]] = object_id
        return found

    def _known(self, ids: Sequence[str]) -> int:
        """The bits of those ``ids`` that the copy has."""
        found = 0
        for n in self._numbers(ids):
            found |= 1 << n
        return found

    def _words_of(
        self, stems: Sequence[str], numbers: dict[int, str], check: Callable[[], None]
    ) -> dict[str, list[str]]:
        """The words that start with a stem, for each decision in ``numbers``."""
        out: dict[str, list[str]] = {object_id: [] for object_id in numbers.values()}
        # One stem can start another, and a word counts once.
        for n in sorted({n for stem in stems for n in self._range(stem)}):
            check()
            start, end = self._postings[n], self._postings[n + 1] & ~1
            held = self._map[start & ~1 : end]
            if start & 1:
                having = [i for i in numbers if held[i >> 3] >> (i & 7) & 1]
            else:
                having = list(numbers.keys() & array("I", held))
            if having:
                word = self._word(n).decode()
                for i in having:
                    out[numbers[i]].append(word)
        return out

    def best(
        self,
        stems: Sequence[str],
        wanted: int,
        changed: Sequence[str],
        recounted: dict[str, int],
        check: Callable[[], None],
    ) -> Found | None:
        """Every decision that matches as many stems as the ``wanted``-th best.

        None if those are more than ``MAX_FOUND``: the database need not send them around.

        ``recounted`` has the stems that each of the ``changed`` decisions matches now.
        """
        # Bit i of a decision's count is in the i-th number.
        planes: list[int] = []
        for stem in stems:
            carry = self._holders(stem, check)
            for i, plane in enumerate(planes):
                planes[i], carry = plane ^ carry, plane & carry
            if carry:
                planes.append(carry)
        # How many stems -> the decisions that match so many.
        groups = {0: ((1 << self.decisions) - 1) & ~self._known(changed)}
        for i, plane in enumerate(planes):
            split = {}
            for count, held in groups.items():
                for number, part in ((count, held & ~plane), (count | 1 << i, held & plane)):
                    if part:
                        split[number] = part
            groups = split
        fresh: dict[int, list[str]] = {}
        for object_id, count in recounted.items():
            fresh.setdefault(count, []).append(object_id)
        ids: list[str] = []
        hits: list[int] = []
        numbers: dict[str, int] = {}
        counted = 0
        for count in sorted((groups.keys() | fresh.keys()) - {0}, reverse=True):
            held = groups.get(count, 0)
            counted += held.bit_count() + len(fresh.get(count, ()))
            if len(ids) >= wanted:
                continue
            if counted > MAX_FOUND:
                return None
            check()
            ids += fresh.get(count, ())
            here = {self._id(n).decode(): n for n in _bits(held)}
            ids += here
            numbers |= here
            hits += [count] * (len(ids) - len(hits))
        return Found(ids, hits, counted, self, frozenset(changed), numbers)

    def check(self, db: Any) -> tuple[str, list[str]]:
        """Why this copy cannot answer in ``db``'s snapshot, or "" and what changed since."""
        db.execute(_LOCK)
        rows = db.execute(
            "SELECT (SELECT value FROM registry_split_state WHERE name = ?), "
            f"{_TRACKING}, m.pruned >= pg_snapshot_xmin(?::pg_snapshot), "
            "EXISTS (SELECT 1 FROM registry_search_copies WHERE id = ?) "
            "FROM registry_search_memory m",
            (ENABLED, self.snapshot, self.id),
        )
        if len(rows) != 1:
            return "tracking", []
        enabled, tracking, pruned, published = rows[0]
        if enabled == 0:
            return "disabled", []
        if not published:
            return "snapshot", []
        if tracking != self.tracking:
            self.spent = "tracking"
        elif pruned:
            self.spent = "pruned"
        if self.spent:
            return self.spent, []
        changes = db.execute(
            "SELECT object_id FROM registry_search_changes "
            "WHERE xid >= pg_snapshot_xmin(?::pg_snapshot) "
            "AND NOT pg_visible_in_snapshot(xid, ?::pg_snapshot) LIMIT ?",
            (self.snapshot, self.snapshot, _MAX_CHANGE_ROWS),
        )
        changed = sorted({row[0] for row in changes})
        if len(changes) >= _MAX_CHANGE_ROWS or len(changed) >= MAX_CHANGED:
            self.spent = "overflow"
        return self.spent, changed


def _bits(number: int) -> Iterator[int]:
    """The positions of the bits that are set, lowest first."""
    for at, byte in enumerate(number.to_bytes((number.bit_length() + 7) // 8, "little")):
        while byte:
            low = byte & -byte
            yield at * 8 + low.bit_length() - 1
            byte ^= low


def _count_now(
    db: Any, stems: Sequence[str], ids: Sequence[str], side: SideReads | None = None
) -> dict[str, int]:
    """How many stems each of ``ids`` matches in the index rows of this snapshot."""
    if side is None or len(ids) < _SPLIT:
        return _count_part(db, stems, ids, _Room(MAX_WORDS_READ))
    half = len(ids) // 2
    # A side read that fails is repeated on ``db``, with the room that it left.
    room = _Room(MAX_WORDS_READ // 2)

    def aside(other: Any) -> dict[str, int]:
        # ``db`` has this lock since ``Copy.check``. A TRUNCATE that waits for it would make
        # another connection wait as well, and ``db`` would wait for that one.
        other.execute(f"{_LOCK} NOWAIT")
        return _count_part(other, stems, ids[half:], room)

    later = side.begin(aside)
    return _count_part(db, stems, ids[:half], _Room(MAX_WORDS_READ // 2)) | later()


@dataclass
class _Room:
    """How many more characters of words may be read."""

    left: int


def _count_part(db: Any, stems: Sequence[str], ids: Sequence[str], room: _Room) -> dict[str, int]:
    """``_count_now``, reading at most ``room`` characters of words.

    The database only collects each decision's words, and the stems are looked for here.
    Comparing every word with every stem there took most of a search after a bulk edit.
    """
    starts = [f" {stem}" for stem in stems]
    counts: dict[str, int] = {}
    large: list[str] = []
    for at in range(0, len(ids), _READ_AT_ONCE):
        batch = list(ids[at : at + _READ_AT_ONCE])
        if room.left <= 0:
            large += batch
            continue
        db.check_search_deadline()
        # The first decision that does not fit, and all after it, come without their words.
        # The words of one that has too many are not even collected.
        rows = db.execute(
            "SELECT i, count, CASE WHEN SUM(length(words)) OVER (ORDER BY n) <= ? THEN words END "
            "FROM (SELECT i, n, w.count, w.words FROM "
            "unnest(?::text[]) WITH ORDINALITY u(i, n), LATERAL (SELECT COUNT(*), "
            "' ' || string_agg(word, ' ') FILTER (WHERE many <= ?) AS words FROM "
            "(SELECT word, COUNT(*) OVER () AS many FROM "
            f"(SELECT word FROM {WORDS} WHERE object_id = i LIMIT ?) r) c) w) b",  # noqa: S608
            (room.left, batch, _MOST_WORDS, _MOST_WORDS + 1),
        )
        room.left -= sum(len(words or "") for _, _, words in rows)
        for object_id, count, words in rows:
            if words is not None:
                counts[object_id] = sum(start in words for start in starts)
            elif count:
                large.append(object_id)
                if count <= _MOST_WORDS:
                    room.left = 0
    return counts | _count_large(db, stems, large)


def _count_large(db: Any, stems: Sequence[str], ids: list[str]) -> dict[str, int]:
    """The same with one lookup for each decision and stem, whatever words there are.

    ``LIMIT 1`` keeps it so. PostgreSQL may turn an ``EXISTS`` into a join that reads all words.
    """
    if not ids:
        return {}
    db.check_search_deadline()
    return dict(
        db.execute(
            "SELECT i, COUNT(*) FROM unnest(?::text[]) i "
            "CROSS JOIN unnest(?::text[], ?::text[]) s(a, b) "
            f"CROSS JOIN LATERAL (SELECT 1 FROM {WORDS} w WHERE w.object_id = i "  # noqa: S608
            "AND w.word >= s.a AND w.word <= s.b AND starts_with(w.word, s.a) LIMIT 1) hit "
            "GROUP BY i",
            (ids, list(stems), [stem + "z" * 48 for stem in stems]),
        )
    )


def find(
    db: Any, stems: Sequence[str], wanted: int, side: SideReads | None = None
) -> tuple[Found | None, str]:
    """The best matches from memory, or None and why the SQL has to find them.

    ``db`` is the search's connection, inside its snapshot. ``side`` may read some of it.
    """
    keeper = _KEEPERS.get(getattr(db, "wording_cache_key", None) or db)
    if keeper is None:
        return None, "backend"
    copy = keeper.copy
    if copy is None:
        return None, keeper.reason
    if copy.spent:
        return None, copy.spent
    if not db._snapshot:
        return None, "snapshot"
    if not all(_WORD.fullmatch(stem) for stem in stems):
        return None, "words"
    if side is not None:
        # PostgreSQL does not share a snapshot from inside a savepoint.
        side.prepare()
    db.execute("SAVEPOINT search_copy")
    try:
        reason, changed = copy.check(db)
        found = None
        if not reason:
            recounted = _count_now(db, stems, changed, side)
            found = copy.best(stems, wanted, changed, recounted, db.check_search_deadline)
            reason = "" if found else "ties"
        db.execute("RELEASE SAVEPOINT search_copy")
        return found, reason or "exact"
    except Exception as exc:
        if isinstance(exc, DecisionSearchTimeout) or getattr(exc, "sqlstate", None) == "57014":
            raise
        # Raises again when the connection is gone.
        db.execute("ROLLBACK TO SAVEPOINT search_copy")
        logger.warning("Decision word copy not used: %s", type(exc).__name__)
        return None, "error"


def prune(db: Any, now: float, budget_seconds: float = 5.0) -> int:
    """Delete old change rows, and record in the same transaction how far that went."""
    if not db.postgres or not db.execute("SELECT to_regclass('registry_search_changes')")[0][0]:
        return 0
    db.execute(
        "DELETE FROM registry_search_copies WHERE made_at < ?", (now - _KEEP_COPIES_SECONDS,)
    )
    started, total = time.monotonic(), 0
    while True:
        [(count,)] = db.execute(
            "WITH gone AS (DELETE FROM registry_search_changes WHERE (xid, object_id) IN "
            "(SELECT xid, object_id FROM registry_search_changes WHERE changed_at < ? "
            "ORDER BY changed_at LIMIT ?) RETURNING xid), "
            "floor AS (UPDATE registry_search_memory SET pruned = GREATEST(pruned, "
            "(SELECT xid FROM gone ORDER BY xid DESC LIMIT 1)) WHERE EXISTS (SELECT 1 FROM gone)) "
            "SELECT COUNT(*) FROM gone",
            (now - KEEP_CHANGES_SECONDS, _PRUNE_BATCH),
        )
        total += count
        if count < _PRUNE_BATCH or time.monotonic() - started >= budget_seconds:
            return total


# ── the server's side: when to build, use and drop a copy ─────────────


def _cgroups() -> Iterator[tuple[Path, str, str, str]]:
    """This process's memory groups and those around them, with their file names."""
    root = Path("/sys/fs/cgroup")
    try:
        lines = Path("/proc/self/cgroup").read_text().splitlines()
    except OSError:
        lines = []
    paths = {kinds: path for _, kinds, path in (line.split(":", 2) for line in lines)}
    old = next((path for kinds, path in paths.items() if "memory" in kinds.split(",")), "/")
    for base, path, *names in (
        (root, paths.get("", "/"), "memory.max", "memory.current", "inactive_file"),
        (
            *(root / "memory", old, "memory.limit_in_bytes"),
            *("memory.usage_in_bytes", "total_inactive_file"),
        ),
    ):
        # In a container the path can be the host's. The root is then the container's own.
        group = base / path.lstrip("/")
        for folder in (group, *group.parents):
            yield folder, names[0], names[1], names[2]
            if folder == base:
                break


def memory_use() -> tuple[int, int] | None:
    """Bytes in use and the bytes at which to give the copy up. None: not known."""
    groups = []
    for folder, limit, used, inactive in _cgroups():
        with suppress(OSError, ValueError):
            text = (folder / limit).read_text().strip()
            lines = (folder / "memory.stat").read_text().splitlines()
            facts = dict(line.split() for line in lines)
            # The kernel frees file pages nobody uses before it ends a process.
            now = int((folder / used).read_text()) - int(facts.get(inactive, 0))
            groups.append((now, 1 << 63 if text == "max" else int(text)))
    # A number near 2**63 is no limit, too.
    found = [(now, int(most * CUTOFF_SHARE)) for now, most in groups if most < 1 << 60]
    if found:
        # The first group is the server's own. Those around it count other services as well.
        # The one with the least room decides.
        return min((groups[0][0], CUTOFF), *found, key=lambda use: use[1] - use[0])
    # No container limit: the machine's own memory.
    with suppress(OSError, ValueError, KeyError):
        lines = Path("/proc/meminfo").read_text().splitlines()
        sizes = {name: int(rest.split()[0]) * 1024 for name, rest in (x.split(":") for x in lines)}
        total = sizes["MemTotal"]
        return total - sizes["MemAvailable"], int(total * CUTOFF_SHARE)
    return None


class Keeper:
    """Keeps one database's copy current, on a thread of its own."""

    def __init__(self, db: Any) -> None:
        self._db = weakref.ref(db)
        self._url: str = db._url
        self.copy: Copy | None = None
        # Why there is no copy.
        self.reason = "loading"
        self.stopping = threading.Event()
        self._old: Callable[[], Copy | None] = lambda: None
        self._newest: list[tuple] = []
        self._changed_at = self._overflowed_at = 0.0
        self._retry_at = 0.0
        # A database keeps the sort order it was created with, so this never changes back.
        self._unsupported = False
        # Whether the copy has not been checked since it was built.
        self._unchecked = False
        self.thread = threading.Thread(target=self._run, name="search-copy", daemon=True)

    def stop(self) -> None:
        self.stopping.set()
        if self.thread.is_alive():
            self.thread.join(timeout=5.0)
        self._drop("loading")

    def _run(self) -> None:
        while not self.stopping.is_set():
            wait = POLL_SECONDS
            try:
                if not self.step(time.monotonic()):
                    return
            except Exception as exc:
                logger.warning("Decision word copy check failed: %s", type(exc).__name__)
                wait = QUIET_SECONDS
            self.stopping.wait(wait)

    def _drop(self, reason: str) -> None:
        # A search that still reads the old one keeps it mapped until it is done.
        if self.copy is not None:
            self._old = weakref.ref(self.copy)
        self.copy, self.reason = None, reason

    def step(self, now: float) -> bool:
        """Drop or build the copy if it is time to. False once the database is gone."""
        from mira.registry.search_words import ready

        db = self._db()
        if db is None:
            return False
        copy = self.copy
        newest: list[tuple] = []
        hopeless = False
        with db.reader() as reader, reader.transaction(snapshot=True):
            # Migration 049 leaves the change log out on PostgreSQL 12.
            ((logged, switch),) = reader.execute(
                "SELECT to_regclass('registry_search_memory') IS NOT NULL, "
                "(SELECT value FROM registry_split_state WHERE name = ?)",
                (ENABLED,),
            )
            enabled = logged and switch != 0
            indexed = enabled and ready(reader)
            reason = copy.check(reader)[0] if copy is not None and enabled else ""
            if enabled:
                newest = reader.execute(
                    "SELECT xid::text, object_id FROM registry_search_changes "
                    "ORDER BY xid DESC, object_id DESC LIMIT 1"
                )
                # A copy made now would be refused: a transaction has been open for longer
                # than changes are kept, or the database was restored from a dump.
                hopeless = reader.execute(
                    "SELECT pruned >= pg_snapshot_xmin(pg_current_snapshot()) "
                    "FROM registry_search_memory"
                ) == [(True,)]
        del copy  # So that a dropped copy is gone once no search reads it.
        if not enabled:
            self._drop("untracked" if switch != 0 else "disabled")
            return True
        if not indexed:
            return True
        memory = memory_use()
        if memory is None or memory[0] >= memory[1]:
            self._drop("memory_limit")
            return True
        unchecked, self._unchecked = self._unchecked, False
        if reason:
            if unchecked and reason in ("pruned", "overflow"):
                # The next one would probably be refused at once, too.
                self._retry_at = now + RETRY_SECONDS
            if reason == "overflow":
                self._changed_at = self._overflowed_at = now
                self._newest = newest
            # A new snapshot sees every published copy, unless the database is another one.
            self._drop("tracking" if reason == "snapshot" else reason)
        if self.copy is not None:
            return True
        if self.reason == "overflow":
            if newest != self._newest:
                self._newest, self._changed_at = newest, now
            quiet = now - self._changed_at >= QUIET_SECONDS
            if not quiet and now - self._overflowed_at < LONGEST_WAIT_SECONDS:
                return True
        if self._unsupported:
            self.reason = "sort_order"
            return True
        if now < self._retry_at or self._old() is not None:
            return True
        if hopeless:
            self.reason = "pruned"
            return True
        if memory[0] + MAX_BUILDER + MAX_COPY > memory[1]:
            self.reason = "memory_limit"
            return True
        failed = self._build()
        self._unsupported = failed == "sort_order"
        if failed:
            self.reason, self._retry_at = failed, now + RETRY_SECONDS
        return True

    def _build(self) -> str:
        """Build and publish a copy. Returns why there is none, or ""."""
        started = time.monotonic()
        with tempfile.TemporaryFile() as out:
            process = subprocess.Popen(
                [
                    *(sys.executable, "-P", "-c"),
                    "from mira.registry.search_postings import main; main()",
                    *(str(out.fileno()), str(os.getpid())),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                pass_fds=(out.fileno(),),
            )
            failed = ""
            try:
                assert process.stdin is not None
                # Not an argument: every user of the machine can read those.
                with suppress(BrokenPipeError), process.stdin as pipe:
                    pipe.write(self._url.encode())
                while process.poll() is None and not failed:
                    memory = memory_use()
                    if self.stopping.wait(0.2) or time.monotonic() - started > BUILD_SECONDS:
                        failed = "loading"
                    elif memory is None or memory[0] >= memory[1]:
                        failed = "memory_limit"
            finally:
                if process.poll() is None:
                    process.kill()
                code = process.wait()
            if not failed and code:
                failed = _REFUSALS.get(code, "error")
            if failed:
                if not self.stopping.is_set():
                    logger.warning("Decision word copy not built: %s", failed)
                return failed
            copy = Copy(out)
        self.copy, self._unchecked = copy, True
        logger.info(
            "Decision word copy built in %.1fs: %d decisions, %d words, %.0f MiB",
            time.monotonic() - started,
            copy.decisions,
            copy.words,
            copy.size / _MIB,
        )
        return ""


_KEEPERS: weakref.WeakKeyDictionary[Any, Keeper] = weakref.WeakKeyDictionary()


def start(db: Any) -> Callable[[], None]:
    """Keep a copy for ``db`` until the returned function is called."""
    if not db.postgres or not db.can_write:
        return lambda: None
    keeper = _KEEPERS[db] = Keeper(db)
    keeper.thread.start()
    return keeper.stop


# ── the builder process ───────────────────────────────────────────────


class _Refused(Exception):
    """No copy can be made now. ``code`` tells the server why."""

    code: int


class _TooLarge(_Refused):
    code = 3


class _Untracked(_Refused):
    code = 4


class _SortOrder(_Refused):
    code = 5


def main() -> None:
    """Build one copy into the open file named by the first argument."""
    import resource

    from mira.db import naming

    with suppress(OSError):
        os.nice(10)
    with suppress(OSError, ValueError):
        resource.setrlimit(resource.RLIMIT_DATA, (MAX_BUILDER, MAX_BUILDER))
    parent = int(sys.argv[2])
    worked = time.process_time()

    def rest() -> None:
        nonlocal worked
        if time.process_time() - worked >= _SLICE:
            if os.getppid() != parent:
                sys.exit(1)
            time.sleep(_SLICE)
            worked = time.process_time()

    try:
        with os.fdopen(int(sys.argv[1]), "wb") as out, naming.job("search-copy"):
            build(sys.stdin.read(), out, rest)
    except _Refused as exc:
        sys.exit(exc.code)
    except MemoryError:
        sys.exit(_TooLarge.code)
    except Exception as exc:
        # The type only: a message can hold a row or the server's address.
        sys.stderr.write(f"Decision word copy: {type(exc).__name__}\n")
        sys.exit(1)


def build(url: str, out: BinaryIO, rest: Callable[[], None] = lambda: None) -> None:
    """Read the word index in one snapshot, write the copy, then publish its id."""
    from mira.db.postgres import connect

    ids: list[bytes] = []
    postings: dict[str, array] = {}
    about: dict[str, Any] = {"id": uuid.uuid4().hex}
    conn = connect(url)
    try:
        with conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            # Before the first query, which takes the snapshot.
            conn.execute(_LOCK)
            # Read in the order of the primary key. A sort would write it all to disk.
            for setting in ("enable_seqscan", "enable_sort", "enable_hashagg", "jit"):
                conn.execute(f"SET LOCAL {setting} = off")
            conn.execute("SET LOCAL statement_timeout = 0")
            row = conn.execute(
                f"SELECT pg_current_snapshot()::text, {_TRACKING}, "
                "d.datcollate, COALESCE(to_jsonb(d) ->> 'datlocprovider', 'c') "
                "FROM pg_database d WHERE d.datname = current_database()"
            ).fetchone()
            about["snapshot"], about["tracking"], collation, provider = row
            if (about["tracking"] or "").count(":A") != len(_TRIGGERS):
                raise _Untracked("the word index is not tracked")
            # In some languages the words from "c" to "czzz" are not those that start
            # with "c", and the SQL reads such a range.
            if provider != "c" or not re.match(r"(C|POSIX|en_[A-Z]{2})(\.|$)", collation):
                raise _SortOrder("the database's sort order is not supported")
            with conn.cursor(name="search_copy") as rows:
                rows.itersize = 500
                rows.execute(
                    f"SELECT object_id, string_agg(word, ' ') FROM {WORDS} "  # noqa: S608
                    "GROUP BY object_id ORDER BY object_id"
                )
                for number, (object_id, words) in enumerate(rows):
                    ids.append(object_id.encode())
                    for word in words.split(" "):
                        held = postings.get(word)
                        if held is None:
                            if not _WORD.fullmatch(word):
                                raise RuntimeError("an index row is not a word")
                            held = postings[word] = array("I")
                        held.append(number)
                    rest()
        _write(out, ids, postings, about, rest)
        # Committed only now, so a search that sees this row sees all the copy holds.
        conn.execute(
            "INSERT INTO registry_search_copies (id, made_at) VALUES (%s, %s)",
            (about["id"], time.time()),
        )
    finally:
        conn.close()


def _write(
    out: BinaryIO,
    ids: list[bytes],
    postings: dict[str, array],
    about: dict[str, Any],
    rest: Callable[[], None],
) -> None:
    """The postings, then the tables that find them, then ``about`` and its length."""
    size, at = 0, {}

    def add(data: bytes) -> None:
        nonlocal size
        # Every part starts at a multiple of eight.
        data += bytes(-len(data) % 8)
        size += len(data)
        if size > MAX_COPY:
            raise _TooLarge
        out.write(data)

    def table(name: str, data: bytes) -> None:
        at[name] = size
        add(data)

    def ends(texts: Sequence[bytes]) -> bytes:
        found = array("I", [0])
        for text in texts:
            found.append(found[-1] + len(text))
        return found.tobytes()

    words = sorted(postings)
    places = array("Q")
    for word in words:
        held = postings.pop(word)
        # A common word is one bit per decision; the lowest bit of its place says so.
        # Reading a list costs more per decision, so the bits may take twice its size.
        common = len(held) * 64 >= len(ids)
        places.append(size | common)
        if common:
            bits = bytearray((len(ids) + 7) // 8)
            for number in held:
                bits[number >> 3] |= 1 << (number & 7)
            add(bytes(bits))
        else:
            # An odd list is padded with its last number, which changes nothing.
            add((held + held[-1:] if len(held) % 2 else held).tobytes())
        rest()
    places.append(size)
    table("postings", places.tobytes())
    spelled = [word.encode() for word in words]
    table("word_ends", ends(spelled))
    table("word_text", b"".join(spelled))
    table("id_ends", ends(ids))
    table("id_text", b"".join(ids))
    # The rows came in the database's order, which is not always that of the bytes.
    table("id_order", array("I", sorted(range(len(ids)), key=ids.__getitem__)).tobytes())
    tail = json.dumps({**about, "at": at, "decisions": len(ids), "words": len(words)}).encode()
    out.write(tail + len(tail).to_bytes(8, "little"))
    out.flush()
