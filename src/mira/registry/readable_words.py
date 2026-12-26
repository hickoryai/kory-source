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
(``warm``), so the searches after a release find most answers kept.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import weakref
from collections import OrderedDict
from collections.abc import Iterable
from typing import Any

from mira.registry import wording as _wording
from mira.registry.search_words import Timer

logger = logging.getLogger(__name__)

_WORD = re.compile(r"[a-z0-9]+")
# Answers kept for each database, the most recently used ones: those that serve
# many readers, and those of one reader whose own words are in the decision. The
# first holds one for each decision, so it has to stay well above their number: a
# search reads the texts of every match that has none. It only bounds the memory.
KEPT_SHARED = 300_000
KEPT_OWN = 20_000
_WARM_BATCH = 250

# A decision's readable words: those in a title, and all of them.
Words = tuple[str, str]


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
        # Decisions whose shared answer made room for others, for the log only.
        self.pushed_out: OrderedDict[str, None] = OrderedDict()

    def missing(self, known: dict[str, tuple | None], stamps: dict, found: dict) -> dict[str, int]:
        """How many of ``known`` have no answer in ``found``, by reason."""
        why = dict.fromkeys(("new", "pushed_out", "no_stamp", "stamp", "wording"), 0)
        for object_id, entry in known.items():
            if object_id in found:
                continue
            stamp = stamps.get(object_id)
            if entry is None:
                why["pushed_out" if object_id in self.pushed_out else "new"] += 1
            elif stamp is None:
                why["no_stamp"] += 1
            else:
                why["wording" if entry[4] == stamp else "stamp"] += 1
        return {f"missing_{reason}": count for reason, count in why.items()}


_LOCK = threading.Lock()
_KEPT: weakref.WeakKeyDictionary[Any, _Kept] = weakref.WeakKeyDictionary()
# Set to end the background pass that runs for a database.
_WARMING: weakref.WeakKeyDictionary[Any, threading.Event] = weakref.WeakKeyDictionary()


def _distinct(texts: Iterable[str]) -> str:
    text = " ".join(t for t in texts if t).replace(_wording.HIDDEN, " ")
    return " ".join(dict.fromkeys(_WORD.findall(text.lower())))


