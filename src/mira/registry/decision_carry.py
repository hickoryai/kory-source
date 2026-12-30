"""Carry the decision findings of one pull request from version to version.

A decision finding is a Blocker of the decision pass. Each one keeps the text of the lines it
is about (``ReviewComment.decision_basis``). While the pull request's diff still shows that
exact text and it can be told apart, the finding keeps its state on a new version:

* one that a person's decision settled stays settled, and is not raised again;
* one that is still open stays open under the same finding id, also when this review words it
  differently, does not report it, or cannot finish. It ends when its unchanged lines can no
  longer be located or when a live human decision is verified against this finding.

When the lines changed, nothing carries and the change is judged afresh. Only findings of the
same pull request are read.

A finding of this review is an earlier one only when the review names that one's id, both name
the same range, verbatim code and behavior, with the same kind and earlier decisions. A
different change on the same line keeps its own finding.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from typing import Any, NamedTuple

import unidiff

from mira.models import ReviewComment, Severity

logger = logging.getLogger(__name__)

# Lines on each side that tell apart lines whose own text is not unique, as in a diff hunk.
MARGIN = 3
# Text such as a lone bracket is never enough by itself to find a line again.
_WORD = re.compile(r"\w{3}")
CARRIED_NOTE = (
    "This finding is from an earlier version of this pull request. Its lines did not change, "
    "so it stays open."
)
# What ``required_decisions.anchor`` puts before the text of a finding it moved.
_MOVED = re.compile(r"\AThis finding is about `[^`\n]*`\. It is posted on this line [^\n]*\n\n")
_PLACE = re.compile(r"^(?P<path>[^\s:]+):(?P<first>\d+)(?:-(?P<last>\d+))?$")


def _word_char(char: str) -> bool:
    return char.isalnum() or char == "_" or ("a" + char).isidentifier()


def _literal_matches(text: str, clause: str) -> Iterator[int]:
    """Yield overlapping starts of a nonempty clause using Knuth–Morris–Pratt."""
    # Each entry is the longest proper prefix that is also a suffix at that position.
    prefixes = [0] * len(clause)
    matched = 0
    for index in range(1, len(clause)):
        char = clause[index]
        while matched and char != clause[matched]:
            matched = prefixes[matched - 1]
        if char == clause[matched]:
            matched += 1
        prefixes[index] = matched

    matched = 0
    for index, char in enumerate(text):
        while matched and char != clause[matched]:
            matched = prefixes[matched - 1]
        if char == clause[matched]:
            matched += 1
        if matched == len(clause):
            yield index + 1 - matched
            matched = prefixes[matched - 1]


class Place(NamedTuple):
    path: str
    first: int
    last: int


def place_of(anchor: Any) -> Place | None:
    """``path:line`` or ``path:first-last``, as the reviewer states it."""
    found = _PLACE.match(" ".join(anchor.split())) if isinstance(anchor, str) else None
    if found is None:
        return None
    first = int(found["first"])
    return Place(found["path"], first, max(first, int(found["last"] or first)))


class DiffLines:
    """The right-side lines of a pull request's diff, by file and hunk."""

    def __init__(self, diff_text: str) -> None:
        self.files: dict[str, list[tuple[int, list[str]]]] = {}
        try:
            for file in unidiff.PatchSet(diff_text):
                self.files[file.path] = [
                    (
                        hunk.target_start,
                        [line.value.rstrip("\r\n") for line in hunk if line.target_line_no],
                    )
                    for hunk in file
                ]
        except (unidiff.UnidiffParseError, ValueError):
            logger.warning("no decision finding can carry: the diff could not be read")
            self.files = {}

    def _starts(self, path: str, text: Sequence[str]) -> list[int]:
        """The line number of each place in ``path`` that shows exactly ``text``."""
        size = len(text)
        return [
            start + index
            for start, lines in self.files.get(path, [])
            for index in range(len(lines) - size + 1)
            if lines[index : index + size] == list(text)
        ]

    def basis(self, place: Place | None) -> dict[str, Any]:
        """The place and the text of its lines, or {} when nothing could tell them apart later."""
        if place is None:
            return {}
        for start, lines in self.files.get(place.path, []):
            if not start <= place.first <= place.last < start + len(lines):
                continue
            begin = max(0, place.first - start - MARGIN)
            text = lines[begin : place.last - start + MARGIN + 1]
            own = lines[place.first - start : place.last - start + 1]
            unique = bool(_WORD.search("\n".join(own))) and len(self._starts(place.path, own)) == 1
            if not unique and len(self._starts(place.path, text)) != 1:
                return {}
            return {
                "path": place.path,
                "first": place.first,
                "last": place.last,
                "lead": place.first - start - begin,
                "text": text,
                "unique": unique,
            }
        return {}

    def anchor(self, place: Place | None, clause: str) -> tuple[Place | None, str]:
        """Give a quote its full range when it identifies code at the submitted anchor."""
        if place is None or not _WORD.search(clause):
            return place, ""
        extra = clause.count("\n")
        starts_with_word = _word_char(clause[0])
        ends_with_word = _word_char(clause[-1])
        for start, lines in self.files.get(place.path, []):
            if not start <= place.first <= place.last < start + len(lines):
                continue
            lead = max(0, place.first - start - extra)
            text = "\n".join(lines[lead : place.last - start + extra + 1])
            anchored = None
            previous = 0
            first = start + lead
            for match in _literal_matches(text, clause):
                end = match + len(clause)
                if starts_with_word and match > 0 and _word_char(text[match - 1]):
                    continue
                if ends_with_word and end < len(text) and _word_char(text[end]):
                    continue
                first += text.count("\n", previous, match)
                previous = match
                last = first + extra
                if first > place.last or last < place.first:
                    continue
                candidate = Place(place.path, min(first, place.first), max(last, place.last))
                if anchored is not None and anchored != candidate:
                    return place, ""
                anchored = candidate
            if anchored is not None:
                return anchored, clause
            break
        return place, ""

    def _continuous(self, place: Place, before: Sequence[str], after: Sequence[str]) -> bool:
        """Find independent neighboring lines that still locate this occurrence."""
        anchors = []
        for side, old_lines in ((-1, list(reversed(before))), (1, after)):
            for distance, line in enumerate(old_lines, 1):
                if not line.strip():
                    continue
                hits = self._starts(place.path, [line])
                if len(hits) == 1:
                    edge = place.first if side == -1 else place.last
                    gap = (hits[0] - edge) * side
                    if gap <= 0:
                        return False
                    anchors.append((gap, distance))
                    break
        # With a landmark on only one side, require that its distance held too.
        # A copied line elsewhere in the file must not borrow a finding.
        return len(anchors) == 2 or any(gap == distance for gap, distance in anchors)

    def find(self, basis: dict[str, Any]) -> Place | None:
        """Return the same unchanged occurrence in this diff, when identifiable."""
        try:
            path, text, lead = basis["path"], basis["text"], int(basis["lead"])
            more = int(basis["last"]) - int(basis["first"])
            end = lead + more + 1
            own = text[lead:end]
            if not own:
                return None
            starts = [start + lead for start in self._starts(path, text)]
            if len(starts) == 1:
                return Place(path, starts[0], starts[0] + more)
            if not basis["unique"]:
                return None
            starts = self._starts(path, own)
            if len(starts) == 1:
                place = Place(path, starts[0], starts[0] + more)
                if self._continuous(place, text[:lead], text[end:]):
                    return place
            return None
        except (KeyError, TypeError, ValueError):
            return None


