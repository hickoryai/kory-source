"""The words of a decision that one reader may read, for ranking a word search.

The word index (``search_words``) holds every word of a decision, including a
person's words that a bot's text quotes or copies. Counting those would let a
search confirm them: they would move a result, add one, or change the count.
So the ranking asks here, for each match it is about to keep, what is left once
``wording`` has hidden what this reader may not read.

Hiding is slow and few decisions hide anything, so a cheap one-sided test
clears most of them, and ``wording.Redactor`` decides the rest. There is one
hiding rule, and it lives in ``wording``.

Answers are kept in memory, one for each decision that serves every reader who
typed none of the words in it. Someone who did has an answer of their own. An
answer is ``None`` (nothing is hidden) or the words those readers may read:
never a hidden word. It is used only while the decision's text and the texts
linked to it are what they were, and no private wording that changed since
shares a word run with the decision. On PostgreSQL one statement tells that for
every match of a search, from the versions of the stored rows and without
reading any text. Elsewhere the texts are read again and compared. Each search brings the private wording up
to date from the database first (``wording.hand_index``).

A server that starts goes through every decision once in the background
(``warm``), so the searches after a release find most answers kept. It also
prepares the answers of those whose words are in a decision, as their agents
ask for them.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import weakref
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from functools import partial
from typing import Any, NamedTuple

from mira.registry import wording as _wording
from mira.registry.search_words import Timer
from mira.registry.side_reads import SideReads

logger = logging.getLogger(__name__)

_WORD = re.compile(r"[a-z0-9]+")
# Answers kept for each database, the most recently used ones: those that serve
# many readers, and those of one reader whose own words are in the decision. The
# first holds one for each decision, so it has to stay well above their number: on
# PostgreSQL a search reads the texts only of matches that have none or changed.
# Elsewhere it reads them for every match. It only bounds the memory.
KEPT_SHARED = 300_000
KEPT_OWN = 20_000
_WARM_BATCH = 500
# The longest that ``warm`` waits for lookups in each batch, so it ends however many run.
_GIVE_WAY_SECONDS = 2.0
# How often a pass that waits for lookups looks whether it was told to end.
_STOP_CHECK_SECONDS = 0.05
# A search that checks at least this many decisions reads their stamps beside other rows,
# in two halves, and also the texts of those with no kept answer if they are as many. For
# fewer that takes longer than it saves.
_AHEAD_MIN = 200
# The search has this lock already, from finding its matches. A schema change that waits for
# it would make a side read wait as well, and the search would wait for that read. With this
# a side read fails at once, and the search repeats it on its own connection.
_LOCK_BESIDE = "LOCK TABLE registry_decisions IN ACCESS SHARE MODE NOWAIT"

# A decision's readable words: those in a title, and all of them.
Words = tuple[str, str]


class _Ahead(NamedTuple):
    """Reads that began for the next ``words``, and how to get each result."""

    ids: frozenset[str]
    stamps: list[Callable[[], dict[str, tuple]]]
    texts: Callable[[], dict[str, Any]] | None


class _Kept:
    """The kept answers of one database.

    An entry is ``(mark, text, answer, typists, stamp)``: the private wording and
    the texts it was made from, whose words may be in the decision, and the stored
    versions of those texts (``wording.text_stamps``). It holds only tuples,
    strings and numbers, which the garbage collector need not visit.
    """

    def __init__(self) -> None:
        self.shared: OrderedDict[str, tuple] = OrderedDict()
        self.own: OrderedDict[tuple, tuple] = OrderedDict()


_LOCK = threading.Lock()
_KEPT: weakref.WeakKeyDictionary[Any, _Kept] = weakref.WeakKeyDictionary()
# Set to end the background pass that runs for a database.
_WARMING: weakref.WeakKeyDictionary[Any, threading.Event] = weakref.WeakKeyDictionary()


class _Lookups:
    """The lookups that run now, which ``warm`` gives way to.

    Both need the interpreter. While the pass works, each statement of a lookup waits for
    it again before it can use its rows.
    """

    def __init__(self) -> None:
        self._none_runs = threading.Condition()
        self._running = 0

    @contextmanager
    def running(self) -> Iterator[None]:
        with self._none_runs:
            self._running += 1
        try:
            yield
        finally:
            with self._none_runs:
                self._running -= 1
                if not self._running:
                    self._none_runs.notify_all()

    def wait(self, seconds: float, stop: threading.Event | None = None) -> float:
        """Wait until none runs, at most ``seconds``. Returns what is left of them.

        One that began before this thread woke up counts as well. Once ``stop`` is set
        nothing is left, so the caller waits no more.
        """
        if seconds <= 0 or not self._running:
            return seconds
        until = time.monotonic() + seconds
        with self._none_runs:
            while self._running and (left := until - time.monotonic()) > 0:
                if stop is not None:
                    if stop.is_set():
                        return 0.0
                    left = min(left, _STOP_CHECK_SECONDS)
                self._none_runs.wait(left)
        return max(0.0, until - time.monotonic())


LOOKUPS = _Lookups()


class _Stopped(Exception):
    """``warm`` was told to end in the middle of a batch.

    An error, so the connection it had is closed and not used again with changed settings.
    """


def _end_if(stop: threading.Event | None) -> None:
    if stop is not None and stop.is_set():
        raise _Stopped


def _distinct(texts: Iterable[str]) -> str:
    text = " ".join(t for t in texts if t).replace(_wording.HIDDEN, " ")
    return " ".join(dict.fromkeys(_WORD.findall(text.lower())))


class Reader:
    """What one reader may read. Make it before the search's snapshot begins.

    The private-wording index is shared by every reader and follows the newest
    rows, so it must not be brought up to date from inside an older snapshot.
    """

    def __init__(
        self,
        db: Any,
        viewer: _wording.Viewer,
        runs: _wording.HandRuns | None = None,
    ) -> None:
        self.db = db
        self.viewer = viewer
        self.runs = runs or _wording.hand_index(db, viewer)
        self.mark = self.runs.mark
        self.timer = Timer()
        self._ahead: _Ahead | None = None
        # Seconds that this reader may still wait for lookups, and what tells it to end.
        # Only ``warm`` sets them.
        self.patience = 0.0
        self.stop: threading.Event | None = None

    def _give_way(self) -> None:
        self.patience = LOOKUPS.wait(self.patience, self.stop)
        _end_if(self.stop)

    def ahead(self, ids: list[str], side: SideReads) -> None:
        """Begin to read what ``words`` needs for ``ids``, in the open snapshot.

        That is their stamps, and the texts of those with no kept answer, as on a server
        that has just started. The caller reads other rows of the same decisions meanwhile.
        """
        self._ahead = None
        if len(ids) < _AHEAD_MIN or not self.db.postgres:
            return
        with _LOCK:
            kept = _KEPT.setdefault(self._key(), _Kept())
            unknown = [i for i in ids if i not in kept.shared]
        middle = len(ids) // 2
        halves = [ids[:middle], ids[middle:]]
        self._ahead = _Ahead(
            frozenset(ids),
            [side.begin(partial(self._read_stamps, ids=half)) for half in halves],
            # Not in halves too: that would take the last free thread from the words.
            side.begin(partial(self._read_texts, ids=unknown))
            if len(unknown) >= _AHEAD_MIN
            else None,
        )

    def _read_stamps(self, db: Any, ids: list[str]) -> dict[str, tuple]:
        with self.timer.part("stamps"):
            self._lock_beside(db)
            return _wording.text_stamps(db, ids)

    def _read_texts(self, db: Any, ids: list[str]) -> dict[str, Any]:
        with self.timer.part("texts"):
            self._lock_beside(db)
            return _wording.Redactor(db, _wording.NOBODY, index=self.runs.for_nobody()).load(ids)

    def _lock_beside(self, db: Any) -> None:
        if db is not self.db:
            db.execute(_LOCK_BESIDE)

    def _begun(self, ids: list[str]) -> _Ahead | None:
        """What ``ahead`` began, if that was for ``ids``. Each is used once."""
        begun, self._ahead = self._ahead, None
        return begun if begun is not None and begun.ids.issuperset(ids) else None

    def recount(self, rows: list[dict]) -> list[dict]:
        """``search_words`` candidates with only the words this reader may read."""
        shown = self.words([row["id"] for row in rows])
        out = []
        for row in rows:
            words = shown.get(row["id"])
            if words is not None:
                titles, everywhere = (set(text.split()) for text in words)
                row = {
                    **row,
                    "title_words": [w for w in row["title_words"] if w in titles],
                    "words": [w for w in row["words"] if w in everywhere],
                }
            out.append(row)
        return out

    def words(self, ids: Iterable[str]) -> dict[str, Words | None]:
        """Each decision's readable words, or ``None`` when nothing in it is hidden."""
        kept, shared, infos, stamps = self._shared(list(dict.fromkeys(ids)))
        mine = [i for i, e in shared.items() if any(self.viewer.typed(who) for who in e[3])]
        out = {object_id: entry[2] for object_id, entry in shared.items()}
        own: dict[tuple, tuple] = {}
        if mine:
            with _LOCK:
                known = {i: kept.own.get(self._own_key(i)) for i in mine}
            answers = self._own(known, infos, stamps)
            out.update((object_id, entry[2]) for object_id, entry in answers.items())
            own = {self._own_key(object_id): entry for object_id, entry in answers.items()}
        with _LOCK:
            if self.runs.follows(self.mark):
                _store(kept.shared, shared, KEPT_SHARED)
                _store(kept.own, own, KEPT_OWN)
        return out

    def _shared(self, ids: list[str]) -> tuple[_Kept, dict[str, tuple], dict[str, Any], dict]:
        """The answers that serve every reader, with the texts and stamps read for them."""
        # Before any text is read: a write in between leaves the answer an old
        # stamp, so the next search reads the record again. What ``ahead`` began reads
        # one snapshot, which no write can come between.
        begun = self._begun(ids)
        if begun is None:
            stamps = self._read_stamps(self.db, ids)
        else:
            stamps = {i: stamp for result in begun.stamps for i, stamp in result().items()}
        nobody = _wording.Redactor(self.db, _wording.NOBODY, index=self.runs.for_nobody())
        with _LOCK:
            kept = _KEPT.setdefault(self._key(), _Kept())
            known = {i: kept.shared.get(i) for i in ids}
        with self.timer.part("kept"):
            shared = self._unchanged(known, stamps)
        self.timer.add(kept=len(shared))
        read = begun.texts() if begun and begun.texts else {}
        # It may have read more than ``ids``, and another search may have kept an answer since.
        infos = {i: read[i] for i in ids if i in read and i not in shared}
        if rest := [i for i in ids if i not in shared and i not in infos]:
            self._give_way()
            infos |= self._read_texts(self.db, rest)
        self.timer.add(read=len(infos))
        with self.timer.part("check"):
            for object_id, info in infos.items():
                self._give_way()
                text, stamp = nobody.fingerprint(info), stamps.get(object_id)
                entry = self._current(known.get(object_id), info, text, stamp)
                if entry is None:
                    if nobody.hides_nothing(info):
                        entry = (self.mark, text, None, (), stamp)
                    else:
                        typists = nobody.typists(info)
                        entry = (self.mark, text, _answer(nobody, info), typists, stamp)
                shared[object_id] = entry
        return kept, shared, infos, stamps

    def _own_key(self, object_id: str) -> tuple:
        return (self.viewer.identities, self.viewer.is_agent), object_id

    def _own(
        self, known: dict[str, tuple | None], infos: dict[str, Any], stamps: dict
    ) -> dict[str, tuple]:
        """Answers for decisions that hold this reader's own words, from those ``known``."""
        redactor = _wording.Redactor(self.db, self.viewer, index=self.runs)
        out = self._unchanged(known, stamps, infos)
        rest = [i for i in known if i not in out]
        _end_if(self.stop)
        # Apart from ``infos``, which may hold a whole batch that many readers share.
        loaded = redactor.load(i for i in rest if i not in infos)
        for object_id in rest:
            _end_if(self.stop)
            if (info := infos.get(object_id) or loaded.get(object_id)) is None:
                continue  # deleted since the shared answer was checked
            text, stamp = redactor.fingerprint(info), stamps.get(object_id)
            entry = self._current(known[object_id], info, text, stamp)
            out[object_id] = entry or (self.mark, text, _answer(redactor, info), (), stamp)
        return out

    def prepare(
        self, ids: list[str], runs_of: Callable[[_wording.Viewer], _wording.HandRuns]
    ) -> None:
        """Keep the answers about ``ids`` before a search asks, the most wanted first.

        Those are the shared ones, and as far as there is room those of the agents of
        everyone whose words are in a decision. The stamps and texts are read once for all.
        """
        _end_if(self.stop)
        kept, shared, infos, stamps = self._shared(ids)
        _end_if(self.stop)
        with _LOCK:
            _end_if(self.stop)
            if self.runs.follows(self.mark):
                _store(kept.shared, shared, KEPT_SHARED, self.stop)
            wanted = self._typed_in(kept, shared, ids, self.stop)
        stale = [
            i
            for _, i, seen in wanted
            if i not in infos and (seen is None or seen[0] != self.mark or seen[4] != stamps.get(i))
        ]
        _end_if(self.stop)
        infos |= _wording.Redactor(self.db, _wording.NOBODY, index=self.runs).load(stale)
        theirs: dict[_wording.Viewer, dict[str, tuple | None]] = {}
        for viewer, object_id, seen in wanted:
            theirs.setdefault(viewer, {})[object_id] = seen
        readers = {}
        for viewer in theirs:
            _end_if(self.stop)
            readers[viewer] = Reader(self.db, viewer, runs_of(viewer))
            readers[viewer].stop = self.stop
        made = {v: readers[v]._own(known, infos, stamps) for v, known in theirs.items()}
        _end_if(self.stop)
        with _LOCK:
            # In the order of ``ids`` and not by reader: a search may have taken room.
            for viewer, object_id, seen in wanted:
                _end_if(self.stop)
                reader, entry = readers[viewer], made[viewer].get(object_id)
                if entry is not None and reader.runs.follows(reader.mark):
                    _store_spare(kept.own, reader._own_key(object_id), entry, seen, KEPT_OWN)

    @staticmethod
    def _typed_in(
        kept: _Kept, shared: dict[str, tuple], ids: list[str], stop: threading.Event | None
    ) -> list[tuple[_wording.Viewer, str, tuple | None]]:
        """Whose agents need an answer of their own about which of ``ids``, and the kept one.

        It names no more new answers than there is room for now, which saves work. A search
        may take that room meanwhile, so ``_store_spare`` decides which are kept.
        """
        out: list[tuple[_wording.Viewer, str, tuple | None]] = []
        room = KEPT_OWN - len(kept.own)
        for object_id in ids:
            _end_if(stop)
            entry = shared.get(object_id)
            for who in sorted({_wording.identity(name) for name in entry[3]}) if entry else ():
                if not who:
                    continue
                viewer = _wording.Viewer(frozenset({who}), is_agent=True)
                seen = kept.own.get(((viewer.identities, viewer.is_agent), object_id))
                if seen is None:
                    if room <= 0:
                        continue
                    room -= 1
                out.append((viewer, object_id, seen))
        return out

    def _unchanged(
        self, known: dict[str, tuple | None], stamps: dict, infos: dict[str, Any] | None = None
    ) -> dict[str, tuple]:
        """The kept answers whose stamp says that none of their texts changed.

        Where private wording changed since, only the decision's own texts are
        read, to look for the changed word runs in them. ``infos`` are read already.
        """
        out: dict[str, tuple] = {}
        look: dict[str, tuple] = {}
        for object_id, entry in known.items():
            _end_if(self.stop)
            stamp = stamps.get(object_id)
            if entry is None or stamp is None or entry[4] != stamp:
                continue
            if entry[0] == self.mark:
                out[object_id] = entry
            elif self.runs.changed_since(entry[0]) is not None:
                look[object_id] = entry
        _end_if(self.stop)
        had = {i: infos[i] for i in look if i in infos} if infos else {}
        read = _wording.Store(self.db).infos(i for i in look if i not in had)
        for object_id, info in (had | read).items():
            _end_if(self.stop)
            entry = self._current(look[object_id], info, look[object_id][1], stamps[object_id])
            if entry is not None:
                out[object_id] = entry
        return out

    def _key(self) -> Any:
        return getattr(self.db, "wording_cache_key", None) or self.db

    def _current(
        self, entry: tuple | None, info: Any, text: int, stamp: tuple | None
    ) -> tuple | None:
        """``entry`` if it still holds, as of the private wording this reader has."""
        if entry is None or entry[1] != text:
            return None
        if entry[0] == self.mark:
            return (*entry[:4], stamp)
        changed = self.runs.changed_since(entry[0])
        if changed is None or changed.touch(info):
            return None
        return (self.mark, *entry[1:4], stamp)


