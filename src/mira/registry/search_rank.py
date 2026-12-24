"""Relevance ranking for word searches of decisions (MCP ``search_decisions``).

A natural question such as "show decision titles linked to the decision page
instead of ids" should put the record about that first, not a record that
happens to contain "page" and "show". So:

* Common English words are dropped from the query, and each remaining word is
  reduced to a stem ("imports" -> "import", "linked" -> "link").
* A stem matches a word of the record that starts with it, never the inside of
  a word: "ask" matches "asked" but not "task".
* Rarer words weigh more (inverse document frequency), and a word in the
  title weighs twice a word elsewhere.
* A record needs two matched words, or every word of a one-word query, or one
  rare word. One common word alone does not make the list.
* At an equal score a person's record ranks above an agent's (the same rule as
  ``is_person_record``), then higher confidence, then newer, then id.

SQL still picks the candidates (any stem as a substring); this module only
filters and orders them, so it works the same on SQLite, Postgres and MySQL.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

# Candidates read for one ranked search. SQL orders them by how many stems
# appear as substrings first, so the cut keeps the strongest candidates.
CANDIDATE_CAP = 1000
# A word in this share of the records or fewer is rare enough to match alone.
RARE_SHARE = 0.02
RARE_MIN = 2
TITLE_WEIGHT = 2.0

_WORD = re.compile(r"[a-z0-9]+")

# Function words that carry no topic. Negations ("no", "not", "never") stay:
# in a decision they are the point.
STOPWORDS = frozenset(
    [
        "a",
        "about",
        "above",
        "after",
        "again",
        "against",
        "all",
        "also",
        "am",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "because",
        "been",
        "before",
        "being",
        "below",
        "between",
        "both",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "doing",
        "down",
        "during",
        "each",
        "even",
        "ever",
        "every",
        "few",
        "for",
        "from",
        "further",
        "get",
        "gets",
        "got",
        "had",
        "has",
        "have",
        "having",
        "he",
        "her",
        "here",
        "hers",
        "herself",
        "him",
        "himself",
        "his",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "itself",
        "just",
        "let",
        "lets",
        "like",
        "me",
        "more",
        "most",
        "much",
        "must",
        "my",
        "myself",
        "now",
        "of",
        "off",
        "on",
        "once",
        "only",
        "or",
        "other",
        "our",
        "ours",
        "ourselves",
        "out",
        "over",
        "own",
        "per",
        "please",
        "same",
        "she",
        "should",
        "so",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "theirs",
        "them",
        "themselves",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "to",
        "too",
        "under",
        "until",
        "up",
        "upon",
        "us",
        "very",
        "was",
        "way",
        "we",
        "were",
        "what",
        "when",
        "where",
        "whether",
        "which",
        "while",
        "who",
        "whom",
        "whose",
        "why",
        "will",
        "with",
        "within",
        "would",
        "yet",
        "you",
        "your",
        "yours",
        "yourself",
        "yourselves",
    ]
)

# Longest first. A suffix is removed only when at least three letters remain.
# Every stem is a prefix of the word it came from, so the word still matches
# its own text: ``policies`` -> ``polic``, ``applied`` -> ``appl``.
_SUFFIXES = (
    "ations",
    "ation",
    "ings",
    "ing",
    "ies",
    "ied",
    "ers",
    "es",
    "ed",
    "ly",
    "s",
)
# ``es`` is a suffix of its own only after these endings (``caches``, ``boxes``);
# elsewhere only the ``s`` goes (``notes`` -> ``note``, ``files`` -> ``file``).
_ES_AFTER = ("s", "x", "z", "ch", "sh")
# Plurals in ``ies`` whose singular ends in ``ie``, not ``y``: only the ``s`` goes,
# so ``series`` stays ``serie`` and never matches ``service``.
_NOT_Y_PLURAL = frozenset({"cookies", "movies", "series", "species"})


def stem(word: str) -> str:
    """A prefix that matches the word's other forms: ``linked`` -> ``link``."""
    for suffix in _SUFFIXES:
        if not word.endswith(suffix) or len(word) - len(suffix) < 3:
            continue
        base = word[: -len(suffix)]
        if suffix == "es" and not base.endswith(_ES_AFTER):
            return word[:-1]
        if suffix == "ly" and (len(base) < 4 or word.endswith("ply")):
            # ``apply``, ``reply``, ``early``: not adverbs, and too short a prefix.
            continue
        if suffix == "ies" and word in _NOT_Y_PLURAL:
            continue
        return base
    return word


def query_terms(query: str) -> list[str]:
    """The query's distinct stems, in order, without common words.

    A query of only common words keeps its words, so it still searches.
    """
    words = _WORD.findall(str(query or "").lower())
    content = [w for w in words if w not in STOPWORDS] or words
    return list(dict.fromkeys(stem(w) for w in content))


def words(text: str) -> set[str]:
    return set(_WORD.findall(str(text or "").lower()))


class _Stems(dict[str, frozenset[str]]):
    """Word -> the query stems it starts with, worked out once for each word.

    The candidates of one search share most of their words, so testing every stem
    against every word of every candidate repeats the same few tests.
    """

    def __init__(self, terms: Iterable[str]) -> None:
        super().__init__()
        self._terms = tuple(terms)

    def __missing__(self, word: str) -> frozenset[str]:
        found = self[word] = frozenset(t for t in self._terms if word.startswith(t))
        return found

    def of(self, words: Iterable[str]) -> set[str]:
        return set().union(*map(self.__getitem__, words))


@dataclass(frozen=True)
class Candidate:
    """One record's readable text and tie-break fields."""

    id: str
    title: str
    text: str
    person: bool
    confidence: float
    created_at: float


def rank(candidates: Iterable[Candidate], terms: list[str], total: int) -> list[str]:
    """Ids of the candidates that qualify, most relevant first.

    ``total`` is how many records the search could have matched with no words;
    it sets how rare each word is.
    """
    rows = list(candidates)
    if not terms:
        return [c.id for c in rows]
    stems = _Stems(terms)
    parsed = []
    for c in rows:
        in_title = stems.of(words(c.title))
        parsed.append((c, in_title, in_title | stems.of(words(c.text))))
    counts = Counter(t for _, _, found in parsed for t in found)
    df = {t: counts[t] for t in terms}
    total = max(int(total), len(rows), 1)
    rare_df = max(RARE_MIN, int(RARE_SHARE * total))
    idf = {t: math.log((total + 1) / (df[t] + 0.5)) + 0.1 for t in terms}
    need = min(2, len(terms))
    scored = []
    for c, in_title, found in parsed:
        matched = [t for t in terms if t in found]
        if not matched:
            continue
        if len(matched) < need and not any(df[t] <= rare_df for t in matched):
            continue
        score = sum(idf[t] * (TITLE_WEIGHT if t in in_title else 1.0) for t in matched)
        scored.append((-round(score, 6), 0 if c.person else 1, -c.confidence, -c.created_at, c.id))
    scored.sort()
    return [row[-1] for row in scored]
