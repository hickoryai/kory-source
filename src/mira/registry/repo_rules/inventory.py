"""Account for every active dashboard rule before a repository moves to Git-only rules.

Dashboard rules (enabled global rules and the repository's own rules) apply to
every file a review sees. A Git rule is their equivalent only if a review would
show it for every file too, so the check is:

- ``verified``: every sentence of the dashboard rule appears in whole-repository
  Git rule text (the root ``AGENTS.md``, its imports, or what it tells readers
  to follow), within the part of that text every review is sure to show.
- ``scope_mismatch``: the text appears only in a nested ``AGENTS.md`` or a
  document pulled in for a folder. Matching words with a narrower scope is not
  equivalence.
- ``beyond_budget``: the text is in whole-repository rule text, but past what a
  review shows within the rule budget.
- ``partial``: some sentences appear at whole-repository scope, others do not.
- ``missing``: no Git equivalent.

Each dashboard rule is split into rule units and sentences, and each sentence
must equal a whole sentence of a Git rule unit after removing Markdown markup,
list markers, case and spacing (:func:`mira.registry.repo_rules.resolve.normalize`).
Containment is not enough ("use X" is not "don't use X"), and nothing is
fuzzy: a near miss keeps the repository in preparation.

A repository reaches parity when every active dashboard rule is ``verified``
at the snapshot's revision. :mod:`mira.registry.repo_rules.mirror` then latches the
repository to Git-only rules. Nothing un-latches it, and there is no way to
waive a dashboard rule: an unmatched rule keeps the repository in preparation
until a merged Git rule covers it.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from typing import Any

from mira.registry.repo_rules.resolve import (
    Budget,
    RuleSet,
    Source,
    normalize,
    parse_rules,
    root_visible_text,
    sentences,
)

logger = logging.getLogger(__name__)

VERIFIED = "verified"
SCOPE_MISMATCH = "scope_mismatch"
BEYOND_BUDGET = "beyond_budget"
PARTIAL = "partial"
MISSING = "missing"


@dataclass(frozen=True)
class DashboardRule:
    kind: str  # "global" | "repo"
    id: int
    title: str
    content: str


@dataclass(frozen=True)
class Location:
    path: str
    line: int
    section: str
    scopes: tuple[str, ...]


@dataclass
class Match:
    kind: str
    id: int
    title: str
    content: str
    status: str
    locations: list[Location] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


@dataclass
class Report:
    revision: str
    matches: list[Match] = field(default_factory=list)
    error: str = ""

    @property
    def unmatched(self) -> list[Match]:
        return [m for m in self.matches if m.status != VERIFIED]

    @property
    def parity(self) -> bool:
        return not self.error and not self.unmatched

    def to_json(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "parity": self.parity,
            "error": self.error,
            "unmatched": len(self.unmatched),
            "matches": [asdict(m) for m in self.matches],
        }


def active_dashboard_rules(
    db: Any, owner: str, repo: str, platform: str = "github"
) -> list[DashboardRule]:
    """Enabled global rules, then this repository's rules. Raises if either can't be read."""
    rules = [
        DashboardRule("global", r.id, r.title, r.content)
        for r in sorted(db.list_global_rules(), key=lambda r: r.id)
        if r.enabled
    ]
    from mira.index.store import IndexStore

    store = IndexStore.open(owner, repo, platform=platform)
    try:
        entries = store.list_review_context()
    finally:
        store.close()
    rules.extend(
        DashboardRule("repo", e.id, e.title, e.content) for e in sorted(entries, key=lambda e: e.id)
    )
    return rules


def _sentence_index(sources: list[Source]) -> dict[str, list[Location]]:
    """Each normalized sentence of each rule unit, with where it is."""
    index: dict[str, list[Location]] = {}
    for source in sources:
        for unit in parse_rules(source):
            loc = Location(unit.path, unit.line, unit.section, source.scopes)
            for part in sentences(unit.text):
                index.setdefault(part, []).append(loc)
    return index


def _dashboard_sentences(rule: DashboardRule) -> list[str]:
    body = rule.content if normalize(rule.content) else rule.title
    pseudo = Source("dashboard", "agents", ("",), body)
    parts: list[str] = []
    for unit in parse_rules(pseudo):
        parts.extend(p for p in sentences(unit.text) if p not in parts)
    return parts


@dataclass
class _Indexes:
    shown: dict[str, list[Location]]
    root: dict[str, list[Location]]
    nested: dict[str, list[Location]]


def _indexes(ruleset: RuleSet, budget: Budget) -> _Indexes:
    return _Indexes(
        shown=_sentence_index(root_visible_text(ruleset, budget)),
        root=_sentence_index([s for s in ruleset.sources if "" in s.scopes]),
        nested=_sentence_index([s for s in ruleset.sources if "" not in s.scopes]),
    )


def _unique(locations: list[Location]) -> list[Location]:
    out: list[Location] = []
    for loc in locations:
        if loc not in out:
            out.append(loc)
    return out


def match_rule(rule: DashboardRule, idx: _Indexes) -> Match:
    """Whole sentences only: a dashboard sentence matches an equal Git sentence."""
    parts = _dashboard_sentences(rule)
    out = Match(rule.kind, rule.id, rule.title, rule.content, MISSING)
    if not parts:
        out.missing = [rule.title]
        return out
    out.missing = [p for p in parts if p not in idx.shown]
    if not out.missing:
        out.status = VERIFIED
        out.locations = _unique([idx.shown[p][0] for p in parts])
        return out
    whole_repo = [p for p in parts if p in idx.shown or p in idx.root]
    if all(p in idx.root for p in parts):
        out.status = BEYOND_BUDGET
        out.locations = _unique([idx.root[p][0] for p in out.missing])
    elif whole_repo:
        # Part of it applies to the whole repository; the rest is missing or only in
        # a folder. Either way the dashboard rule is not fully covered.
        out.status = PARTIAL
        out.locations = _unique([(idx.shown.get(p) or idx.root[p])[0] for p in whole_repo])
    elif any(p in idx.nested for p in out.missing):
        out.status = SCOPE_MISMATCH
        out.locations = _unique([loc for p in out.missing for loc in idx.nested.get(p, [])[:3]])
    return out


def check(rules: list[DashboardRule], ruleset: RuleSet, budget: Budget | None = None) -> Report:
    idx = _indexes(ruleset, budget or Budget.from_env())
    return Report(revision=ruleset.revision, matches=[match_rule(r, idx) for r in rules])


def check_repo(
    db: Any, owner: str, repo: str, ruleset: RuleSet, *, platform: str = "github"
) -> Report:
    """The inventory for one repository. A dashboard read failure blocks parity."""
    try:
        rules = active_dashboard_rules(db, owner, repo, platform)
    except Exception as exc:
        logger.warning("Dashboard rule inventory of %s/%s failed: %s", owner, repo, exc)
        return Report(revision=ruleset.revision, error=f"dashboard rules unreadable: {exc}")
    return check(rules, ruleset)


def from_json(data: dict[str, Any] | None) -> Report | None:
    if not data:
        return None
    return Report(
        revision=str(data.get("revision") or ""),
        error=str(data.get("error") or ""),
        matches=[
            Match(
                **{
                    **m,
                    "locations": [
                        Location(**{**loc, "scopes": tuple(loc.get("scopes") or ())})
                        for loc in m.get("locations", [])
                    ],
                }
            )
            for m in data.get("matches", [])
        ],
    )