def _answer(redactor: _wording.Redactor, info: Any) -> Words:
    titles, texts = redactor.searchable(info)
    return _distinct(titles), _distinct([*titles, *texts])


def _store(
    answers: OrderedDict, used: dict, most: int, stop: threading.Event | None = None
) -> None:
    """Keep the ``used`` answers. Once ``stop`` is set it adds no more, but still keeps to ``most``."""
    for key, entry in used.items():
        if stop is not None and stop.is_set():
            break
        answers[key] = entry
        answers.move_to_end(key)
    while len(answers) > most:
        answers.popitem(last=False)


def _store_spare(
    answers: OrderedDict, key: tuple, entry: tuple, seen: tuple | None, most: int
) -> None:
    """Keep a prepared answer without undoing a search's. Call it with ``_LOCK`` held.

    It pushes none out, and replaces only the answer ``seen`` when the work began: a search
    may have kept a newer one since. It goes behind all others, so searches that need room
    later push it out first.
    """
    now = answers.get(key)
    if now is not None:
        if now is seen:
            answers[key] = entry
    elif len(answers) < most:
        answers[key] = entry
        answers.move_to_end(key, last=False)


@contextmanager
def _uncompiled(db: Any) -> Iterator[None]:
    """No JIT compilation on this pooled connection meanwhile, as on a search's own.

    Compiling the statement of ``wording.text_stamps`` takes longer than running it.
    """
    if not db.postgres:
        yield
        return
    [(before,)] = db.execute("SELECT current_setting('jit')")
    db.execute("SET jit = off")
    yield
    # After an error the pool closes the connection, so only success gets here.
    db.execute("SELECT set_config('jit', ?, false)", (before,))


