"""Whose words a decision's text is, and who may read them.

Every decision says what it is in plain words (``plain_title`` and
``plain_summary``) and keeps its original wording, which is exactly one of:

- ``hand_typed``: a person typed it. Only that person (``typed_by``) reads it,
  in every output: the dashboard, the REST API, the MCP tools, review prompts
  and comments, and the Work page. A person's own agent sessions act as that
  person (the token's ``owner`` claim) and read it too. Nobody else does.
- ``prompt_answer``: a person picked one of the options a bot's question
  offered. Everyone may read it. An answer typed into a free-text field is
  ``hand_typed``, and so is any answer whose stored form cannot show it was an
  offered option.
- ``bot_steering``: an LLM wrote it. Everyone may read it, with any of a
  person's own words it quotes or copies replaced by ``HIDDEN``.

Owner messages and signed-in session quotes forwarded as approval, a person's
quoted messages kept as decision evidence, and the
stored source text around them are hand-typed too, and are hidden the same way.

Until a plain title and summary are written, others see a neutral placeholder,
never the hand-typed wording. The same placeholders stand in for a plain title
or summary that hiding leaves with no readable words.

``Redactor.present`` applies this to any response payload, by the shape of the
records in it. ``classify_ids`` and ``classify_pending`` sort stored records
into the three kinds; an unclassified record reads as hand-typed with no typist,
which nobody may read.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
import unicodedata
import weakref
from array import array
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from heapq import merge
from typing import Any, NamedTuple

from mira.registry import tables as _tables
from mira.registry.answer_copy import SharedRow
from mira.registry.decision_evidence import OWNER_WORD_SOURCES, SIGNED_IN_SESSION_QUOTE

logger = logging.getLogger(__name__)

HAND_TYPED = "hand_typed"
PROMPT_ANSWER = "prompt_answer"
BOT_STEERING = "bot_steering"
WORDING_SOURCES = (HAND_TYPED, PROMPT_ANSWER, BOT_STEERING)

HIDDEN = "[their exact words are hidden]"
PLACEHOLDER_SUMMARY = "A plain summary has not been written yet."
# The record fields that carry its original wording.
WORDING_FIELDS = ("title", "summary", "body", "rationale", "alternatives")
# A run of this many words copied from a person's text, or the whole text when
# it is shorter (but at least MIN_WORDS), counts as their exact words.
COPIED_RUN = 6
MIN_WORDS = 3
# The session-history source label on a structured answer that was an offered option.
ANSWER_LABEL = "answer"
ANSWER_OPTION = "option"

# One quotation, line breaks included, and one run of ``>`` lines are each one passage.
_QUOTED = re.compile(r'"([^"]+?)"|“([^”]+?)”|(?<!\w)\x27([^\x27]+?)\x27(?!\w)|‘([^’]+?)’')
_QUOTE_MARKS = "\"'“‘"
_BLOCKQUOTE = re.compile(r"^[ \t]*>[^\n]*(?:\n[ \t]*>[^\n]*)*", re.M)
_WORD = re.compile(r"\S+")
_PUNCT = re.compile(r"[^\w]+")
_INNER_PUNCT = re.compile(r"[^\w\s]+")
_ASCII_PUNCT = bytes(i for i in range(128) if _INNER_PUNCT.match(chr(i)))
_PLAIN_ID = re.compile(r"[A-Za-z0-9_-]+")
_BATCH = 500
# Decisions whose stamps are read at once: a wide search checks 1,000 (``text_stamps``).
_STAMP_BATCH = 1000
# The attributions that say whose words a source holds (``Store.revisions``), as SQL.
# ``live_indexes`` has an index of only these rows, which a query must name the same way.
AUTHOR_ROLES = "'decision_author', 'source_account'"


def identity(value: Any) -> str:
    """A person's identity as ``typed_by`` stores it: trimmed, lower case."""
    text = str(value or "").strip().lower()
    if text.startswith("registry-actor:"):
        text = text[len("registry-actor:") :]
    return text


@dataclass(frozen=True)
class Viewer:
    """Who reads a response. Only ever derived from the session or a verified token."""

    identities: frozenset[str] = frozenset()
    is_agent: bool = False

    def typed(self, typed_by: str) -> bool:
        who = identity(typed_by)
        return bool(who) and who in self.identities


NOBODY = Viewer()


def viewer_for_user(user: Any) -> Viewer:
    """A signed-in dashboard account: its username (the email for Google sign-in)."""
    names = {identity(getattr(user, "username", "")), identity(getattr(user, "email", ""))}
    return Viewer(frozenset(n for n in names if n))


def viewer_for_actor(actor: Any) -> Viewer:
    """A verified registry token.

    An agent acts for the person its token's ``owner`` names, so it reads that
    person's words. An agent token with no owner reads nobody's. A person's
    token is that person (``sub``) and its ``owner``.
    """
    names = {identity(getattr(actor, "owner", ""))}
    human = getattr(actor, "is_human", False)
    if human:
        names.add(identity(getattr(actor, "sub", "")))
    return Viewer(frozenset(n for n in names if n), is_agent=not human)


def placeholder_title(row: Mapping[str, Any]) -> str:
    at = float(row.get("decided_at") or row.get("created_at") or 0)
    if at <= 0:
        return "A recorded decision"
    day = datetime.fromtimestamp(at, UTC)
    return f"A decision recorded on {day:%B} {day.day}, {day.year}"


# ── scrubbing a bot's text ───────────────────────────────────────────────


def _norm(word: str) -> str:
    return _PUNCT.sub("", word.casefold())


def _tokens(text: str) -> list[tuple[int, int, str]]:
    out = []
    for match in _WORD.finditer(text):
        norm = _norm(match.group())
        if norm:
            out.append((match.start(), match.end(), norm))
    return out


def _norms(text: str) -> list[str]:
    """The words ``_tokens`` finds, without their places. Many times faster."""
    # Bytes are much quicker to clear of punctuation, and most text is ASCII.
    if text.isascii():
        return text.encode().translate(None, _ASCII_PUNCT).lower().decode().split()
    return _INNER_PUNCT.sub("", text.casefold()).split()


def _runs_of(words: list[str], n: int) -> Iterator[tuple[str, ...]]:
    return zip(*(words[i:] for i in range(n)), strict=False)


Grams = dict[int, set[tuple[str, ...]]]


def grams_of(texts: Iterable[str], *, short: bool = True) -> Grams:
    """Word runs of ``texts`` that ``scrub`` hides: ``COPIED_RUN`` long, or the
    whole text when it is shorter (at least ``MIN_WORDS``) and ``short``."""
    grams: Grams = {}
    for source in texts:
        words = _norms(source or "")
        if len(words) < (MIN_WORDS if short else COPIED_RUN):
            continue
        n = min(COPIED_RUN, len(words))
        grams.setdefault(n, set()).update(
            tuple(words[i : i + n]) for i in range(len(words) - n + 1)
        )
    return grams


def scrub(text: str, hidden: Iterable[str] = (), index: Grams | HandRuns | None = None) -> str:
    """``text`` with quoted passages and copies of people's words replaced by ``HIDDEN``.

    A quoted passage (in quotation marks, or a ``>`` block quote) of at least
    ``MIN_WORDS`` words may be a person's words, so it goes. So does every run
    of ``COPIED_RUN`` words copied from one of ``hidden`` (the whole text when
    shorter) or found in ``index``, compared word by word without case or
    punctuation.
    """
    if not isinstance(text, str):
        return text
    return _mask(text, _hidden_spans(text, hidden, index))


# ``hide_quoted`` pairs the marks like brackets. The characters around a straight mark
# say whether it opens or closes. An apostrophe inside a word ("don't") does neither.
_MARK = re.compile(r"""(?P<slashes>(?<!\\)\\+)?(?P<mark>["'“”‘’])""")
# Scripts that put no space around a quotation: Thai to Myanmar, Khmer, and Chinese,
# Japanese and Korean with their later blocks. An apostrophe stands next to other letters.
_UNSPACED_CHAR = re.compile(
    r"[\u0e00-\u0eff\u1000-\u11ff\u1780-\u17ff\u3001-\ua4cf\uac00-\ud7ff\uf900-\ufaff"
    r"\uff66-\uffdc\U0001aff0-\U0001b2ff\U00020000-\U0003ffff]"
)
# An apostrophe that may stand for left-out letters: '90s, rock 'n' roll.
_SHORTENED = re.compile(r"(?:\d\ds?|n|em|til|tis|twas)\b", re.I)
# A block quote runs to the next blank line: Markdown also quotes the lines after a
# ``>`` line that have no ``>`` themselves.
_WHOLE_BLOCKQUOTE = re.compile(r"^[ \t]*>[^\n]*(?:\n[ \t]*\S[^\n]*)*", re.M)


class _Mark(NamedTuple):
    start: int
    end: int
    char: str  # the same for both ends of a passage
    escaped: bool
    role: str  # "open", "close", "either", or "short" for the apostrophe in ’90s
    apart: bool  # as a closing mark, may be a possessive, inches or feet instead
    vague: bool  # as either end, may be something else
    leads: bool  # stands where a passage starts. A right curly mark there may open one
    stuck: bool  # a right double mark after a word, which may open one if nothing else does
    unspaced_close: bool
    block: int  # the block quote it is in, or -1


def _is_word(char: str) -> bool:
    return char.isalnum() or char == "_"


