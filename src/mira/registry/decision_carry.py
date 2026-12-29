"""Carry the decision findings of one pull request from version to version.

A decision finding is a Blocker of the decision pass. Each one keeps the text of the lines it
is about (``ReviewComment.decision_basis``). While the pull request's diff still shows that
exact text and it can be told apart, the finding keeps its state on a new version:

* one that a person's decision settled stays settled, and is not raised again;
* one that is still open stays open under the same finding id, also when this review words it
  differently, does not report it, or cannot finish. It ends when the review says that the
  change is gone, or that a person's live decision now covers it.

When the lines changed, nothing carries and the change is judged afresh. Only findings of the
same pull request are read.

A finding of this review is an earlier one only when the review names that one's id, both are
about the same lines, and both are the same kind of finding: the same earlier decision, or the
same kind of major change. Being near an earlier finding is never enough, so one approval
cannot cover a second change next to it, or on the same line.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Sequence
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

    def find(self, basis: dict[str, Any]) -> Place | None:
        """Where the unchanged lines of an earlier finding are now, or None.

        Lines that were unique are found by their own text, so an edit next to them does not
        matter. Other lines are found only together with the lines around them.
        """
        try:
            path, text, lead = basis["path"], basis["text"], int(basis["lead"])
            more = int(basis["last"]) - int(basis["first"])
            own = text[lead : lead + more + 1]
            if not own:
                return None
            starts = self._starts(path, own) if basis["unique"] else []
            if len(starts) != 1:
                starts = [start + lead for start in self._starts(path, text)]
            return Place(path, starts[0], starts[0] + more) if len(starts) == 1 else None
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

    def agrees(self, other: Subject) -> bool:
        """Whether both can be one finding. Two different ones can agree: it proves nothing."""
        if self.place is None or other.place is None or self.conflict != other.conflict:
            return False
        if self.place.path != other.place.path:
            return False
        if self.place.first > other.place.last or other.place.first > self.place.last:
            return False
        if self.conflict:
            return bool(self.decisions & other.decisions)
        return self.kind == other.kind


@dataclass(frozen=True)
class Earlier:
    """One finding of an earlier version whose lines did not change."""

    key: str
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
    return Subject(bool(decisions), str(basis.get("kind") or ""), decisions, place)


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
        # Finding ids the last answer ended.
        self.ended: set[str] = set()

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
                        "decision_ids": sorted(item.subject.decisions),
                        "settled_by": item.settled_by,
                    }
                )
        return rows

    def settled_as(self, claim: str, subject: Subject) -> Earlier | None:
        return next((item for item in self.settled if item.repeated_by(claim, subject)), None)

    def apply(
        self, comments: list[ReviewComment]
    ) -> tuple[list[ReviewComment], list[ReviewComment]]:
        """``comments`` under their earlier finding ids, and the open ones they do not repeat."""
        left = list(self.open)
        out = []
        for comment in comments:
            subject = subject_of(comment, _stored_place(comment))
            claim = str(comment.decision_basis.get("repeats") or "")
            match = next((item for item in left if item.repeated_by(claim, subject)), None)
            if match is not None:
                left.remove(match)
                comment = replace(comment, decision_key=match.key)
            out.append(comment)
        return out, [item.comment for item in left if item.key not in self.ended]


def _stored_place(comment: ReviewComment) -> Place | None:
    basis = comment.decision_basis
    if not basis.get("path"):
        return None
    return Place(basis["path"], int(basis["first"]), int(basis["last"]))


def load(rows: Iterable[Any], last_head: str, diff_text: str, holds: Any) -> Carry:
    """What carries to the version ``diff_text`` shows.

    ``rows``: every recorded finding of this pull request. An open one counts only from
    ``last_head``, the version reviewed before this one: a later review that no longer had it
    ended it. ``holds``: whether a decision id is still a person's live decision.
    """
    from mira.registry.required_decisions import STATUS_RESOLVED

    diff = DiffLines(diff_text)
    settled: dict[str, Earlier] = {}
    still_open: dict[str, Earlier] = {}
    for row in rows:
        done = row.status == STATUS_RESOLVED
        if not done and row.head_sha != last_head:
            continue
        comment = _comment(row)
        place = diff.find(comment.decision_basis) if comment is not None else None
        if comment is None or place is None or (done and not holds(row.decision_id)):
            continue
        # The lines around it can be new. ``find`` told these lines apart, so ``basis`` can too.
        seen = diff.basis(place)
        old = comment.decision_basis
        basis = {**seen, **{name: old[name] for name in ("kind", "decisions") if name in old}}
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
            row.decision_id if done else "",
            subject_of(moved, place),
            moved,
            edited_nearby=seen.get("text") != old.get("text"),
        )
        (settled if done else still_open)[row.finding_key] = item
    # A decision accepted on any version settles that finding on the later ones, and no other.
    left = [item for key, item in still_open.items() if key not in settled]
    return Carry(diff, list(settled.values()), left)