def warm(db: Any, stop: threading.Event | None = None) -> None:
    """Check every decision once, newest first, using at most about half of one core.

    Where a decision holds somebody's words, also prepare the answer for their agents.
    Ends early when ``stop`` is set, also within a batch, whose answers are then not all kept.
    Until it is done, searches read texts themselves, so it
    rests only as long as that half of a core asks for. Waiting for the database uses none.
    Before each batch, before it reads texts and before it checks a decision, it also pauses
    while a lookup runs (``LOOKUPS``), up to ``_GIVE_WAY_SECONDS`` in each batch.
    """
    with db.reader() as reader:
        ids = [
            row[0]
            for row in reader.execute(
                "SELECT id FROM registry_decisions ORDER BY created_at DESC LIMIT ?", (KEPT_SHARED,)
            )
        ]
    runs = None
    typists: dict[_wording.Viewer, _wording.HandRuns] = {}

    def runs_of(viewer: _wording.Viewer) -> _wording.HandRuns:
        known = typists.get(viewer)
        if known is None or not known.follows(known.mark):
            known = typists[viewer] = _wording.hand_index(reader, viewer)
        return known

    for start in range(0, len(ids), _WARM_BATCH):
        patience = LOOKUPS.wait(_GIVE_WAY_SECONDS, stop)
        if stop is not None and stop.is_set():
            return
        began, used = time.monotonic(), time.thread_time()
        try:
            with db.reader() as reader, _uncompiled(reader):
                # The answers say which private wording they are from, and a search
                # looks at what changed since, so it need not be read for each batch.
                if runs is None or not runs.follows(runs.mark):
                    runs = _wording.hand_index(reader, _wording.NOBODY)
                batch = ids[start : start + _WARM_BATCH]
                pass_reader = Reader(reader, _wording.NOBODY, runs)
                pass_reader.patience, pass_reader.stop = patience, stop
                pass_reader.prepare(batch, runs_of)
        except _Stopped:
            return
        used = time.thread_time() - used
        rest = max(0.0, 2 * used - (time.monotonic() - began))
        if stop is None:
            time.sleep(rest)
        else:
            stop.wait(rest)


def warm_in_background(db: Any) -> None:
    """``warm`` on a thread of its own, so it never takes one that requests share.

    A pass that still runs for ``db`` ends, so two never work at once. The new one
    passes quickly over the answers that still hold.
    """
    stop = threading.Event()
    with _LOCK:
        before = _WARMING.get(db)
        _WARMING[db] = stop
    if before is not None:
        before.set()

    def run() -> None:
        try:
            warm(db, stop)
        except Exception:  # noqa: BLE001 - a search checks what this did not reach
            logger.info("Stopped checking decisions for hidden words early", exc_info=True)

    threading.Thread(target=run, name="readable-words", daemon=True).start()