def _quote_marks(text: str, blocks: Spans) -> list[_Mark]:
    out = []
    run = 0  # the end of the punctuation after the mark
    block = 0
    for match in _MARK.finditer(text):
        char, at = match["mark"], match.start("mark")
        # An even run of backslashes is written text. An odd one escapes the mark.
        escaped = len(match["slashes"] or "") % 2 == 1
        before = text[match.start() - 1 : match.start()]
        after = text[at + 1 : at + 2]
        run = max(run, at + 1)
        while run < len(text) and not _is_word(text[run]) and not text[run].isspace():
            run += 1
        unspaced = bool(_UNSPACED_CHAR.match(before) or _UNSPACED_CHAR.match(after))
        before_category = unicodedata.category(before) if before else ""
        # Combining marks can end a word. Closing and other punctuation can also
        # precede a closer, including sentence marks such as Myanmar ။ and Khmer ។.
        unspaced_close = _is_word(after) and (
            (unspaced and (_is_word(before) or before_category.startswith("M")))
            or (before_category in ("Pd", "Pe", "Pf", "Po") and bool(_UNSPACED_CHAR.match(after)))
        )
        role = _role(char, before, after, unspaced, _is_word(text[run : run + 1]))
        short = char in "'‘’" and bool(_SHORTENED.match(text, at + 1))
        # It may be an apostrophe ("'bout"), unless the word after it cannot start with one.
        outset = not before or before in "([{<" or before.isspace()
        leads = (outset and char in "”’") or (
            _is_word(after) and (char != "’" or unspaced or not _is_word(before))
        )
        stuck = char == "”" and _is_word(before) and not before.isdigit()
        leading = (
            char == "’"
            and _is_word(after)
            and not _is_word(before)
            and not _UNSPACED_CHAR.match(after)
        )
        if leading and short and outset:
            role = "short"
        if not role:
            continue
        while block < len(blocks) and blocks[block][1] <= at:
            block += 1
        apart = role != "open" and (
            leading
            or (char in "'’" and before in ("s", "S"))
            or (char in "\"'" and before.isdigit())
        )
        vague = short if role == "open" else apart or role == "either"
        inside = block < len(blocks) and blocks[block][0] <= at
        name = {"”": "“", "’": "‘"}.get(char, char)
        out.append(
            _Mark(
                at - escaped,
                at + 1,
                name,
                escaped,
                role,
                apart,
                vague,
                leads,
                stuck,
                unspaced_close,
                block if inside else -1,
            )
        )
    return out


def _role(char: str, before: str, after: str, unspaced: bool, word_follows: bool) -> str:
    """What the characters around a mark say it does. Empty for an apostrophe in a word."""
    if char in "“‘":
        return "open"
    if char == "”":
        return "close"
    if _is_word(before) and _is_word(after):
        if char != '"' and not unspaced:
            return ""
        if char == "’":
            return "close"
        return "either"
    if char == "’":
        return "close"
    space_before, space_after = not before or before.isspace(), not after or after.isspace()
    if not before or (not space_after and (before in "([{<" or (space_before and word_follows))):
        return "open"
    if _is_word(before) and (space_after or not unspaced):
        return "close"
    if before in ")]}>" and not _is_word(after):
        return "close"
    return "either"


class _Pairs(NamedTuple):
    spans: Spans
    # The opening mark of each passage that may go on, and the mark after which it may.
    doubtful: list[tuple[_Mark, _Mark]]
    left: list[_Mark]  # marks that are neither end of a passage


def _clean_pairs(marks: list[_Mark]) -> _Pairs | None:
    """The passages ``marks`` delimit, or None when they can be paired in another way."""
    spans: Spans = []
    doubtful: list[tuple[_Mark, _Mark]] = []
    left: list[_Mark] = []
    unclosed: list[_Mark] = []
    vague = False  # a passage may have gone on after the mark that closed it
    last = None
    for mark in marks:
        if mark.role == "short":
            if not unclosed:
                left.append(mark)
            continue
        last = mark
        if mark.role == "open" or (mark.role == "either" and not unclosed):
            if vague and (mark.vague or mark.role == "either"):
                return None
            unclosed.append(mark)
        elif unclosed:
            opening = unclosed.pop()
            if opening.block != mark.block:
                return None
            outer = unclosed[0] if unclosed else opening
            if mark.vague:
                vague = True
                doubtful.append((outer, outer))
            elif mark.leads or (opening.leads and opening.char in "'‘"):
                # This one may open a passage: it is before a word, or the opening mark may
                # be an apostrophe.
                doubtful.append((outer, mark))
            if not unclosed:
                spans.append((opening.start, mark.end))
        elif vague or not (mark.apart or (not spans and mark.char != '"')):
            return None
        else:
            left.append(mark)
    if unclosed and (len(unclosed) > 1 or unclosed[0] != last or last.role != "open"):
        return None
    return _Pairs(spans, doubtful, left + unclosed)


def _may_close(mark: _Mark) -> bool:
    """A straight mark before a word may still close, unless it stands for left-out letters.

    A left curly mark may close at a word boundary without spaces or before punctuation.
    """
    if mark.role == "open":
        if mark.char in "“‘":
            return not mark.leads or mark.unspaced_close
        return not mark.vague
    return mark.role != "short"


def _may_open(mark: _Mark) -> bool:
    return mark.role != "close" or not mark.apart or mark.leads


def _sure_loose_close(mark: _Mark) -> bool:
    return _may_close(mark) and not mark.apart and not (mark.role == "open" and mark.leads)


def _right_curly_reach(
    left: list[_Mark],
    marks: list[_Mark],
    *,
    plain: Sequence[_Mark] = (),
    plain_loose: Sequence[_Mark] = (),
) -> Spans:
    """What the right curly marks in ``left`` may open. People also open a passage with them.

    A loose closer normally ends the passage. If it could be a possessive or there
    is no loose closer, a mark borrowed from another pair may end the passage.
    """
    opening = [m for m in left if m.role in ("close", "short") and (m.leads or m.stuck)]
    if not opening:
        return []
    openers = set(opening)
    loose = [*left, *plain_loose]
    # A paired plain mark can also end an escaped passage. It changes which marks
    # may open another passage without becoming a loose endpoint itself.
    in_order = merge(left, plain, key=lambda mark: mark.start) if plain else iter(left)
    may_borrow = []
    # Keep both possible states when a mark can have two readings.
    outside, inside = True, False
    for mark in in_order:
        opens = mark in openers
        closes = _sure_loose_close(mark)
        if opens:
            if mark.leads or outside:
                may_borrow.append(mark)
            if closes:
                outside, inside = inside, outside or (mark.leads and inside)
            else:
                outside, inside = False, True
        elif inside and closes:
            outside = True
            # A plain mark can close an escaped passage or be part of its text.
            inside = mark.escaped != left[0].escaped
    last = max((m.start for m in loose if _sure_loose_close(m)), default=-1)
    borrowed_end = [m for m in may_borrow if m.start >= last and not m.apart]
    return _whole_reach(opening, loose) + _whole_reach(borrowed_end, marks)


def _whole_reach(opening: Iterable[_Mark], closing: Iterable[_Mark]) -> Spans:
    """One span from the first of ``opening`` to the last of ``closing`` that may close it."""
    first = next(iter(opening), None)
    if first is None:
        return []
    ends = [m.end for m in closing if m.start > first.start and _may_close(m)]
    return [(first.start, max(ends))] if ends else []


def hide_quoted(text: str) -> str:
    """``text`` with every quoted passage replaced by ``HIDDEN``, however short.

    For public text with no known words to compare it to, where ``scrub`` would
    leave a quotation of fewer than ``MIN_WORDS`` words. Marks that pair in one way hide
    just what they quote. Otherwise all from the first to the last mark of that kind is
    hidden, as any of it could be part of a quotation.
    """
    blocks = [match.span() for match in _WHOLE_BLOCKQUOTE.finditer(text)]
    spans = list(blocks)
    marks = _quote_marks(text, blocks)
    for char in {m.char for m in marks}:
        plain = [m for m in marks if m.char == char and not m.escaped]
        escaped = [m for m in marks if m.char == char and m.escaped]
        plain_pairs, escaped_pairs = _clean_pairs(plain), _clean_pairs(escaped)
        if plain_pairs is None:
            spans += _whole_reach(filter(_may_open, plain), plain)
            loose = plain
        else:
            spans += plain_pairs.spans
            spans += _right_curly_reach(plain_pairs.left, plain)
            # An "either" mark may close an escaped passage, not open the plain one it is in.
            unpaired = set(plain_pairs.left)
            loose = [m for m in plain if m.role == "either" or m in unpaired]
        if escaped_pairs is None:
            spans += _whole_reach(filter(_may_open, escaped), escaped + plain)
            continue
        spans += escaped_pairs.spans
        # A plain mark after it may close an escaped passage that has no sure end,
        last = max((m.start for m in loose if _may_close(m)), default=-1)
        doubtful = [(m, after) for m, after in escaped_pairs.doubtful if after.start < last]
        spans += _whole_reach([m for m, _ in doubtful], escaped + loose)
        # and so may one that a clear plain passage seems to use, if its own end is unclear,
        spans += _whole_reach([m for m, after in doubtful if after is m], escaped + plain)
        # or one that no escaped mark closes.
        left = escaped_pairs.left
        spans += _whole_reach([m for m in left if not m.apart], plain)
        spans += _right_curly_reach(left, escaped + plain, plain=plain, plain_loose=loose)
        # What looks like a possessive may open one, if the plain mark is not one too.
        spans += _whole_reach([m for m in left if m.apart], [m for m in loose if not m.apart])
    return _mask(text, _merged(spans))


Spans = list[tuple[int, int]]


def _holds(known: set[tuple[str, ...]] | HandRuns, runs: Iterable[tuple[str, ...]]) -> bool:
    """False only when none of ``runs`` is in ``known``. Far cheaper than placing them."""
    if isinstance(known, HandRuns):
        return known.may_hold(runs)
    return not known.isdisjoint(runs)


def _hidden_spans(
    text: str,
    hidden: Iterable[str] = (),
    index: Grams | HandRuns | None = None,
    *,
    hidden_grams: Grams | None = None,
    include_unattributed_quotes: bool = True,
) -> Spans:
    """The parts of ``text`` that ``scrub`` hides, in order and not overlapping.

    ``hidden_grams`` is the ``grams_of`` the hidden texts, for a caller that looks
    for them in several texts. It takes the place of ``hidden``.
    """
    if not text.strip():
        return []
    spans: Spans = []
    if include_unattributed_quotes:
        for match in _QUOTED.finditer(text):
            inner = next(g for g in match.groups() if g is not None)
            if len(_tokens(inner)) >= MIN_WORDS:
                spans.append(match.span())
        for match in _BLOCKQUOTE.finditer(text):
            if len(_tokens(match.group())) >= MIN_WORDS:
                spans.append(match.span())
    norms = _norms(text)
    # The record's own hidden texts and the corpus index are looked up side by
    # side: copying the corpus index into a union per call costs its whole size.
    own = grams_of(hidden) if hidden_grams is None else hidden_grams
    lookups = [*own.items(), *(index or {}).items()]
    if lookups and any(_holds(known, _runs_of(norms, n)) for n, known in lookups):
        tokens = _tokens(text)
        words = [t[2] for t in tokens]
        covered = [False] * len(tokens)
        for n, known in lookups:
            for i in range(len(tokens) - n + 1):
                if tuple(words[i : i + n]) in known:
                    for j in range(i, i + n):
                        covered[j] = True
        i = 0
        while i < len(tokens):
            if covered[i]:
                j = i
                while j + 1 < len(tokens) and covered[j + 1]:
                    j += 1
                spans.append((tokens[i][0], tokens[j][1]))
                i = j + 1
            else:
                i += 1
    return _merged(spans)