@dataclass(frozen=True)
class Subject:
    """What a finding is about, to check a review's claim that it repeats an earlier one."""

    conflict: bool
    # The major change of an addition. A conflict has none.
    kind: str
    # The earlier decisions a conflict departs from.
    decisions: frozenset[str]
    place: Place | None
    clause: str
    behavior: str

    def agrees(self, other: Subject) -> bool:
        """Match the exact range, quoted code, behavior and rules of a repeat."""
        return self.place is not None and bool(self.clause and self.behavior) and self == other


@dataclass(frozen=True)
class Earlier:
    """One finding of an earlier version whose lines did not change."""

    key: str
    head: str
    settled_by: str
    subject: Subject
    comment: ReviewComment
    # Whether the lines next to it changed since.
    edited_nearby: bool = False

    def repeated_by(self, claim: str, subject: Subject) -> bool:
        """Whether a finding that claims to repeat the id ``claim`` is this one."""
        return claim == self.key and self.subject.agrees(subject)


def subject_of(comment: ReviewComment, place: Place | None) -> Subject:
    basis = comment.decision_basis
    decisions = frozenset(basis.get("decisions") or ())
    return Subject(
        bool(decisions),
        str(basis.get("kind") or ""),
        decisions,
        place,
        str(basis.get("clause") or ""),
        str(basis.get("behavior") or ""),
    )


