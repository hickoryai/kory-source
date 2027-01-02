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
from collections.abc import Iterable, Mapping, Sequence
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


class Stems(dict[str, int]):
    """Which stems a set of words matches, as one bit for each stem.

    Reading a word gives its bits. The same words come back in most records, so each is
    compared once. It is compared by looking up its own prefixes, so a long text costs no
    more for each word than a short one.
    """

    def __init__(self, terms: Sequence[str]) -> None:
        super().__init__()
        self._stems: dict[str, int] = {}
        for i, term in enumerate(terms):
            self._stems[term] = self._stems.get(term, 0) | 1 << i
        self._lengths = sorted({len(term) for term in terms})

    def __missing__(self, word: str) -> int:
        bits = 0
        for length in self._lengths:
            if length > len(word):
                break
            bits |= self._stems.get(word[:length], 0)
        self[word] = bits
        return bits

    def held(self, words: Iterable[str]) -> int:
        found = 0
        for word in words:
            found |= self[word]
        return found


@dataclass(frozen=True)
class Candidate:
    """One record's readable text and tie-break fields."""

    id: str
    title: str
    text: str
    person: bool
    confidence: float
    created_at: float


def rare_document_limit(total: int) -> int:
    """How many documents may use a word before it stops qualifying alone."""
    return max(RARE_MIN, int(RARE_SHARE * total))


def rank(
    candidates: Iterable[Candidate], terms: list[str], total: int, *, include_weak: bool = False
) -> list[str]:
    """Ids of the candidates that qualify, most relevant first.

    ``total`` is how many records the search could have matched with no words;
    it sets how rare each word is. A filing check keeps weak matches when it
    considers a sparse clue better than skipping a potentially conflicting rule.
    """
    rows = list(candidates)
    if not terms:
        return [c.id for c in rows]
    stems = Stems(terms)
    bits = {t: 1 << i for i, t in enumerate(terms)}
    parsed = []
    for c in rows:
        in_title = stems.held(words(c.title))
        parsed.append((c, in_title, in_title | stems.held(words(c.text))))
    df = {t: sum(1 for _, _, held in parsed if held & bits[t]) for t in terms}
    total = max(int(total), len(rows), 1)
    rare_df = rare_document_limit(total)
    idf = {t: math.log((total + 1) / (df[t] + 0.5)) + 0.1 for t in terms}
    need = min(2, len(terms))
    scored = []
    for c, in_title, held in parsed:
        matched = [t for t in terms if held & bits[t]]
        if not matched:
            continue
        if not include_weak and len(matched) < need and not any(df[t] <= rare_df for t in matched):
            continue
        score = sum(idf[t] * (TITLE_WEIGHT if in_title & bits[t] else 1.0) for t in matched)
        scored.append((-round(score, 6), 0 if c.person else 1, -c.confidence, -c.created_at, c.id))
    scored.sort()
    return [row[-1] for row in scored]


def split_words(text: str) -> list[str]:
    return _WORD.findall(text.lower())


# Words that only look like a form of another word.
_WHOLE_WORDS = frozenset(
    [
        "alias",
        "always",
        "atlas",
        "bias",
        "canvas",
        "collation",
        "embed",
        "foundation",
        "lens",
        "news",
        "this",
        "vacation",
    ]
)
# Plurals of words in ``u``. Other words in ``us`` are singular, such as ``status``.
_U_PLURALS = frozenset({"cpus", "gpus", "menus"})
# Forms that the rules would take to another word.
_IRREGULAR_FORMS = {
    "agreed": "agree",
    "decreed": "decree",
    "does": "do",
    "doing": "do",
    "freed": "free",
    "goes": "go",
    "going": "go",
    "guaranteed": "guarantee",
    "skied": "ski",
    "taxied": "taxi",
    "whizz": "whiz",
}
# Words that are another word without their last ``e``, such as ``local``.
_KEEP_E = frozenset(
    {"envelope", "humane", "locale", "morale", "paste", "range", "rationale", "unite"}
)
# What is left of ``pasted``, and of ``buses``, where the spelling alone gives the wrong word.
_IRREGULAR_BASES = {"past": "paste", "rang": "range", "unit": "unite", "bus": "bus", "gas": "gas"}
# One short syllable: ``planing`` comes from ``plane``, because ``plan`` gives ``planning``.
_SHORT = r"(?:[^aeiou]*qu|[^aeiouy]*|y)[aeiouy][^aeiouwxy]"
_SHORT_BASE = re.compile(_SHORT)
_SHORT_WITH_E = re.compile(_SHORT + "e")
_VOWEL = re.compile("[aeiouy]")
# An ending doubles the last letter of ``plan``. ``pass``, ``staff``, ``fuzz`` and ``call`` have
# their own double, and so have longer words made from one like ``call``, such as ``recall``.
# A few words in ``z`` do get a second one, such as ``quiz``. ``control``, ``patrol``,
# ``petrol`` and ``carol`` are not made from ``roll``.
_ADDED_DOUBLE = re.compile(r".*([^aeiouyflsz])\1|(?:bi|fe|(?:pre|re)?qui|spa|whi|wi)zz")
_OWN_LL = re.compile(
    r"(?:[^aeiou]*qu|[^aeiouy]*)[aeiouy]ll"
    "|.*(?:call|fill|grill|kill|pull|sell|spell|stall|still|tell|wall)"
    "|.*(?<!ca)(?<!cont)(?<!pat)(?<!pet)roll"
)