def _merged(spans: Spans) -> Spans:
    out: Spans = []
    for start, end in sorted(spans):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def _mask(text: str, spans: Spans) -> str:
    out, last = [], 0
    for start, end in spans:
        out.append(text[last:start])
        out.append(HIDDEN)
        last = end
    out.append(text[last:])
    return "".join(out)


# (position in the title, the same position in the text, length) of each word
_Start = list[tuple[int, int, int]]


def _start_of(title: str, text: str) -> _Start:
    """How the words of ``title`` line up with the start of ``text``, else empty.

    Whitespace is ignored, and the last word of ``title`` may be cut short.
    """
    words: _Start = []
    rest = _WORD.finditer(text)
    cut = False
    for match in _WORD.finditer(title):
        word, whole = match.group(), next(rest, None)
        if cut or whole is None or not whole.group().startswith(word):
            return []
        cut = whole.group() != word
        words.append((match.start(), whole.start(), len(word)))
    return words


def _spans_in_start(words: _Start, spans: Spans) -> Spans:
    """Where ``spans`` of a text fall in the title that ``words`` lines up with it.

    ``spans`` are in order, so the first one past the title ends the search.
    """
    out: Spans = []
    if not words:
        return out
    _, last, size = words[-1]
    for begin, end in spans:
        if begin >= last + size:
            break
        held = [
            (at + max(begin - source, 0), at + min(end - source, size))
            for at, source, size in words
            if begin < source + size and end > source
        ]
        if held:
            out.append((held[0][0], held[-1][1]))
    return out


def _title_spans(title: str, texts: Iterable[str], spans_of: Callable[[str], Spans]) -> Spans:
    """Find direct matches and matches in the full text a title was cut from."""
    spans = list(spans_of(title))
    for text in texts:
        words = _start_of(title, text)
        if words:
            spans += _spans_in_start(words, spans_of(text))
    return spans


# ── what is stored ───────────────────────────────────────────────────────


def _marks(n: int) -> str:
    return ", ".join("?" for _ in range(n))


def _id_list(ids: list[str]) -> tuple[str, list[str]]:
    """``ids`` for an ``IN`` list, and what to bind.

    Record ids are inlined: hundreds of bound values take a server longer to
    plan than the read itself. Only letters, digits, ``_`` and ``-`` are
    inlined, so a literal cannot end early. Any other id binds the whole list.
    """
    if all(_PLAIN_ID.fullmatch(i) for i in ids):
        return ", ".join(f"'{i}'" for i in ids), []
    return _marks(len(ids)), ids


