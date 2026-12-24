"""The words of a decision that one reader may read, for ranking a word search.

The word index (``search_words``) holds every word of a decision, including a
person's words that a bot's text quotes or copies. Counting those would let a
search confirm them: they would move a result, add one, or change the count.
So the ranking asks here, for each match it is about to keep, what is left once
``wording`` has hidden what this reader may not read.

Hiding is slow and few decisions hide anything, so a cheap one-sided test
clears most of them, and ``wording.Redactor`` decides the rest. There is one
hiding rule, and it lives in ``wording``.

Answers are kept in memory, one per reader and decision. An answer is either
``None`` (nothing is hidden) or the words that reader may read: never a hidden
word. It is used only while the decision's text, the texts linked to it and
every person's private wording are what they were (``HandRuns.mark``, brought
up to date from the database by each search).
"""

from __future__ import annotations

import re
import threading
import weakref
from collections import OrderedDict
from collections.abc import Iterable
from typing import Any

from mira.registry import wording as _wording

_WORD = re.compile(r"[a-z0-9]+")
# Answers kept for each database, the most recently used ones.
KEPT = 20_000

# A decision's readable words: those in a title, and all of them.
Words = tuple[str, str]
_LOCK = threading.Lock()
_KEPT: weakref.WeakKeyDictionary[Any, OrderedDict] = weakref.WeakKeyDictionary()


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
        key = getattr(self.db, "wording_cache_key", None) or self.db
        with _LOCK:
            kept = _KEPT.setdefault(key, OrderedDict())
            known = {i: kept.get((self.viewer.identities, i)) for i in infos}
        out: dict[str, Words | None] = {}
        fresh = {}
        for object_id, info in infos.items():
            state = (self.mark, redactor.fingerprint(info))
            entry = known[object_id]
            if entry is None or entry[0] != state:
                shown = redactor.searchable(info)
                answer = (
                    None
                    if shown is None
                    else (_distinct(shown[0]), _distinct([*shown[0], *shown[1]]))
                )
                entry = (state, answer)
                fresh[object_id] = entry
            out[object_id] = entry[1]
        with _LOCK:
            # A change while this ran may have been seen in part: keep nothing.
            if self.runs.current(self.mark):
                for object_id, entry in fresh.items():
                    kept[(self.viewer.identities, object_id)] = entry
            for object_id in infos:
                if (self.viewer.identities, object_id) in kept:
                    kept.move_to_end((self.viewer.identities, object_id))
            while len(kept) > KEPT:
                kept.popitem(last=False)
        return out