class Reader:
    """What one reader may read. Make it before the search's snapshot begins.

    The private-wording index is shared by every reader and follows the newest
    rows, so it must not be brought up to date from inside an older snapshot.
    """

    def __init__(
        self, db: Any, viewer: _wording.Viewer, runs: _wording.HandRuns | None = None
    ) -> None:
        self.db = db
        self.viewer = viewer
        self.runs = runs or _wording.hand_index(db, viewer)
        self.mark = self.runs.mark
        self.timer = Timer()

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
        ids = list(dict.fromkeys(ids))
        # Before any text is read: a write in between leaves the answer an old
        # stamp, so the next search reads the record again.
        with self.timer.part("stamps"):
            stamps = _wording.text_stamps(self.db, ids)
        nobody = _wording.Redactor(self.db, _wording.NOBODY, index=self.runs.for_nobody())
        with _LOCK:
            kept = _KEPT.setdefault(self._key(), _Kept())
            known = {i: kept.shared.get(i) for i in ids}
        with self.timer.part("kept"):
            shared = self._unchanged(known, stamps)
        with _LOCK:
            missing, stored = kept.missing(known, stamps, shared), len(kept.shared)
        with self.timer.part("texts"):
            infos = nobody.load(i for i in ids if i not in shared)
        self.timer.add(kept=len(shared), read=len(infos), **missing)
        # Not added up: a search asks here more than once.
        self.timer.counts["stored"] = stored
        with self.timer.part("check"):
            for object_id, info in infos.items():
                text, stamp = nobody.fingerprint(info), stamps.get(object_id)
                entry = self._current(known.get(object_id), info, text, stamp)
                if entry is None:
                    if nobody.hides_nothing(info):
                        entry = (self.mark, text, None, (), stamp)
                    else:
                        typists = nobody.typists(info)
                        entry = (self.mark, text, _answer(nobody, info), typists, stamp)
                shared[object_id] = entry
        mine = [i for i, e in shared.items() if any(self.viewer.typed(who) for who in e[3])]
        out = {object_id: entry[2] for object_id, entry in shared.items()}
        own = self._own(kept, mine, infos, stamps) if mine else {}
        out.update((object_id, entry[2]) for (_, object_id), entry in own.items())
        with _LOCK:
            if self.runs.follows(self.mark):
                for object_id in shared:
                    kept.pushed_out.pop(object_id, None)
                gone = _store(kept.shared, shared, KEPT_SHARED)
                _store(kept.pushed_out, dict.fromkeys(gone), KEPT_SHARED)
                _store(kept.own, own, KEPT_OWN)
        return out

    def _own(self, kept: _Kept, ids: list[str], infos: dict[str, Any], stamps: dict) -> dict:
        """Answers for decisions that hold this reader's own words."""
        redactor = _wording.Redactor(self.db, self.viewer, index=self.runs)
        who = self.viewer.identities
        with _LOCK:
            known = {i: kept.own.get((who, i)) for i in ids}
        out = self._unchanged(known, stamps)
        rest = [i for i in ids if i not in out]
        infos = infos | redactor.load(i for i in rest if i not in infos)
        for object_id in rest:
            if (info := infos.get(object_id)) is None:
                continue  # deleted since the shared answer was checked
            text, stamp = redactor.fingerprint(info), stamps.get(object_id)
            entry = self._current(known[object_id], info, text, stamp)
            out[object_id] = entry or (self.mark, text, _answer(redactor, info), (), stamp)
        return {(who, object_id): entry for object_id, entry in out.items()}

    def _unchanged(self, known: dict[str, tuple | None], stamps: dict) -> dict[str, tuple]:
        """The kept answers whose stamp says that none of their texts changed.

        Where private wording changed since, only the decision's own texts are
        read, to look for the changed word runs in them.
        """
        out: dict[str, tuple] = {}
        look: dict[str, tuple] = {}
        for object_id, entry in known.items():
            stamp = stamps.get(object_id)
            if entry is None or stamp is None or entry[4] != stamp:
                continue
            if entry[0] == self.mark:
                out[object_id] = entry
            elif self.runs.changed_since(entry[0]) is not None:
                look[object_id] = entry
        for object_id, info in _wording.Store(self.db).infos(look).items():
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


def _store(answers: OrderedDict, used: dict, most: int) -> list:
    """Keep ``used`` as the most recent. Returns the keys that made room for them."""
    for key, entry in used.items():
        answers[key] = entry
        answers.move_to_end(key)
    return [answers.popitem(last=False)[0] for _ in range(len(answers) - most)]


def warm(db: Any, stop: threading.Event | None = None) -> None:
    """Check every decision once, newest first, using at most about half of one core.

    Ends early when ``stop`` is set."""
    with db.reader() as reader:
        ids = [
            row[0]
            for row in reader.execute(
                "SELECT id FROM registry_decisions ORDER BY created_at DESC LIMIT ?", (KEPT_SHARED,)
            )
        ]
    runs = None
    started = time.monotonic()
    for start in range(0, len(ids), _WARM_BATCH):
        if stop is not None and stop.is_set():
            return
        began = time.monotonic()
        with db.reader() as reader:
            # The answers say which private wording they are from, and a search
            # looks at what changed since, so it need not be read for each batch.
            if runs is None or not runs.follows(runs.mark):
                runs = _wording.hand_index(reader, _wording.NOBODY)
            Reader(reader, _wording.NOBODY, runs).words(ids[start : start + _WARM_BATCH])
        time.sleep(time.monotonic() - began)
    logger.info(
        "Checked %d decisions for hidden words in %.0fs", len(ids), time.monotonic() - started
    )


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