def _singular(word: str) -> str:
    if len(word) < 4 or not word.endswith("s") or word in _WHOLE_WORDS:
        return word
    if word.endswith("ss") or (word.endswith("us") and word not in _U_PLURALS):
        return word
    if word.endswith("ies") and len(word) > 4 and word not in _NOT_Y_PLURAL:
        return word[:-3] + "y"
    if word.endswith("es") and len(word) > 4 and word[:-2].endswith(_ES_AFTER):
        return _base(word[:-2])
    return word[:-1]


def _base(cut: str) -> str:
    """The word that lost its ending, without what the ending added or with what it took."""
    if cut in _IRREGULAR_BASES:
        return _IRREGULAR_BASES[cut]
    if _SHORT_BASE.fullmatch(cut):
        return cut + "e"
    added = cut.endswith("ll") and not _OWN_LL.fullmatch(cut)
    return cut[:-1] if len(cut) > 3 and (added or _ADDED_DOUBLE.fullmatch(cut)) else cut


def _uninflected(word: str) -> str:
    if word in _IRREGULAR_FORMS:
        return _IRREGULAR_FORMS[word]
    word = _singular(word)
    if word in _IRREGULAR_FORMS:  # ``goings``
        return _IRREGULAR_FORMS[word]
    if word in _WHOLE_WORDS:
        return word
    if word.endswith("ied") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith("ation") and len(word) > 7 and not word.endswith("station"):
        # ``rotation`` is from ``rotate``, and ``installation`` from ``install``.
        return word[:-3] if len(word) == 8 else _base(word[:-5])
    if word.endswith("ly") and len(word) > 5 and word[-3] not in "abiopu":
        return word[:-2]
    for suffix in ("ing", "ed"):
        base = word.removesuffix(suffix)
        if base == word or word.endswith("eed") or not _VOWEL.search(base):
            continue
        if len(base) > 2 or _SHORT_BASE.fullmatch(base):
            return _base(base)
    return word


def same_form(word: str) -> str:
    """A key that the forms of one word share: ``copy``, ``copies``, ``copied``, ``copying``.

    Unlike ``stem`` it need not be a prefix, so two words share it only if it is equal. A
    wrong match can hide a rare word behind a common one, so ``plan`` and ``plane`` differ.
    The rules are for English spelling, with a few listed exceptions. Irregular forms such
    as ``wrote`` stay apart, and a name with digits is never changed.
    """
    if not word.isalpha():
        return word
    base = _uninflected(word)
    if (
        len(base) > 3
        and base.endswith("e")
        and not base.endswith("ee")
        and base not in _KEEP_E
        and not _SHORT_WITH_E.fullmatch(base)
    ):
        return base[:-1]
    return base


def rank_passages(
    candidates: Iterable[Candidate],
    passages: Iterable[Sequence[str]],
    split: Mapping[str, tuple[list[str], list[str]]] | None = None,
) -> list[str]:
    """Fuse length-normalized word searches for individual passages of a filing.

    ``split`` has the ``split_words`` of each candidate's title and text, if the caller has them.
    """
    queries = list(dict.fromkeys(tuple(terms) for terms in passages if terms))
    rows = list(candidates)
    if not queries or not rows:
        return []
    terms = list(dict.fromkeys(term for query in queries for term in query))
    stems = Stems(terms)
    lengths = []
    matches = []
    for row in rows:
        title, body = split[row.id] if split else (split_words(row.title), split_words(row.text))
        lengths.append(len(title) + len(body))
        frequencies: dict[int, float] = {}
        for tokens, weight in ((body, 1.0), (title, TITLE_WEIGHT)):
            for token in tokens:
                bits = stems[token]
                while bits:
                    bit = bits & -bits
                    frequencies[bit] = frequencies.get(bit, 0) + weight
                    bits ^= bit
        matches.append(frequencies)

    # BM25 with weighted title occurrences. Build postings only for the query's stems.
    average = sum(lengths) / len(rows) or 1
    postings: dict[int, list[tuple[int, float]]] = {}
    for index, (length, frequencies) in enumerate(zip(lengths, matches, strict=True)):
        length_penalty = 1.2 * (0.25 + 0.75 * length / average)
        for bit, frequency in frequencies.items():
            postings.setdefault(bit, []).append((index, frequency / (frequency + length_penalty)))

    by_term = {}
    for i, term in enumerate(terms):
        found = postings.get(1 << i, [])
        rarity = math.log1p((len(rows) - len(found) + 0.5) / (len(found) + 0.5))
        by_term[term] = [(index, score * rarity) for index, score in found]

    fused: dict[int, float] = {}
    for query in queries:
        scores: dict[int, float] = {}
        for term in query:
            for index, score in by_term[term]:
                scores[index] = scores.get(index, 0) + score
        ordered = sorted(
            scores, key=lambda i: (-scores[i], -rows[i].confidence, -rows[i].created_at, rows[i].id)
        )
        for place, index in enumerate(ordered, 1):
            # A weak incidental match in several passages should not outweigh a
            # strong hit on the one sentence that actually proposes the behavior.
            fused[index] = fused.get(index, 0) + scores[index] / (60 + place)
    return [
        rows[i].id
        for i in sorted(
            fused, key=lambda i: (-fused[i], -rows[i].confidence, -rows[i].created_at, rows[i].id)
        )
    ]