def _chunks(values: list[str], size: int = _BATCH) -> Iterator[list[str]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _strings(raw: Any) -> list[str]:
    """A stored ``alternatives`` value as its strings, whatever JSON it holds."""
    if not raw:
        return []
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        value = raw
    if isinstance(value, list):
        return [v for v in value if isinstance(v, str) and v]
    if isinstance(value, str):
        return [value] if value else []
    # A number, a boolean or an object: keep the stored text itself.
    return [raw] if isinstance(raw, str) else []


# Every person's hand-typed wording, as word runs, for hiding unlinked copies
# of it. One index per database, shared by every reader, brought up to date
# row by row: a request after a write reads only the rows that changed.
_INDEX_LOCK = threading.Lock()
# ``wording_source NOT IN ('bot_steering', 'prompt_answer')``, written as ranges
# so the (wording_source, id) index finds the hand rows without reading the
# bot rows, which are most of the table. Any collation orders the two names
# the same way, so the ranges cover every other value.
_HAND_ROWS = (
    "(wording_source < 'bot_steering' OR (wording_source > 'bot_steering' "
    "AND wording_source < 'prompt_answer') OR wording_source > 'prompt_answer')"
)
# Every hand row is read again at least this often, whatever the stamp says: a
# change the stamp and row signatures cannot see (same lengths, no updated_at) is
# caught within this long. The read starts in the background at _INDEX_REFRESH,
# so a reader waits for it only when it has not finished by _INDEX_TTL.
_INDEX_TTL = 300.0
_INDEX_REFRESH = 240.0
# Changes to the private wording remembered, so kept answers they cannot touch stay.
_CHANGES = 500
_STAMP_SQL = (
    "SELECT COUNT(*), COALESCE(MAX(updated_at), 0), COALESCE(SUM(LENGTH(typed_by) "
    "+ LENGTH(wording_source) + LENGTH(title) + LENGTH(summary) + LENGTH(body) "
    "+ LENGTH(rationale) + LENGTH(alternatives)), 0) "
    f"FROM registry_decisions WHERE {_HAND_ROWS}"
)
# A row's signature: its typist, kind, write time and the length of each text,
# all as the database reports them, so a stored signature compares equal.
_SIGNATURE = (
    "typed_by, wording_source, updated_at, LENGTH(title), LENGTH(summary), LENGTH(body), "
    "LENGTH(rationale), LENGTH(alternatives)"
)
_TEXTS = "title, summary, body, rationale, alternatives"


# A row's word runs: the hash of each, packed.
#
# There are millions of runs. As tuples in sets and dicts, every full garbage collection
# visited each of them, and the whole server stood still for about half a second. Bytes
# and a dict of plain numbers are not visited. Two runs with one hash (64 bits) would
# count as the same run everywhere, also in the marks and changes that tell whether a
# kept answer still holds. So that can only hide too much.
_Runs = bytes


def _pack(numbers: Iterable[int]) -> _Runs:
    return array("q", sorted(numbers)).tobytes()


def _unpack(packed: _Runs) -> array:
    return array("q", packed)


def _mark_of(run: int, who: str) -> int:
    """What ``who`` holding the run with this hash adds to the mark.

    Use fixed-width bytes so Python's integer hash cannot fold distinct run keys together.
    """
    return hash((run.to_bytes(8, "little", signed=True), who))


def _hand_runs(typed_by: Any, source: Any, texts: list[Any]) -> tuple[str, _Runs]:
    """Whose words a hand row is (``''``: nobody's) and its ``COPIED_RUN`` word runs."""
    who = identity(typed_by) if source in WORDING_SOURCES else ""
    words = [*texts[:4], *_strings(texts[4])]
    runs = grams_of([w for w in words if w], short=False).get(COPIED_RUN, set())
    return who, _pack(set(map(hash, runs)))


# A hand row as read: ``(id, signature, typist, runs, digest)``.
_HandRow = tuple[str, tuple, str, _Runs, bytes]


@dataclass
class _HandState:
    """The hand-typed rows and, for each word run, how many rows of each typist hold it.

    Readers look runs up with no lock while one writer (holding
    ``_INDEX_LOCK``) applies changes, so every state a reader can see must
    hide every run that is private both before and after the change:

    - ``runs`` maps a run's hash to the key in ``holders`` of its
      ``{typist: count}``. Those are only added, never changed, so a reader
      sees a whole one, old or new;
    - ``apply`` adds every new count before it takes any old one away, so a
      run held before and after the change is never missing in between.
    """

    stamp: tuple = ()
    built: float = 0.0
    version: int = 0
    # A digest of who holds which run. Equal marks mean equal private wording,
    # also after a full rebuild.
    mark: int = 0
    # The last changes, as ``(mark before, mark after, runs of the rows that changed)``.
    changes: deque[tuple[int, int, tuple[_Runs, ...]]] = field(
        default_factory=lambda: deque(maxlen=_CHANGES)
    )
    # Each row's signature, typist, runs and digest (``_digest``).
    rows: dict[str, tuple[tuple, str, _Runs, bytes]] = field(default_factory=dict)
    # Only numbers, so the garbage collector does not visit it.
    runs: dict[int, int] = field(default_factory=dict)
    # Every different ``{typist: count}`` so far. Few differ.
    holders: dict[int, dict[str, int]] = field(default_factory=dict)

    def held(self, run: int) -> dict[str, int]:
        """Who holds the run with this hash, and in how many rows."""
        key = self.runs.get(run)
        return {} if key is None else self.holders[key]

    def _key(self, held: dict[str, int]) -> int:
        """The key of ``held`` in ``holders``, where it is before any run points to it."""
        key = hash(frozenset(held.items()))
        while self.holders.setdefault(key, held) != held:
            key += 1
        return key

    def apply(self, fresh: list[_HandRow], gone: Iterable[str]) -> None:
        """Rows read again and rows that left the hand set."""
        before = self.mark
        old: list[tuple[str, _Runs]] = []
        for row_id, sig, who, runs, digest in fresh:
            for run in _unpack(runs):
                self._count(run, who, 1)
            previous = self.rows.get(row_id)
            if previous is not None:
                old.append((previous[1], previous[2]))
            self.rows[row_id] = (sig, who, runs, digest)
        fresh_ids = {r[0] for r in fresh}
        for row_id in gone:
            if row_id in fresh_ids:
                continue
            previous = self.rows.pop(row_id, None)
            if previous is not None:
                old.append((previous[1], previous[2]))
        # Only now, with every new count in place, do old counts go.
        for who, runs in old:
            for run in _unpack(runs):
                self._count(run, who, -1)
        if self.mark != before:
            touched = (*(r[3] for r in fresh), *(runs for _, runs in old))
            self.changes.append((before, self.mark, touched))

    def changed(self, until: int) -> tuple[set[int], list[_Runs]]:
        """The earlier marks whose changes up to ``until`` are all known, and those changes.

        Every remembered change counts for each of the marks. That can name a
        run that did not change since a late one, never leave one out.
        """
        steps = list(self.changes)
        while steps and steps[-1][1] != until:
            steps.pop()
        return {s[0] for s in steps}, [runs for s in steps for runs in s[2]]

    def _count(self, run: int, who: str, step: int) -> None:
        held = dict(self.held(run))
        before = held.get(who, 0)
        left = before + step
        if (before > 0) != (left > 0):
            self.mark ^= _mark_of(run, who)
        if left > 0:
            held[who] = left
        else:
            held.pop(who, None)
        if held:
            self.runs[run] = self._key(held)
        else:
            self.runs.pop(run, None)


class HandRuns:
    """The word runs of every hand-typed (or unclassified) decision ``viewer`` did not type.

    ``scrub`` takes it as an index: ``run in index`` is true when some row
    holding that run was typed by someone other than ``viewer``, or by nobody known.
    """

    def __init__(self, state: _HandState, viewer: Viewer) -> None:
        self._state = state
        self._viewer = viewer
        self.mark = state.mark
        self._changes: tuple[set[int], ChangedRuns] | None = None

    def __contains__(self, run: object) -> bool:
        return any(not self._viewer.typed(who) for who in self._state.held(hash(run)))

    def follows(self, mark: int) -> bool:
        """Whether every run that changed since ``mark`` is known.

        An answer made at ``mark`` while such a change arrived may have seen
        part of it. That is safe to keep with ``mark``: the next reader looks
        for the changed runs in the record, and makes the answer again if it
        holds one. A half-made change is not known yet, so then this is false.
        """
        now = self._state.mark
        return mark == now or mark in self._state.changed(now)[0]

    def changed_since(self, mark: int) -> ChangedRuns | None:
        """Runs that include every one whose holders changed since ``mark``, if known."""
        if self._changes is None:
            marks, runs = self._state.changed(self.mark)
            self._changes = marks, ChangedRuns(runs)
        return self._changes[1] if mark in self._changes[0] else None

    def may_hold(self, runs: Iterable[tuple[str, ...]]) -> bool:
        """False only when none of ``runs`` is anyone's private wording."""
        return not self._state.runs.keys().isdisjoint(map(hash, runs))

    def for_nobody(self) -> HandRuns:
        """The same runs, at the same mark, for a reader who typed none of them."""
        runs = HandRuns(self._state, NOBODY)
        runs.mark = self.mark
        return runs

    def typists(self, runs: Iterable[tuple[str, ...]]) -> set[str]:
        """Everyone who typed one of ``runs``."""
        return {who for run in runs for who in self._state.held(hash(run))}

    def items(self) -> list[tuple[int, HandRuns]]:
        return [(COPIED_RUN, self)]


# Keyed by the database object itself, so a closed database's index goes with it.
_INDEX: weakref.WeakKeyDictionary[Any, _HandState] = weakref.WeakKeyDictionary()
# Databases with a full rebuild running in the background.
_REBUILDING: weakref.WeakSet = weakref.WeakSet()


def _stamp(db: Any) -> tuple:
    """Any write moves updated_at to the newest; any change of text, typist or
    classification (which does not touch updated_at) changes the lengths.

    PostgreSQL would unpack every text to count its characters, and each read of
    decisions runs this, a search three times. There the stored versions of the rows
    are compared instead. Any write to a row makes a new one, also a write that keeps
    the lengths or has an older updated_at. ``_catch_up`` then finds what changed.
    """
    return tuple(db.execute(_stamp_sql(db))[0])


def _stamp_sql(db: Any) -> str:
    if not db.postgres:
        return _STAMP_SQL
    return (
        "SELECT COUNT(*), COALESCE(MAX(updated_at), 0), "
        f"COALESCE(SUM(hashtextextended({_version('registry_decisions')}, 0)), 0) "
        f"FROM registry_decisions WHERE {_HAND_ROWS}"
    )


def _signatures(db: Any) -> dict[str, tuple]:
    return {
        str(r[0]): tuple(r[1:])
        for r in db.execute(f"SELECT id, {_SIGNATURE} FROM registry_decisions WHERE {_HAND_ROWS}")
    }


def _read_hand_rows(db: Any, where: str = "1 = 1", params: Sequence[str] = ()) -> list[tuple]:
    return db.execute(
        f"SELECT id, {_SIGNATURE}, {_TEXTS} FROM registry_decisions WHERE {_HAND_ROWS} AND {where}",
        params,
    )


def _digest(row: Sequence[Any]) -> bytes:
    """Changes with anything ``_read_hand_rows`` reads of a row."""
    return hashlib.sha256(repr(tuple(row)).encode("utf-8", "surrogatepass")).digest()


def _hand_row(row: Sequence[Any]) -> _HandRow:
    who, runs = _hand_runs(row[1], row[2], list(row[9:]))
    return str(row[0]), tuple(row[1:9]), who, runs, _digest(row)


def _full_build(db: Any) -> _HandState:
    """Every hand row read afresh.

    Reads run without the index lock held: a paged reader can already hold
    the connection lock, so the index lock is never held while waiting for it.
    """
    state = _HandState(stamp=_stamp(db), built=time.monotonic())
    held = state.runs
    # Only the last count of a run that several rows hold is kept in ``holders``.
    several: dict[int, dict[str, int]] = {}
    for row_id, sig, who, runs, digest in map(_hand_row, _read_hand_rows(db)):
        state.rows[row_id] = (sig, who, runs, digest)
        first = state._key({who: 1})
        for run in _unpack(runs):
            if run not in held:
                held[run] = first
                state.mark ^= _mark_of(run, who)
                continue
            counts = several.get(run)
            if counts is None:
                counts = several[run] = dict(state.held(run))
            if who not in counts:
                state.mark ^= _mark_of(run, who)
            counts[who] = counts.get(who, 0) + 1
    for run, counts in several.items():
        held[run] = state._key(counts)
    return state


def _install(db: Any, state: _HandState) -> _HandState:
    """Keep the newer of ``state`` and the installed index; return the one kept."""
    with _INDEX_LOCK:
        key = getattr(db, "wording_cache_key", None) or db
        current = _INDEX.get(key)
        if current is None or current.built < state.built:
            if current is not None and current.mark == state.mark:
                state.changes = current.changes
            _INDEX[key] = state
            return state
        return current


def _catch_up(db: Any, stamp: tuple) -> _HandState:
    """The installed index with every hand row whose signature changed read again."""
    key = getattr(db, "wording_cache_key", None) or db
    for _ in range(5):
        with _INDEX_LOCK:
            state = _INDEX[key]
            version = state.version
            known = {i: r[0] for i, r in state.rows.items()}
        if state.stamp == stamp:
            return state
        listed = _signatures(db)
        changed = sorted(i for i, sig in listed.items() if known.get(i) != sig)
        fresh = [
            row
            for chunk in _chunks(changed)
            for row in map(_hand_row, _read_hand_rows(db, f"id IN ({_marks(len(chunk))})", chunk))
        ]
        with _INDEX_LOCK:
            if _INDEX.get(key) is not state or state.version != version:
                continue  # another reader changed the index first: compare again
            # Rows gone, reclassified, or changed again before they were read.
            gone = set(known) - set(listed) | set(changed) - {r[0] for r in fresh}
            state.apply(fresh, gone)
            state.stamp = stamp
            state.version += 1
            return state
    # Writers kept changing the index under us: read every row afresh.
    return _install(db, _full_build(db))


def _reread(db: Any) -> _HandState | None:
    """The installed index with every hand row read again, or ``None`` for a full build.

    Finds the same changes as a full build, but works out word runs only for the
    rows that changed. Building every run again, and freeing the old ones, kept the
    interpreter busy for most of a second, and every request on the server waited.
    """
    key = getattr(db, "wording_cache_key", None) or db
    for _ in range(5):
        with _INDEX_LOCK:
            state = _INDEX.get(key)
            if state is None:
                return None
            version = state.version
            known = {i: r[3] for i, r in state.rows.items()}
        # Before the rows, so a write that lands in between moves the next stamp.
        began, stamp = time.monotonic(), _stamp(db)
        if db.in_transaction and state.stamp != stamp:
            # This snapshot may be older than the index. Taking newer private words
            # out here would show them to a reader who is hiding them right now.
            return None
        rows = _read_hand_rows(db)
        fresh = [_hand_row(row) for row in rows if known.get(str(row[0])) != _digest(row)]
        with _INDEX_LOCK:
            if _INDEX.get(key) is not state or state.version != version:
                continue  # another reader changed the index first: compare again
            state.apply(fresh, set(known) - {str(row[0]) for row in rows})
            state.stamp, state.built = stamp, began
            state.version += 1
            return state
    return None


def _rebuild(db: Any) -> _HandState:
    return _reread(db) or _install(db, _full_build(db))


def _rebuild_in_background(db: Any) -> None:
    with _INDEX_LOCK:
        if db in _REBUILDING:
            return
        _REBUILDING.add(db)

    def run() -> None:
        try:
            _rebuild(db)
        except Exception:  # noqa: BLE001 - the next reader rebuilds in its own thread
            logger.warning("Background rebuild of the wording index failed", exc_info=True)
        finally:
            with _INDEX_LOCK:
                _REBUILDING.discard(db)

    threading.Thread(target=run, name="wording-index", daemon=True).start()


# Full reads in progress, so readers that arrive together share one.
_BUILDS: weakref.WeakKeyDictionary[Any, threading.Event] = weakref.WeakKeyDictionary()


def _build_once(db: Any) -> _HandState:
    """A full read installed, shared with any reader already waiting for one.

    A reader inside a transaction may hold the connection lock the running
    read needs, so it reads for itself instead of waiting.
    """
    key = getattr(db, "wording_cache_key", None) or db
    with _INDEX_LOCK:
        running = _BUILDS.get(key)
        if running is None:
            running = _BUILDS[key] = threading.Event()
            mine = True
        else:
            mine = False
    if not mine:
        deadline = getattr(db, "search_deadline", None)
        wait = 120.0 if deadline is None else max(0.0, deadline - time.monotonic())
        if not db.in_transaction and running.wait(timeout=wait):
            with _INDEX_LOCK:
                state = _INDEX.get(key)
            if state is not None and time.monotonic() - state.built < _INDEX_TTL:
                return state
        if deadline is not None:
            db.check_search_deadline()
        return _rebuild(db)
    try:
        return _rebuild(db)
    finally:
        with _INDEX_LOCK:
            _BUILDS.pop(key, None)
        running.set()


def warm_index(db: Any) -> None:
    """Build the wording index now, so the first reader does not wait for it."""
    hand_index(db, NOBODY)


def hand_index(db: Any, viewer: Viewer) -> HandRuns:
    """Word runs of every hand-typed (or unclassified) decision ``viewer`` did not type.

    Only runs of ``COPIED_RUN`` words: a short title copied anywhere else is
    too likely to be a common phrase. Linked records and quotes also hide
    shorter texts (``Store.hidden_texts``).

    The index is current with the stored rows when this returns: a changed
    stamp reads every changed row again before any text is scrubbed.
    """
    stamp = _stamp(db)
    key = getattr(db, "wording_cache_key", None) or db
    with _INDEX_LOCK:
        state = _INDEX.get(key)
    age = time.monotonic() - state.built if state is not None else 0.0
    if state is None or age >= _INDEX_TTL:
        state = _build_once(db)
    elif age >= _INDEX_REFRESH and key is db:
        _rebuild_in_background(db)
    if state.stamp != stamp:
        state = _catch_up(db, stamp)
    return HandRuns(state, viewer)


def _labels(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _session_systems() -> tuple[str, ...]:
    from mira.registry.session_history import SYSTEMS

    return SYSTEMS


def _is_answer(source_id: str) -> bool:
    """A structured answer's revision (``<namespace>/<transcript>.jsonl/answers/<digest>``)."""
    from mira.registry.session_history import _is_answer as is_answer

    return is_answer(source_id)


@dataclass
class _Info:
    """A decision's stored text and wording, read once per response."""

    id: str
    source: str = ""
    typed_by: str = ""
    plain_title: str = ""
    plain_summary: str = ""
    title: str = ""
    summary: str = ""
    body: str = ""
    rationale: str = ""
    alternatives: list[str] = field(default_factory=list)
    decided_at: float = 0.0
    created_at: float = 0.0
    hidden: list[tuple[str, _Words]] = field(default_factory=list)

    @property
    def wording_source(self) -> str:
        # Not classified yet: a person's words with no known typist.
        return self.source if self.source in WORDING_SOURCES else HAND_TYPED

    @property
    def text(self) -> str:
        return self.body or self.summary or self.title

    @property
    def words(self) -> list[str]:
        """Every wording field, for hiding copies of it."""
        return [
            t
            for t in (self.title, self.summary, self.body, self.rationale, *self.alternatives)
            if t
        ]


@dataclass(frozen=True)
class _Words:
    """Whether a stored source text (or a quote of it) is a person's, and whose."""

    human: bool
    typist: str = ""
    person_only: bool = False


_BOT_WORDS = _Words(False)


class Store:
    """Reads the facts the redactor and the classifier need, in batches."""

    def __init__(self, db: Any) -> None:
        self.db = db
        self._subjects: dict[tuple[str, str], str] = {}

    def infos(self, ids: Iterable[str]) -> dict[str, _Info]:
        wanted = sorted({i for i in ids if i})
        out: dict[str, _Info] = {}
        aliases: dict[str, str] = {}
        legacy = [i for i in wanted if i.startswith(_tables.LEGACY_PREFIX)]
        for chunk in _chunks(legacy):
            for old, new in self.db.execute(
                f"SELECT old_id, new_id FROM {_tables.ALIASES} WHERE old_id IN ({_marks(len(chunk))})",
                chunk,
            ):
                aliases[old] = new
        lookup = sorted({aliases.get(i, i) for i in wanted})
        rows: dict[str, _Info] = {}
        for chunk in _chunks(lookup):
            listed, bound = _id_list(chunk)
            for row in self.db.execute(
                "SELECT id, wording_source, typed_by, plain_title, plain_summary, title, "
                "summary, body, rationale, decided_at, created_at, alternatives FROM registry_decisions "
                f"WHERE id IN ({listed})",
                bound,
            ):
                info = _Info(
                    id=row[0],
                    source=row[1] or "",
                    # Not classified yet: nobody is its typist.
                    typed_by=(row[2] or "") if row[1] in WORDING_SOURCES else "",
                    plain_title=row[3] or "",
                    plain_summary=row[4] or "",
                    title=row[5] or "",
                    summary=row[6] or "",
                    body=row[7] or "",
                    rationale=row[8] or "",
                    alternatives=_strings(row[11]),
                    decided_at=float(row[9] or 0),
                    created_at=float(row[10] or 0),
                )
                rows[info.id] = info
        for i in wanted:
            found = rows.get(aliases.get(i, i))
            if found is not None:
                out[i] = found
        return out

    def subject(self, corpus_id: str, source_id: str) -> str:
        """The admitted person whose session history a revision came from, or ``''``.

        Session-history revisions are filed under a hash of the corpus and the
        subject (``session_history``), never the address itself.
        """
        namespace = source_id.split("/", 1)[0]
        key = (corpus_id, namespace)
        if key not in self._subjects:
            from mira.registry.access import current_policy

            policy = current_policy()
            found = ""
            for subject in policy.session_subjects if policy else ():
                data = json.dumps([corpus_id, subject], sort_keys=True, ensure_ascii=True) + "\n"
                if hashlib.sha256(data.encode()).hexdigest() == namespace:
                    found = subject
                    break
            self._subjects[key] = found
        return self._subjects[key]

    def revisions(self, evidence_ids: Iterable[str]) -> dict[str, dict]:
        """The facts that say whose words each source revision holds.

        ``original_text`` is filled for quoted approval revisions read by
        ``hidden_texts``. Any other source's text can be
        megabytes, and reading it made the server unpack and send all of it.
        """
        wanted = sorted({e for e in evidence_ids if e})
        out: dict[str, dict] = {}
        for chunk in _chunks(wanted):
            for eid, system, kind, source_id, labels, text, corpus in self.db.execute(
                "SELECT evidence_id, source_system, source_type, source_id, source_labels, "
                f"CASE WHEN source_type IN ('owner_message', '{SIGNED_IN_SESSION_QUOTE}') "
                "THEN original_text ELSE '' END, "
                "corpus_id FROM registry_source_revisions "
                f"WHERE evidence_id IN ({_marks(len(chunk))})",
                chunk,
            ):
                out[eid] = {
                    "source_system": system,
                    "source_type": kind,
                    "source_id": source_id,
                    "source_labels": _labels(labels),
                    "original_text": text or "",
                    "corpus_id": corpus,
                }
        humans: dict[str, str] = {}
        for chunk in _chunks(sorted(out)):
            for eid, kind, normalized, original in self.db.execute(
                "SELECT evidence_id, actor_kind, normalized_identity, original_identity "
                f"FROM registry_attributions WHERE role IN ({AUTHOR_ROLES}) "
                f"AND evidence_id IN ({_marks(len(chunk))})",
                chunk,
            ):
                if kind == "human":
                    humans.setdefault(eid, identity(normalized or original))
        for eid, rev in out.items():
            rev["human_author"] = humans.get(eid)
        return out

    def words(self, rev: dict | None, section: str | None = None) -> _Words:
        """Whether this source text, or the quote of it in ``section``, is a person's.

        A revision this code cannot place is a person's (fail closed only for
        sources that hold people's words: sessions, owner messages and
        human-authored sources).
        """
        if rev is None:
            return _BOT_WORDS
        labels = rev["source_labels"]
        if rev["source_type"] in OWNER_WORD_SOURCES:
            return _Words(
                True,
                identity(labels.get("subject")),
                person_only=rev["source_type"] == SIGNED_IN_SESSION_QUOTE,
            )
        if rev["source_system"] in _session_systems():
            if _is_answer(rev["source_id"]) and labels.get(ANSWER_LABEL) == ANSWER_OPTION:
                return _BOT_WORDS
            if section == "text":
                return _BOT_WORDS
            return _Words(True, identity(self.subject(rev["corpus_id"], rev["source_id"])))
        if rev.get("human_author") is not None:
            return _Words(True, rev["human_author"])
        return _BOT_WORDS

    def hidden_texts(self, infos: dict[str, _Info]) -> None:
        """Fill each record's ``hidden``: the people's words its text may quote or copy."""
        ids = sorted({i.id for i in infos.values()})
        if not ids:
            return
        by_id = {i.id: i for i in infos.values()}
        quotes: list[tuple[str, str, str, str]] = []
        approvals: list[tuple[str, str]] = []
        related: list[tuple[str, str]] = []
        for chunk in _chunks(ids):
            m, bound = _id_list(chunk)
            quotes += self.db.execute(
                "SELECT object_id, evidence_id, quote, section FROM registry_decision_evidence "
                f"WHERE object_id IN ({m})",
                bound,
            )
            for oid, raw in self.db.execute(
                f"SELECT object_id, approval_evidence FROM registry_decision_versions WHERE object_id IN ({m})",
                bound,
            ):
                try:
                    approvals += [(oid, e) for e in json.loads(raw or "[]") if isinstance(e, str)]
                except ValueError:
                    continue
            for src, dst, eid in self.db.execute(
                "SELECT source_object_id, target_object_id, approving_evidence_id "
                "FROM registry_relationship_evidence WHERE approving_evidence_id <> '' AND "
                f"(source_object_id IN ({m}) OR target_object_id IN ({m}))",
                [*bound, *bound],
            ):
                approvals += [(src, eid), (dst, eid)]
            related += self.db.execute(
                "SELECT source_id, target_id FROM registry_relationships "
                f"WHERE source_id IN ({m}) OR target_id IN ({m})",
                [*bound, *bound],
            )
        revs = self.revisions([q[1] for q in quotes] + [a[1] for a in approvals])
        for oid, eid, quote, section in quotes:
            words = self.words(revs.get(eid), section)
            if words.human and oid in by_id:
                by_id[oid].hidden.append((quote, words))
        for oid, eid in dict.fromkeys(approvals):
            rev = revs.get(eid)
            if rev is not None and rev["source_type"] in OWNER_WORD_SOURCES and oid in by_id:
                by_id[oid].hidden.append((rev["original_text"], self.words(rev)))
        pairs = [(a, b) for a, b in related if a in by_id] + [
            (b, a) for a, b in related if b in by_id
        ]
        others = self.infos({b for _, b in pairs})
        for a, b in pairs:
            other = others.get(b)
            if other is not None and other.wording_source == HAND_TYPED:
                for text in other.words:
                    by_id[a].hidden.append((text, _Words(True, other.typed_by)))


def _version(row: str) -> str:
    """SQL for which stored version of a row this is. PostgreSQL writes a new one on any change."""
    return f"{row}.xmin::text || {row}.ctid::text"


def _versions(table: str, column: str, value: str, only: str = "") -> str:
    """SQL for the versions of every row of ``table`` whose ``column`` is ``value``.

    A subquery for each value, so the server looks each one up in the index. As a
    join it expected far more rows, and read these tables from end to end.
    """
    return f"(SELECT SUM(hashtextextended({_version('x')}, 0)) FROM {table} x WHERE x.{column} = {value}{only})"


def text_stamps(db: Any, ids: list[str]) -> dict[str, tuple]:
    """For each decision, a stamp that changes when anything ``Redactor.load`` reads of it does.

    It names the stored version of the decision's row and of every row that
    ``Store.hidden_texts`` follows from it, so one statement that returns no text
    tells whether an answer made from those texts still holds. Equal stamps mean
    equal texts. Different ones may too: any write to one of the rows changes it.

    A decision with no stamp has to be read. That is every one on a database other
    than PostgreSQL, which has no such row versions.
    """
    if not ids or not db.postgres:
        return {}
    from mira.registry.access import current_policy

    policy = current_policy()
    # Decides whose words a session's text is (``Store.subject``).
    subjects = policy.session_subjects if policy else ()
    wanted = set(ids)
    out: dict[str, tuple] = {}
    texts = (
        f"{_versions('registry_source_revisions', 'evidence_id', 'eid')}, 'w', "
        f"{_versions('registry_attributions', 'evidence_id', 'eid', f' AND x.role IN ({AUTHOR_ROLES})')}"
    )
    renamed = f"(SELECT new_id FROM {_tables.ALIASES} WHERE old_id = other)"
    for chunk in _chunks(ids, _STAMP_BATCH):
        m, bound = _id_list(chunk)
        rows = db.execute(
            # The approving messages of relationships, which are few. No index names
            # them by record, so they are read once and not for each record.
            "WITH links AS MATERIALIZED ("
            "SELECT source_object_id AS a, target_object_id AS b, approving_evidence_id AS eid, "
            f"{_version('l')} AS version FROM registry_relationship_evidence l "
            f"WHERE approving_evidence_id <> '' AND (source_object_id IN ({m}) "
            f"OR target_object_id IN ({m}))), "
            # OFFSET 0 keeps the lookups below one by one, each through an index.
            f"wanted AS MATERIALIZED (SELECT id, {_version('d')} AS version "
            f"FROM registry_decisions d WHERE id IN ({m})), "
            f"quotes AS MATERIALIZED (SELECT w.id, q.evidence_id AS eid, q.version FROM wanted w, "
            f"LATERAL (SELECT evidence_id, {_version('q')} AS version "
            "FROM registry_decision_evidence q WHERE q.object_id = w.id OFFSET 0) q), "
            # ``approval_evidence`` is a JSON list of ids. Its strings are read out here,
            # unless one has an escape: then the record gets no stamp.
            "approvals AS MATERIALIZED (SELECT w.id, named.eid[1] AS eid, v.version, "
            "CASE WHEN strpos(v.listed, chr(92)) > 0 THEN 1 ELSE 0 END AS unread "
            f"FROM wanted w, LATERAL (SELECT approval_evidence AS listed, {_version('v')} AS version "
            "FROM registry_decision_versions v WHERE v.object_id = w.id OFFSET 0) v "
            "LEFT JOIN LATERAL regexp_matches(v.listed, '\"([^\"]*)\"', 'g') AS named(eid) "
            "ON TRUE), "
            # Every source text a record may quote or be approved by, each read once. An
            # import adds an attribution to its source for each decision it finds there, so
            # one source can have thousands, and thousands of decisions that quote it.
            f"sources AS MATERIALIZED (SELECT eid, concat_ws('|', {texts}) AS texts FROM ("
            "SELECT eid FROM quotes UNION SELECT eid FROM approvals UNION SELECT eid FROM links"
            ") e WHERE eid IS NOT NULL), "
            "parts AS (SELECT id, 'd' || version AS version, 0 AS unread FROM wanted "
            "UNION ALL SELECT id, concat_ws('|', 'q', version, texts), 0 "
            "FROM quotes LEFT JOIN sources USING (eid) "
            "UNION ALL SELECT id, concat_ws('|', 'v', version, texts), unread "
            "FROM approvals LEFT JOIN sources USING (eid) "
            "UNION ALL SELECT a, concat_ws('|', 's', version, texts), 0 "
            "FROM links LEFT JOIN sources USING (eid) "
            "UNION ALL SELECT b, concat_ws('|', 't', version, texts), 0 "
            "FROM links LEFT JOIN sources USING (eid) "
            # The records it is related to, one of which may still have its old id.
            f"UNION ALL SELECT id, concat_ws('|', version, "
            f"{_versions('registry_decisions', 'id', 'other')}, 'o', "
            f"CASE WHEN starts_with(other, '{_tables.LEGACY_PREFIX}') THEN "
            f"concat_ws('|', {renamed}, {_versions('registry_decisions', 'id', renamed)}) END), 0 "
            "FROM (SELECT w.id, r.other, r.version FROM wanted w, LATERAL "
            f"(SELECT target_id AS other, 'a' || {_version('r')} AS version "
            "FROM registry_relationships r WHERE r.source_id = w.id UNION ALL "
            f"SELECT source_id, 'b' || {_version('r')} "
            "FROM registry_relationships r WHERE r.target_id = w.id OFFSET 0) r) p) "
            "SELECT id, SUM(hashtextextended(version, 0))::text, "
            "SUM(hashtextextended(version, 1))::text, MAX(unread) FROM parts GROUP BY id",
            bound * 3,
        )
        out.update((r[0], (r[1], r[2], subjects)) for r in rows if r[0] in wanted and not r[3])
    return out


# ── presenting a payload to a viewer ────────────────────────────────────


def written(stored: str, shown: str) -> bool:
    """A plain text was written and says something once a person's words are hidden."""
    if not stored.strip():
        return False
    left = shown.replace(HIDDEN, " ")
    return bool(_PUNCT.sub("", left).strip())


def only_hidden(shown: str) -> bool:
    """A person's words were hidden in this text and nothing readable is left."""
    return HIDDEN in shown and not written(shown, shown)


def _is_decision_id(value: Any, kind: Any = None) -> bool:
    text = str(value or "")
    if _tables.kind_of_id(text) == "decision":
        return True
    return text.startswith(_tables.LEGACY_PREFIX) and kind in (
        None,
        "decision",
        "rule",
        "constraint",
        "requirement",
    )


def _public_texts(info: _Info) -> list[str]:
    """The texts of a record that a reader who did not type it is shown, before hiding."""
    texts = [info.plain_title, info.plain_summary]
    if info.wording_source != HAND_TYPED:
        texts += [info.title, info.summary, info.body]
    return texts


class ChangedRuns:
    """``COPIED_RUN`` word runs that changed, to look for in many records."""

    def __init__(self, runs: Iterable[_Runs]) -> None:
        self.runs: set[int] = set()
        for hashes in runs:
            self.runs.update(_unpack(hashes))

    def touch(self, info: _Info) -> bool:
        """Whether any of the runs is in the texts others are shown."""
        if not self.runs:
            return False
        words = _norms(" ".join(_public_texts(info)))
        # By hash alone, as ``HandRuns`` does: a kept answer must go whenever a new one
        # would hide more.
        return not self.runs.isdisjoint(map(hash, _runs_of(words, COPIED_RUN)))


class Redactor:
    """Present any registry payload to one viewer. Mutates and returns it."""

    def __init__(self, db: Any, viewer: Viewer = NOBODY, *, index: HandRuns | None = None) -> None:
        self.store = Store(db)
        self.viewer = viewer
        self.infos: dict[str, _Info] = {}
        self.revs: dict[str, dict] = {}
        self.sections: dict[tuple[str, int, int], str] = {}
        self._index = index
        self._spans: dict[tuple[str, str], Spans] = {}
        self._titles: dict[tuple[str, str], str] = {}
        self._grams: tuple[str, dict[tuple[str, ...], Grams]] = ("", {})
        self._shared: set[tuple[str, int]] = set()

    @property
    def index(self) -> HandRuns:
        """Every hand-typed wording this reader may not read (``hand_index``), read once."""
        if self._index is None:
            self._index = hand_index(self.store.db, self.viewer)
        return self._index

    # Collect every decision and evidence id first, so each is read once.
    def _collect(
        self, value: Any, ids: set[str], work: set[str], evidence: set[str], spans: set
    ) -> None:
        if isinstance(value, SharedRow) and self._repeated(value, "collect"):
            return
        if isinstance(value, dict):
            if (
                value.get("kind") == "work"
                and value.get("id")
                and any(key in value for key in WORDING_FIELDS)
            ):
                work.add(str(value["id"]))
            for key in (
                "id",
                "existing_id",
                "object_id",
                "approved_id",
                "source_id",
                "target_id",
                "first_id",
                "second_id",
            ):
                if _is_decision_id(value.get(key), value.get("kind")):
                    ids.add(str(value[key]))
            for key in ("source_object_id", "target_object_id"):
                if _is_decision_id(value.get(key)):
                    ids.add(str(value[key]))
            if "evidence_id" in value and ("quote" in value or "original_text" in value):
                evidence.add(str(value["evidence_id"]))
                if "quote" in value and "section" not in value:
                    start = value.get("quote_start", value.get("start"))
                    end = value.get("quote_end", value.get("end"))
                    if isinstance(start, int) and isinstance(end, int):
                        spans.add((str(value["evidence_id"]), start, end))
            for item in value.values():
                self._collect(item, ids, work, evidence, spans)
        elif isinstance(value, list | tuple):
            for item in value:
                self._collect(item, ids, work, evidence, spans)

    def _repeated(self, row: SharedRow, step: str) -> bool:
        """Whether ``step`` has handled this one object at another place in the answer."""
        key = (step, id(row))
        if key in self._shared:
            return True
        self._shared.add(key)
        return False

    def present(self, payload: Any) -> Any:
        self._shared.clear()  # Ids of objects, which only hold while ``payload`` does.
        ids: set[str] = set()
        work: set[str] = set()
        evidence: set[str] = set()
        spans: set[tuple[str, int, int]] = set()
        self._collect(payload, ids, work, evidence, spans)
        if not ids and not work and not evidence:
            return payload
        self.infos = self.store.infos(ids)
        self.infos.update({oid: _Info(id=oid) for oid in work})
        self._spans = {}
        self._titles = {}
        self.store.hidden_texts(self.infos)
        work_with_quotes = [
            oid for oid in work if any(words.person_only for _, words in self.infos[oid].hidden)
        ]
        for chunk in _chunks(work_with_quotes):
            listed, bound = _id_list(chunk)
            for oid, summary, body in self.store.db.execute(
                f"SELECT id, summary, body FROM registry_work WHERE id IN ({listed})",
                bound,
            ):
                self.infos[oid].summary = summary or ""
                self.infos[oid].body = body or ""
        self.revs = self.store.revisions(evidence)
        for eid, start, end in spans:
            rows = self.store.db.execute(
                "SELECT section FROM registry_decision_evidence WHERE evidence_id = ? "
                "AND quote_start = ? AND quote_end = ? LIMIT 1",
                (eid, start, end),
            )
            if rows:
                self.sections[(eid, start, end)] = rows[0][0] or ""
        self._walk(payload, "")
        return payload

    # ── searching what this viewer may read (``readable_words``) ──

    def load(self, ids: Iterable[str]) -> dict[str, _Info]:
        self.infos = self.store.infos(ids)
        self._spans = {}
        self._titles = {}
        self.store.hidden_texts(self.infos)
        return self.infos

    def fingerprint(self, info: _Info) -> int:
        """Changes with anything of this record that decides what ``searchable`` returns."""
        return hash(
            (info.source, info.typed_by, info.plain_title, info.plain_summary)
            + (*info.words, len(info.alternatives), *info.hidden)
            + (info.title, info.summary, info.body)
        )

    def searchable(self, info: _Info) -> tuple[list[str], list[str]]:
        """This record's titles and its other texts as the viewer may read them.

        A stand-in is not the record's text and is left out.
        """
        titles, texts = [], []
        if info.wording_source != HAND_TYPED or self._own(info):
            titles.append(self._field(info, "title", info.title))
            texts += [self._field(info, k, getattr(info, k)) for k in ("summary", "body")]
        for (shown, is_written), place in (
            (self._title(info), titles),
            (self._summary(info), texts),
        ):
            if is_written:
                place.append(shown)
        return titles, texts

    def hides_nothing(self, info: _Info) -> bool:
        """A quick test, true only when no reader has anything hidden in texts they may read.

        A person reads all of a record they typed. Everyone else reads only the
        plain texts of one, so those are what is tested.
        """
        texts = _public_texts(info)
        for text in texts:
            if any(c in text for c in _QUOTE_MARKS) and _QUOTED.search(text):
                return False
            if ">" in text and _BLOCKQUOTE.search(text):
                return False
        words = _norms(" ".join(texts))
        if self.index.may_hold(_runs_of(words, COPIED_RUN)):
            return False
        hidden = [text for text, _ in info.hidden]
        if info.wording_source == HAND_TYPED:
            hidden += info.words
        # Every copy that ``scrub`` hides is at least MIN_WORDS words long.
        runs = set(_runs_of(words, MIN_WORDS)) if hidden else set()
        return all(runs.isdisjoint(_runs_of(_norms(t), MIN_WORDS)) for t in hidden)

    def typists(self, info: _Info) -> tuple[str, ...]:
        """Whose words may be in this record. Every other reader is shown the same text."""
        words = _norms(" ".join(_public_texts(info)))
        found = self.index.typists(_runs_of(words, COPIED_RUN))
        found.update(words.typist for _, words in info.hidden)
        found.add(info.typed_by)
        return tuple(sorted(found))

    # The public view of one record: what anyone may read.
    def _info(self, object_id: str, row: Mapping[str, Any] | None = None) -> _Info:
        info = self.infos.get(object_id)
        if info is None:
            # A record this code cannot read (not copied yet): nobody's to read.
            row = row or {}
            info = _Info(
                id=object_id,
                decided_at=float(row.get("decided_at") or 0),
                created_at=float(row.get("created_at") or 0),
            )
            self.infos[object_id] = info
        return info

    def _own(self, info: _Info) -> bool:
        return info.wording_source == HAND_TYPED and self.viewer.typed(info.typed_by)

    def _hidden(self, info: _Info) -> list[str]:
        return [text for text, words in info.hidden if self._words_hidden(words)]

    def _hidden_signed_quotes(self, info: _Info) -> list[str]:
        return [
            quote for quote, words in info.hidden if words.person_only and self._words_hidden(words)
        ]

    def _grams_of(self, info: _Info, hidden: list[str]) -> Grams:
        """``grams_of(hidden)``, worked out once for all the texts of a record.

        Thousands of words can be linked to one record, and each of its texts is
        searched for all of them. Only the last record's are kept.
        """
        if self._grams[0] != info.id:
            self._grams = (info.id, {})
        known, key = self._grams[1], tuple(hidden)
        if key not in known:
            known[key] = grams_of(key)
        return known[key]

    def _scrub_signed_quotes(self, info: _Info, text: Any) -> Any:
        """Hide signed-in quotes even in fields the viewer can otherwise read verbatim."""
        hidden = self._hidden_signed_quotes(info)
        if not hidden:
            return text
        if isinstance(text, list):
            return [self._scrub_signed_quotes(info, item) for item in text]
        if not isinstance(text, str):
            return text
        grams = self._grams_of(info, hidden)
        return _mask(
            text, _hidden_spans(text, hidden_grams=grams, include_unattributed_quotes=False)
        )

    def _signed_title_spans(self, info: _Info, title: str, *texts: str) -> Spans:
        hidden = self._hidden_signed_quotes(info)
        if not hidden:
            return []
        grams = self._grams_of(info, hidden)
        return _title_spans(
            title,
            (info.summary, info.body, *texts, *hidden),
            lambda item: _hidden_spans(item, hidden_grams=grams, include_unattributed_quotes=False),
        )

    def _signed_title(self, info: _Info, title: Any, *texts: str) -> Any:
        if not isinstance(title, str):
            return title
        spans = self._signed_title_spans(info, title, *texts)
        if not spans:
            return title
        spans += _hidden_spans(
            title,
            index=self.index,
            hidden_grams=self._grams_of(info, self._hidden(info)),
            include_unattributed_quotes=False,
        )
        return _mask(title, _merged(spans))

    def _scrub(self, info: _Info, text: Any) -> Any:
        if isinstance(text, list):
            return [self._scrub(info, t) for t in text]
        if not isinstance(text, str):
            return text
        return _mask(text, self._spans_of(info, text))

    def _spans_of(self, info: _Info, text: str) -> Spans:
        # One response shows the same text in several fields: search it once.
        key = (info.id, text)
        if key not in self._spans:
            grams = self._grams_of(info, self._hidden(info))
            self._spans[key] = _hidden_spans(text, index=self.index, hidden_grams=grams)
        return self._spans[key]

    def _plain(self, info: _Info, text: str, *, title: bool = False) -> str:
        """Written plain text, with any of a person's exact words it repeats hidden.

        Plain text is for every reader, so it may not carry the record's own
        hand-typed wording (or words it quotes) to anyone but their typist.
        """
        if self._own(info):
            return (
                self._signed_title(info, text) if title else self._scrub_signed_quotes(info, text)
            )
        hidden = self._hidden(info)
        if info.wording_source == HAND_TYPED:
            hidden += info.words
        grams = self._grams_of(info, hidden)
        spans = _hidden_spans(text, index=self.index, hidden_grams=grams)
        if title:
            spans += self._signed_title_spans(info, text)
        return _mask(text, _merged(spans))

    def _scrub_title(self, info: _Info, title: Any) -> Any:
        """A bot's title or plain title, also hiding what its own text hides at the same place.

        Imports cut a title from the text at a fixed length. A person's words
        cut short, or a quotation with no closing mark, no longer match, so
        what is left of them would stay readable.
        """
        if not isinstance(title, str) or not title.strip():
            return self._scrub(info, title)
        signed = self._signed_title_spans(info, title)
        if info.wording_source != BOT_STEERING:
            return _mask(title, _merged([*signed, *self._spans_of(info, title)]))
        key = (info.id, title)
        if key in self._titles:
            return self._titles[key]
        spans = _title_spans(
            title, (info.summary, info.body), lambda text: self._spans_of(info, text)
        )
        self._titles[key] = _mask(title, _merged([*spans, *signed]))
        return self._titles[key]

    def _title(self, info: _Info) -> tuple[str, bool]:
        """The plain title to show, and whether it is a written one (not a stand-in)."""
        if info.plain_title:
            if info.wording_source == BOT_STEERING:
                shown = self._scrub_title(info, info.plain_title)
            else:
                shown = self._plain(info, info.plain_title, title=True)
            if written(info.plain_title, shown):
                return shown, True
        elif info.wording_source != HAND_TYPED:
            shown = self._scrub_title(info, info.title)
        else:
            shown = self._signed_title(info, info.title) if self._own(info) else HIDDEN
        return (placeholder_title(vars(info)) if only_hidden(shown) else shown), False

    def _summary(self, info: _Info) -> tuple[str, bool]:
        """The plain summary to show, and whether it is a written one (not a stand-in)."""
        original = info.summary or info.body
        if info.plain_summary:
            shown = self._plain(info, info.plain_summary)
            if written(info.plain_summary, shown):
                return shown, True
        elif info.wording_source != HAND_TYPED:
            shown = self._scrub(info, original)
        else:
            shown = self._scrub_signed_quotes(info, original) if self._own(info) else HIDDEN
        return (PLACEHOLDER_SUMMARY if only_hidden(shown) else shown), False

    def plain_title(self, info: _Info) -> str:
        return self._title(info)[0]

    def plain_summary(self, info: _Info) -> str:
        return self._summary(info)[0]

    def wording(self, info: _Info) -> dict:
        source = info.wording_source
        if source in (HAND_TYPED, PROMPT_ANSWER):
            allowed = source == PROMPT_ANSWER or self._own(info)
            text = self._scrub_signed_quotes(info, info.text) if allowed else ""
            visible = allowed and (text == info.text or not only_hidden(text))
            return {"source": source, "visible": visible, "text": text}
        text = self._scrub(info, info.text)
        return {"source": source, "visible": not only_hidden(text), "text": text}

    def _field(self, info: _Info, key: str, value: Any) -> Any:
        """One wording field of a record as this viewer may read it."""
        if self._own(info) or info.wording_source == PROMPT_ANSWER:
            if key == "title":
                return self._signed_title(info, value)
            return self._scrub_signed_quotes(info, value)
        if info.wording_source == BOT_STEERING:
            if key == "title":
                return self._scrub_title(info, value)
            return self._scrub(info, value)
        if key == "title":
            return self.plain_title(info)
        if key == "summary":
            return self.plain_summary(info)
        return [] if isinstance(value, list) else ""

    def _clause(self, object_id: Any, clause: Any) -> Any:
        if not clause or not isinstance(clause, str) or not _is_decision_id(object_id):
            return clause
        info = self._info(str(object_id))
        if info.wording_source == HAND_TYPED and not self._own(info):
            return HIDDEN
        if info.wording_source == PROMPT_ANSWER:
            return self._scrub_signed_quotes(info, clause)
        return self._scrub(info, clause)

    def _record(self, row: dict) -> None:
        info = self._info(str(row["id"]), row)
        for key in WORDING_FIELDS:
            if key in row:
                row[key] = self._field(info, key, row[key])
        if "title" in row:
            # Whether each is a written plain text, not a placeholder, a bot's
            # original wording or a person's own words standing in for one.
            row["plain_title"], row["plain_title_written"] = self._title(info)
            row["plain_summary"], row["plain_summary_written"] = self._summary(info)
            row["wording_source"] = info.wording_source
            row["wording"] = self.wording(info)
        if "typed_by" in row and not self._own(info):
            row["typed_by"] = ""

    def _words_hidden(self, words: _Words) -> bool:
        return words.human and (
            (words.person_only and self.viewer.is_agent) or not self.viewer.typed(words.typist)
        )

    def _walk(self, value: Any, context: str) -> None:
        if isinstance(value, list):
            for item in value:
                self._walk(item, context)
            return
        if not isinstance(value, dict):
            return
        if isinstance(value, SharedRow) and self._repeated(value, "walk"):
            return
        if isinstance(value.get("object"), dict) and _is_decision_id(value["object"].get("id")):
            context = str(value["object"]["id"])
        elif _is_decision_id(value.get("object_id")):
            context = str(value["object_id"])
        if _is_decision_id(value.get("id"), value.get("kind")) and any(
            k in value for k in WORDING_FIELDS
        ):
            self._record(value)
        elif value.get("kind") == "work" and (work_id := str(value.get("id"))) in self.infos:
            info = self.infos[work_id]
            texts = tuple(
                value[key] for key in ("summary", "body") if isinstance(value.get(key), str)
            )
            for key in WORDING_FIELDS:
                if key in value:
                    value[key] = (
                        self._signed_title(info, value[key], *texts)
                        if key == "title"
                        else self._scrub_signed_quotes(info, value[key])
                    )
        if "existing_id" in value:
            if "existing_title" in value and _is_decision_id(value["existing_id"]):
                value["existing_title"] = self.plain_title(self._info(str(value["existing_id"])))
            if "existing_clause" in value:
                value["existing_clause"] = self._clause(
                    value["existing_id"], value["existing_clause"]
                )
            if "new_clause" in value:
                value["new_clause"] = self._clause(
                    value.get("object_id") or context, value["new_clause"]
                )
        elif "source_id" in value and "target_id" in value:
            if "new_clause" in value:
                value["new_clause"] = self._clause(value["source_id"], value["new_clause"])
            if "existing_clause" in value:
                value["existing_clause"] = self._clause(
                    value["target_id"], value["existing_clause"]
                )
        elif "approved_id" in value and "existing_clause" in value:
            value["existing_clause"] = self._clause(value["approved_id"], value["existing_clause"])
        if "first_id" in value and "second_id" in value and isinstance(value.get("reason"), str):
            # An agent's comparison of two records may quote either of them.
            hidden: list[str] = []
            for key in ("first_id", "second_id"):
                if _is_decision_id(value[key]):
                    info = self._info(str(value[key]))
                    hidden += self._hidden(info)
                    if info.wording_source == HAND_TYPED and not self._own(info):
                        hidden += info.words
            value["reason"] = scrub(value["reason"], hidden, self.index)
        if "source_clause" in value:
            value["source_clause"] = self._clause(
                value.get("source_object_id"), value["source_clause"]
            )
        if "target_clause" in value:
            value["target_clause"] = self._clause(
                value.get("target_object_id"), value["target_clause"]
            )
        if "evidence_id" in value and "quote" in value and isinstance(value["quote"], str):
            eid = str(value["evidence_id"])
            section = value.get("section")
            if section is None:
                start = value.get("quote_start", value.get("start"))
                end = value.get("quote_end", value.get("end"))
                section = self.sections.get((eid, start, end))  # type: ignore[arg-type]
            if self._words_hidden(self.store.words(self.revs.get(eid), section)):
                value["quote"] = HIDDEN
        if "evidence_id" in value and "original_text" in value:
            rev = self.revs.get(str(value["evidence_id"]))
            if self._words_hidden(self.store.words(rev)):
                value["original_text"] = ""
                if "payload" in value:
                    value["payload"] = {}
                value["original_text_hidden"] = True
        if "claim_text" in value and _is_decision_id(context):
            value["claim_text"] = self._field(self._info(context), "summary", value["claim_text"])
        for item in value.values():
            if isinstance(item, dict | list):
                self._walk(item, context)


def present(db: Any, payload: Any, viewer: Viewer = NOBODY) -> Any:
    """``payload`` with every decision's wording as ``viewer`` may read it."""
    return Redactor(db, viewer).present(payload)


def public_records(db: Any, rows: list[dict]) -> list[dict]:
    """Copies of ``rows`` as anyone may read them: for text that leaves the service."""
    copies = [dict(r) for r in rows]
    Redactor(db, NOBODY).present(copies)
    return copies


def shown_titles(db: Any, ids: Iterable[str], viewer: Viewer) -> dict[str, tuple[str, bool]]:
    """Each decision's title as ``viewer`` may read it, and whether it is a written
    plain title: what ``present`` gives a record, without its other texts."""
    ids = list(ids)
    redactor = Redactor(db, viewer)
    redactor.infos = redactor.store.infos(ids)
    redactor.store.hidden_texts(redactor.infos)
    return {i: redactor._title(redactor._info(i)) for i in ids}


def public_titles(db: Any, ids: Iterable[str]) -> dict[str, str]:
    """Each decision's title as anyone may read it."""
    redactor = Redactor(db, NOBODY)
    redactor.infos = redactor.store.infos(ids)
    redactor.store.hidden_texts(redactor.infos)
    return {i: redactor.plain_title(info) for i, info in redactor.infos.items()}


def public_clause(db: Any, object_id: str, clause: str) -> str:
    """A judge's quoted clause of ``object_id`` as anyone may read it."""
    redactor = Redactor(db, NOBODY)
    redactor.infos = redactor.store.infos([object_id])
    redactor.store.hidden_texts(redactor.infos)
    return redactor._clause(object_id, clause)


# ── classifying stored records ───────────────────────────────────────────


def classify(
    row: Mapping[str, Any],
    *,
    answer: str | None = None,
    quotes: Iterable[str] = (),
    typist: str = "",
) -> tuple[str, str]:
    """``(wording_source, typed_by)`` for a decision row, from what is stored.

    ``answer`` is ``"option"`` or ``"typed"`` when the record came from a
    structured answer, else None. ``quotes`` are its stored evidence quotes.
    ``typist`` is the person whose words they would be.
    """
    human = row.get("author_kind") == "human"
    if answer is not None:
        if not human:
            return BOT_STEERING, ""
        if answer == ANSWER_OPTION:
            return PROMPT_ANSWER, ""
        return HAND_TYPED, identity(typist)
    if (
        not human
        or row.get("basis") == "migration"
        or str(row.get("source_id") or "").endswith(":agent-summary")
    ):
        return BOT_STEERING, ""
    # A person's record: their words unless an LLM wrote the stored text (an
    # agent's paraphrase of what they said, or a record they confirmed).
    if not row.get("model"):
        return HAND_TYPED, identity(typist)
    body = " ".join(str(row.get("body") or row.get("title") or "").split()).casefold()
    if body and body in {" ".join(q.split()).casefold() for q in quotes}:
        return HAND_TYPED, identity(typist)
    return BOT_STEERING, ""


def classify_ids(db: Any, ids: Iterable[str], *, force: bool = False) -> dict[str, int]:
    """Classify these decisions from their stored signals. Returns counts by kind.

    Without ``force`` only unclassified rows change, so a classification made
    when the record was written stands.
    """
    store = Store(db)
    counts = dict.fromkeys(WORDING_SOURCES, 0)
    wanted = sorted({i for i in ids if i})
    for chunk in _chunks(wanted):
        m = _marks(len(chunk))
        rows = db.execute(
            "SELECT id, author_kind, author, model, basis, source_id, title, body, wording_source "
            f"FROM registry_decisions WHERE id IN ({m})",
            chunk,
        )
        evidence: dict[str, list[tuple[str, str, str]]] = {}
        for oid, eid, quote, section in db.execute(
            "SELECT object_id, evidence_id, quote, section FROM registry_decision_evidence "
            f"WHERE object_id IN ({m})",
            chunk,
        ):
            evidence.setdefault(oid, []).append((eid, quote, section))
        humans: dict[str, str] = {}
        for oid, normalized, original in db.execute(
            "SELECT object_id, normalized_identity, original_identity FROM registry_attributions "
            "WHERE role IN ('decision_author', 'invoking_actor') AND actor_kind = 'human' "
            f"AND object_id IN ({m}) ORDER BY created_at",
            chunk,
        ):
            who = identity(normalized or original)
            if who:
                humans.setdefault(oid, who)
        revs = store.revisions(e[0] for found in evidence.values() for e in found)
        for row in rows:
            oid, author_kind, author, model, basis, source_id, title, body, current = row
            if current and not force:
                continue
            answer = None
            typist = ""
            for eid, _, _ in evidence.get(oid, []):
                rev = revs.get(eid)
                if rev is None or rev["source_system"] not in _session_systems():
                    continue
                typist = typist or store.subject(rev["corpus_id"], rev["source_id"])
                if _is_answer(rev["source_id"]):
                    labels = rev["source_labels"]
                    answer = "option" if labels.get(ANSWER_LABEL) == ANSWER_OPTION else "typed"
            typist = typist or humans.get(oid, "") or (author if "@" in str(author) else "")
            source, typed_by = classify(
                {
                    "author_kind": author_kind,
                    "model": model,
                    "basis": basis,
                    "source_id": source_id,
                    "title": title,
                    "body": body,
                },
                answer=answer,
                quotes=[
                    quote
                    for eid, quote, _ in evidence.get(oid, [])
                    if revs.get(eid, {}).get("source_type") != SIGNED_IN_SESSION_QUOTE
                ],
                typist=typist,
            )
            db.execute(
                "UPDATE registry_decisions SET wording_source = ?, typed_by = ? WHERE id = ?",
                (source, typed_by, oid),
            )
            counts[source] += 1
    return counts


def classify_pending(db: Any, *, batch: int = _BATCH, max_batches: int | None = None) -> dict:
    """Classify every unclassified decision, one short committed batch at a time."""
    totals = dict.fromkeys(WORDING_SOURCES, 0)
    done = 0
    after = ""
    while max_batches is None or done < max_batches:
        rows = db.execute(
            "SELECT id FROM registry_decisions WHERE wording_source = '' AND id > ? "
            f"ORDER BY id LIMIT {int(batch)}",
            (after,),
        )
        if not rows:
            break
        ids = [r[0] for r in rows]
        with db.transaction():
            counts = classify_ids(db, ids)
        for key, value in counts.items():
            totals[key] += value
        after = ids[-1]
        done += 1
    return totals
