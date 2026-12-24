"""The words of a decision that one reader may read, for ranking a word search.

The word index (``search_words``) holds every word of a decision, including a
person's words that a bot's text quotes or copies. Counting those would let a
search confirm them: they would move a result, add one, or change the count.
So the ranking asks here, for each match it is about to keep, what is left once
``wording`` has hidden what this reader may not read.

Hiding is slow and few decisions hide anything, so a cheap one-sided test
clears most of them, and ``wording.Redactor`` decides the rest. There is one
hiding rule, and it lives in ``wording``.

Answers are kept in memory. A decision that hides nothing from anyone has one
answer for every reader. Any other has one for each reader: the words that
reader may read, never a hidden word. An answer is used only while the
decision's text and the texts linked to it are what they were, and no private
wording that changed since shares a word run with the decision. Each search
brings the private wording up to date from the database first
(``wording.hand_index``).

A server that starts goes through every decision once in the background
(``warm``), so the searches after a release find the first kind of answer kept.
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
# Answers kept for each database, the most recently used ones: decisions that
# hide nothing from anyone, and what one reader may read of any other.
KEPT_CLEAR = 100_000
KEPT = 20_000
_WARM_BATCH = 250

# A decision's readable words: those in a title, and all of them.
Words = tuple[str, str]


class _Kept:
    """The kept answers of one database. An entry is ``(mark, text, answer)``."""

    def __init__(self) -> None:
        self.clear: OrderedDict[str, tuple] = OrderedDict()
        self.readers: OrderedDict[tuple, tuple] = OrderedDict()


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

    def __init__(self, db: Any, viewer: _wording.Viewer) -> None:
        self.db = db
        self.viewer = viewer
        self.runs = _wording.hand_index(db, viewer)
        self.mark = self.runs.mark
        self._changed: dict[int, frozenset | None] = {}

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
        redactor = _wording.Redactor(self.db, self.viewer, index=self.runs)
        infos = redactor.load(ids)
        who = self.viewer.identities
        with _LOCK:
            kept = _KEPT.setdefault(self._key(), _Kept())
            known = {i: kept.clear.get(i) or kept.readers.get((who, i)) for i in infos}
        used = {}
        for object_id, info in infos.items():
            text = redactor.fingerprint(info)
            entry = self._current(known[object_id], info, text)
            if entry is None:
                answer = None
                if not redactor.hides_nothing(info):
                    titles, texts = redactor.searchable(info)
                    answer = (_distinct(titles), _distinct([*titles, *texts]))
                entry = (self.mark, text, answer)
            used[object_id] = entry
        self._keep(kept, used)
        return {object_id: entry[2] for object_id, entry in used.items()}

    def check(self, ids: Iterable[str]) -> None:
        """Keep an answer for each decision that hides nothing from anyone."""
        redactor = _wording.Redactor(self.db, self.viewer, index=self.runs)
        used = {
            object_id: (self.mark, redactor.fingerprint(info), None)
            for object_id, info in redactor.load(ids).items()
            if redactor.hides_nothing(info)
        }
        with _LOCK:
            kept = _KEPT.setdefault(self._key(), _Kept())
        self._keep(kept, used)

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
        if changed is None or _wording.shares_run(info, changed):
            return None
        return (self.mark, text, entry[2])

    def _keep(self, kept: _Kept, used: dict[str, tuple]) -> None:
        who = self.viewer.identities
        with _LOCK:
            # A change while this ran may have been seen in part: keep nothing.
            if not self.runs.current(self.mark):
                return
            for object_id, entry in used.items():
                if entry[2] is None:
                    kept.clear[object_id] = entry
                    kept.clear.move_to_end(object_id)
                    kept.readers.pop((who, object_id), None)
                else:
                    kept.readers[(who, object_id)] = entry
                    kept.readers.move_to_end((who, object_id))
                    kept.clear.pop(object_id, None)
            for answers, most in ((kept.clear, KEPT_CLEAR), (kept.readers, KEPT)):
                while len(answers) > most:
                    answers.popitem(last=False)


def warm(db: Any) -> None:
    """Check every decision once, newest first, using at most about half of one core."""
    with db.reader() as reader:
        ids = [
            row[0]
            for row in reader.execute(
                "SELECT id FROM registry_decisions ORDER BY created_at DESC LIMIT ?", (KEPT_CLEAR,)
            )
        ]
    for start in range(0, len(ids), _WARM_BATCH):
        began = time.monotonic()
        with db.reader() as reader:
            Reader(reader, _wording.NOBODY).check(ids[start : start + _WARM_BATCH])
        time.sleep(time.monotonic() - began)


def warm_in_background(db: Any) -> None:
    """``warm`` on a thread of its own, so it never takes one that requests share."""

    def run() -> None:
        try:
            warm(db)
        except Exception:  # noqa: BLE001 - a search checks what this did not reach
            logger.info("Stopped checking decisions for hidden words early", exc_info=True)

    threading.Thread(target=run, name="readable-words", daemon=True).start()