def _own_text(body: str) -> str:
    """The finding without the notes about where and why it is posted."""
    body = _MOVED.sub("", body)
    return body.removeprefix(f"{CARRIED_NOTE}\n\n")


def _comment(row: Any) -> ReviewComment | None:
    try:
        data = json.loads(row.finding_json)
        comment = ReviewComment(**{**data, "severity": Severity(int(data["severity"]))})
    except (ValueError, TypeError, KeyError):
        return None
    usable = comment.source_pass == "decisions" and isinstance(comment.decision_basis, dict)
    return comment if usable else None


class Carry:
    """The findings of earlier versions that hold on this one, and what the review said of them."""

    def __init__(self, diff: DiffLines, settled: list[Earlier], still_open: list[Earlier]) -> None:
        self.diff = diff
        self.settled = settled
        self.open = still_open

    def prompt(self) -> list[dict[str, Any]]:
        """What the reviewer is told."""
        rows = []
        for state, group in (("settled", self.settled), ("open", self.open)):
            for item in group:
                place = item.subject.place
                assert place is not None
                rows.append(
                    {
                        "id": item.key,
                        "state": state,
                        "file_anchor": f"{place.path}:{place.first}"
                        + (f"-{place.last}" if place.last > place.first else ""),
                        "edited_nearby": item.edited_nearby,
                        "title": item.comment.title,
                        "finding": item.comment.body,
                        "major_change": item.subject.kind,
                        "pr_clause": item.subject.clause,
                        "behavior": item.comment.decision_basis.get("behavior_text", ""),
                        "decision_ids": sorted(item.subject.decisions),
                        "settled_by": item.settled_by,
                    }
                )
        return rows

    def settled_as(self, claim: str, subject: Subject) -> Earlier | None:
        return next((item for item in self.settled if item.repeated_by(claim, subject)), None)

    def apply(
        self, comments: list[ReviewComment], *, approved: Iterable[str] = ()
    ) -> tuple[list[ReviewComment], list[ReviewComment]]:
        """``comments`` under their earlier finding ids, and the open ones they do not repeat."""
        closed = set(approved)
        left = [item for item in self.open if item.key not in closed]
        out = []
        for comment in comments:
            subject = subject_of(comment, basis_place(comment.decision_basis))
            claim = str(comment.decision_basis.get("repeats") or "")
            match = next((item for item in left if item.repeated_by(claim, subject)), None)
            if match is not None:
                left.remove(match)
                comment = replace(comment, decision_key=match.key)
            out.append(comment)
        return out, [item.comment for item in left]


def basis_place(basis: dict[str, Any]) -> Place | None:
    if not basis.get("path"):
        return None
    return Place(basis["path"], int(basis["first"]), int(basis["last"]))


def load(rows: Iterable[Any], last_head: str, diff_text: str, *, current_head: str) -> Carry:
    """What carries to the version ``diff_text`` shows.

    ``rows``: every recorded finding of this pull request. Open findings carry from the
    last reviewed version and from an earlier review of the current head. The caller
    validates the liveness of every settled decision.
    """
    from mira.registry.required_decisions import STATUS_RESOLVED

    diff = DiffLines(diff_text)
    settled: dict[str, Earlier] = {}
    still_open: dict[str, Earlier] = {}
    for row in rows:
        done = row.status == STATUS_RESOLVED
        if not done and row.head_sha not in (last_head, current_head):
            continue
        comment = _comment(row)
        place = diff.find(comment.decision_basis) if comment is not None else None
        if comment is None or place is None:
            continue
        # The lines around it can be new. ``find`` told these lines apart, so ``basis`` can too.
        seen = diff.basis(place)
        old = comment.decision_basis
        basis = {
            **old,
            **seen,
        }
        moved = replace(
            comment,
            path=place.path,
            line=place.first,
            end_line=None,
            body=f"{CARRIED_NOTE}\n\n{_own_text(comment.body)}",
            decision_key=row.finding_key,
            decision_basis=basis,
        )
        item = Earlier(
            row.finding_key,
            row.head_sha,
            row.decision_id if done else "",
            subject_of(moved, place),
            moved,
            edited_nearby=seen.get("text") != old.get("text"),
        )
        (settled if done else still_open)[row.finding_key] = item
    # A decision accepted on any version settles that finding on the later ones, and no other.
    return Carry(diff, list(settled.values()), list(still_open.values()))
