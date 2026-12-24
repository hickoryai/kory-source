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
shares a word run with the decision. Each search brings the private wording up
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

logger = logging.getLogger(__name__)

_WORD = re.compile(r"[a-z0-9]+")
# Answers kept for each database, the most recently used ones: those that serve
# many readers, and those of one reader whose own words are in the decision.
KEPT_SHARED = 100_000
KEPT_OWN = 20_000
_WARM_BATCH = 250

# A decision's readable words: those in a title, and all of them.
Words = tuple[str, str]


class _Kept:
    """The kept answers of one database.

    An entry is ``(mark, text, answer, typists)``: the private wording and the
    texts it was made from, and whose words may be in the decision.
    """

    def __init__(self) -> None:
        self.shared: OrderedDict[str, tuple] = OrderedDict()
        self.own: OrderedDict[tuple, tuple] = OrderedDict()


_LOCK = threading.Lock()
_KEPT: weakref.WeakKeyDictionary[Any, _Kept] = weakref.WeakKeyDictionary()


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
        self._changed: dict[int, _wording.ChangedRuns | None] = {}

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
        nobody = _wording.Redactor(self.db, _wording.NOBODY, index=self.runs.for_nobody())
        infos = nobody.load(ids)
        with _LOCK:
            kept = _KEPT.setdefault(self._key(), _Kept())
            known = {i: kept.shared.get(i) for i in infos}
        shared: dict[str, tuple] = {}
        mine: dict[str, Any] = {}
        for object_id, info in infos.items():
            text = nobody.fingerprint(info)
            entry = self._current(known[object_id], info, text)
            if entry is None:
                if nobody.hides_nothing(info):
                    entry = (self.mark, text, None, frozenset())
                else:
                    entry = (self.mark, text, _answer(nobody, info), nobody.typists(info))
            shared[object_id] = entry
            if any(self.viewer.typed(who) for who in entry[3]):
                mine[object_id] = info
        out = {object_id: entry[2] for object_id, entry in shared.items()}
        own = self._own(kept, mine, shared) if mine else {}
        out.update((object_id, entry[2]) for (_, object_id), entry in own.items())
        with _LOCK:
            if self.runs.follows(self.mark):
                _store(kept.shared, shared, KEPT_SHARED)
                _store(kept.own, own, KEPT_OWN)
        return out

    def _own(self, kept: _Kept, infos: dict[str, Any], shared: dict[str, tuple]) -> dict:
        """Answers for decisions that hold this reader's own words."""
        redactor = _wording.Redactor(self.db, self.viewer, index=self.runs)
        who = self.viewer.identities
        with _LOCK:
            known = {i: kept.own.get((who, i)) for i in infos}
        out = {}
        for object_id, info in infos.items():
            _, text, _, typists = shared[object_id]
            entry = self._current(known[object_id], info, text)
            if entry is None:
                entry = (self.mark, text, _answer(redactor, info), typists)
            out[(who, object_id)] = entry
        return out

    def _key(self) -> Any:
        return getattr(self.db, "wording_cache_key", None) or self.db

    def _current(self, entry: tuple | None, info: Any, text: int) -> tuple | None:
        """``entry`` if it still holds, as of the private wording this reader has."""
        if entry is None or entry[1] != text:
            return None
        if entry[0] == self.mark:
            return entry
        if entry[0] not in self._changed:
            self._changed[entry[0]] = self.runs.changed_since(entry[0])
        changed = self._changed[entry[0]]
        if changed is None or changed.touch(info):
            return None
        return (self.mark, *entry[1:])


def _answer(redactor: _wording.Redactor, info: Any) -> Words:
    titles, texts = redactor.searchable(info)
    return _distinct(titles), _distinct([*titles, *texts])


def _store(answers: OrderedDict, used: dict, most: int) -> None:
    for key, entry in used.items():
        answers[key] = entry
        answers.move_to_end(key)
    while len(answers) > most:
        answers.popitem(last=False)


def warm(db: Any) -> None:
    """Check every decision once, newest first, using at most about half of one core."""
    with db.reader() as reader:
        ids = [
            row[0]
            for row in reader.execute(
                "SELECT id FROM registry_decisions ORDER BY created_at DESC LIMIT ?", (KEPT_SHARED,)
            )
        ]
    runs = None
    for start in range(0, len(ids), _WARM_BATCH):
        began = time.monotonic()
        with db.reader() as reader:
            # The answers say which private wording they are from, and a search
            # looks at what changed since, so it need not be read for each batch.
            if runs is None or not runs.follows(runs.mark):
                runs = _wording.hand_index(reader, _wording.NOBODY)
            Reader(reader, _wording.NOBODY, runs).words(ids[start : start + _WARM_BATCH])
        time.sleep(time.monotonic() - began)


def warm_in_background(db: Any) -> None:
    """``warm`` on a thread of its own, so it never takes one that requests share."""

    def run() -> None:
        try:
            warm(db)
        except Exception:  # noqa: BLE001 - a search checks what this did not reach
            logger.info("Stopped checking decisions for hidden words early", exc_info=True)

    threading.Thread(target=run, name="readable-words", daemon=True).start()
