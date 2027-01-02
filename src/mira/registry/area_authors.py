"""Whose area a new decision would change, and which live decisions make up that area.

The area is the live shared decisions tied to the same files, symbols or concepts,
and those of people that share words with the new one. A person is an author of it
who made one of those decisions, wrote a fifth or more of the past year's merged
pull requests to its files, or is listed as the owner of its page or monitors.
A Personal decision is never part of an area and never makes an author.
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import cached_property
from typing import Any

from mira.index.repository_identity import RepositoryIdentities
from mira.registry import access as _access
from mira.registry import readable_words as _readable_words
from mira.registry import repository_scope, wording
from mira.registry import search_words as _search_words
from mira.registry import tables as _tables
from mira.registry.access import AccessContext
from mira.registry.conflicts import MAX_CANDIDATES
from mira.registry.model import RegistryError
from mira.registry.service import (
    _IN_BATCH,
    _TOUCH_LIVE,
    Registry,
    _candidate_rank,
    _index_words,
    _search_words_readable,
    _word_literals,
    _words,
)

SOURCES = ("page", "monitor")
CHANGE_SHARE = 0.2
YEAR_SECONDS = 365 * 86400
MAX_OWNERS = 5000
# More paths than this add little to whose files they are, and make one query long.
_MAX_PATHS = 20
_AREA_LIVE = f"{_TOUCH_LIVE} AND {_access.SHARED_SQL}"

# A platform of None is ambiguous. An empty platform is a legacy repository reference.
Path = tuple[str, str, str | None]  # (repository, path, platform); a trailing "/" marks a directory


@dataclass(frozen=True)
class Area:
    """Decisions to compare a new one with, and who made each (empty when unknown)."""

    decisions: list[dict]
    owners: dict[str, frozenset[str]]
    # The place in the text of the passage it matches; -1 for what the text names.
    passage: int = -1


def shown_author(row: dict, owners: frozenset[str]) -> str:
    """The name to show for a decision: an email address before an account id."""
    return min(owners, key=lambda who: ("@" not in who, who), default=row["author"])


def find(
    reg: Registry,
    obj: dict,
    fields: dict,
    people: frozenset[str],
    access: AccessContext,
    old: dict | None = None,
) -> Area | None:
    """The area ``obj`` would change, or None when ``people`` are not to be asked about it.

    None when they are an author of it, when no source names an author, and when
    there is no decision to compare. ``obj`` itself, when it is stored, is no part of
    the area. ``old`` is a decision it is to replace, which always is.
    """
    paths = _paths(obj, fields.get("anchors") or [])
    rows = [row for row in _tied(reg, obj, fields, access) if row["id"] != obj["id"]]
    if old is not None:
        rows = [old, *(row for row in rows if row["id"] != old["id"])]
    if _made_one(reg, rows, people):
        return None
    if old is not None and paths:
        # Its files count too: the new decision names other ones.
        paths = list(dict.fromkeys([*_anchor_paths(reg, [old]), *paths]))
    # Before the word search, which an author of the named files does not need.
    named = listed(reg.db, paths) if paths else None
    if named and named & people:
        return None
    history_db, by_repo = _history_paths(paths, _history)
    github_people = _github_people(reg) if history_db is not None else {}
    frequent = None
    # Only a linked saver can qualify from history before there is an area.
    if people.intersection(github_people.values()):
        frequent = _frequent(history_db, by_repo, github_people)
        if frequent & people:
            return None
    near: list[dict] = []
    if (free := MAX_CANDIDATES - len(rows)) > 0:
        # The slow part on a large registry, so only once the tied decisions leave room.
        words = _words(f"{obj['title']} {obj['summary']} {obj['body']}")
        seen = {obj["id"], *(row["id"] for row in rows)}
        near, _ = reg._human_word_candidates(words, seen, free, access, obj)
    return _others(
        reg,
        rows,
        near,
        paths or None,
        people,
        reg.decision_owners,
        _history,
        named=named,
        history_paths=(history_db, by_repo) if paths else None,
        github_people=github_people if paths else None,
        frequent=frequent,
    )


def _others(
    reg: Registry,
    rows: list[dict],
    near: list[dict],
    paths: list[Path] | None,
    people: frozenset[str],
    owners_of: Callable[[dict], frozenset[str]],
    history: Callable[[], Any],
    *,
    named: frozenset[str] | None = None,
    history_paths: tuple[Any, dict[str, list[str]]] | None = None,
    github_people: dict[str, str] | None = None,
    frequent: frozenset[str] | None = None,
) -> Area | None:
    """The area of the tied decisions ``rows``, else of the matches ``near``; see ``find``."""
    area = rows or near
    if not area or (not rows and any(owners_of(row) & people for row in near)):
        return None
    if paths is None:
        paths = _anchor_paths(reg, area[:MAX_CANDIDATES])
    if named is None:
        named = listed(reg.db, paths)
    if named & people:
        return None
    if frequent is None:
        if history_paths is None:
            history_paths = _history_paths(paths, history)
        history_db, by_repo = history_paths
        if github_people is None:
            github_people = _github_people(reg) if history_db is not None else {}
        frequent = _frequent(history_db, by_repo, github_people)
        if frequent & people:
            return None
    named |= frequent
    compared, owners = [], {}
    for row in [*rows[:MAX_CANDIDATES], *near][:MAX_CANDIDATES]:
        made_by = owners_of(row)
        if not made_by & people:
            compared.append(row)
            owners[row["id"]] = made_by
    if not compared or not (named or any(owners.values()) or _anyone(reg, rows)):
        return None
    return Area(compared, owners)


@dataclass(frozen=True)
class _About:
    """The repositories that a text is about: its writer's own one, and each that it names."""

    text: str = ""
    home: str = ""
    platform: str = ""

    @cached_property
    def _identities(self) -> RepositoryIdentities:
        return RepositoryIdentities(())

    @cached_property
    def _lower_text(self) -> str:
        return self.text.lower()

    def covers(self, repo: str, platform: str, *, unnamed: bool = False) -> bool:
        """Decisions may apply everywhere, in the checkout, or in a repository named in the text."""
        if not repo or (
            repo == self.home and (not platform or not self.platform or platform == self.platform)
        ):
            return True
        named = self._named_platforms(repo)
        if not named:
            return unnamed
        return not platform or platform in named or (repo != self.home and "" in named)

    def _named_platforms(self, repo: str) -> set[str]:
        if repo not in self._lower_text:
            return set()
        named = rf"(?<![\w./-]){_REPO_PREFIX}{re.escape(repo)}(?:\.git)?(?![\w-]|\.\w)"
        return {
            qualifier or self._identities.platform_for_host(host)
            for host, qualifier in re.findall(named, self._lower_text)
        }

    def file_platform(self, repo: str, platform: str | None) -> str | None:
        if platform != "":
            return platform
        named = self._named_platforms(repo) - {""} if repo else set()
        if repo == self.home and self.platform:
            named.add(self.platform)
        if len(named) > 1:
            return None
        return next(iter(named), "")


# How many words of a text are read at once.
_WORD_BATCH = 50
# Only collect extra request clues that at most this many readable decisions use.
_GOAL_POSTINGS = 8
# Receives each word's readable decisions, and every decision that the search covers.
# The flag marks the words of the request.
_IndexedWords = Callable[[dict[str, list[str]], Collection[str], bool], None]
# A paragraph, or one item of a list.
_PASSAGE = re.compile(r"\n[ \t]*\n|\n(?=[ \t]*(?:[-*+]|\d+[.)])[ \t])")
# A file with its folder. A bare name such as README.md says nothing about the repository.
_NAMED_FILE = re.compile(r"(?<![\w./-])(?:[\w.-]+/)+[\w-][\w.-]*\.\w+")
_CITED = re.compile(r"\b(?:dec|reg)_[a-f0-9]+\b")


def of_text(
    reg: Registry,
    text: str,
    people: frozenset[str],
    access: AccessContext,
    earlier: Iterable[str] = (),
    home: str = "",
    platform: str = "",
    file_decisions: set[str] | None = None,
    indexed_words: _IndexedWords | None = None,
    goal_words: frozenset[str] = frozenset(),
) -> Iterator[Area]:
    """The areas of other authors that a plan or ticket would change, one at a time.

    First the decisions ``earlier`` that a check of this text found, then each decision that
    the text names, then every file it names, then for each passage the decisions that share
    words with it. ``home`` is the repository its writer works in, on ``platform``. A plan covers several
    topics, so its writer can be an author of one area only. A search past its reader's
    deadline ends with an error, after the areas that were complete by then. If supplied,
    ``file_decisions`` collects matching file anchors, including the caller's own records.
    ``indexed_words`` can consume the postings of the text's words. After the last area it
    also receives the sparse ones among ``goal_words``.
    """
    with _history_until(reg.db.search_deadline) as history:
        about = _About(text, home.strip().lower(), platform.strip().lower())
        yield from _areas(
            reg,
            about,
            people,
            access,
            earlier,
            lambda: history,
            file_decisions,
            indexed_words,
            goal_words,
        )


def _areas(
    reg: Registry,
    about: _About,
    people: frozenset[str],
    access: AccessContext,
    earlier: Iterable[str],
    history: Callable[[], Any],
    file_decisions: set[str] | None,
    indexed_words: _IndexedWords | None,
    goal_words: frozenset[str],
) -> Iterator[Area]:
    """What ``of_text`` finds, with the past changes read from ``history``."""
    text = about.text
    made: dict[str, frozenset[str]] = {}
    anchored: dict[str, list[Path]] = {}

    def owners_of(row: dict) -> frozenset[str]:
        if row["id"] not in made:
            made[row["id"]] = reg.decision_owners(row)
        return made[row["id"]]

    def paths_of(row: dict) -> list[Path]:
        if row["id"] not in anchored:
            anchored[row["id"]] = [
                (repo, path, about.file_platform(repo, platform))
                for repo, path, platform in _paths(row, reg.anchors(row["id"]))
            ]
        return anchored[row["id"]]

    before = set(earlier)
    named = _by_id(reg, [*sorted(before), *_CITED.findall(text)], access)
    for row in named:
        if owners_of(row) & people:
            continue
        if row["id"] in before:
            yield Area([row], {row["id"]: owners_of(row)})
        elif area := _others(reg, [row], [], paths_of(row), people, owners_of, history):
            yield area
    passages = list(dict.fromkeys(_PASSAGE.split(_CITED.sub("", text))))
    tied: list[set[str]] = []
    for passage in passages:
        on_files = _on_files(reg, _NAMED_FILE.findall(passage), access, about)
        ids = {row["id"] for rows in on_files.values() for row in rows}
        tied.append(ids)
        if file_decisions is not None:
            file_decisions.update(ids)
        for path, rows in on_files.items():
            reg.db.check_search_deadline()
            if not _made_one(reg, rows, people) and (
                area := _others(reg, rows, [], [path], people, owners_of, history)
            ):
                yield area
    for place, near in _matches(
        reg, passages, tied, people, access, about, indexed_words, goal_words
    ):
        for rows, paths in _word_groups(near, paths_of, about):
            reg.db.check_search_deadline()
            if area := _others(reg, [], rows, paths, people, owners_of, history):
                yield replace(area, passage=place)


def _word_groups(
    rows: Iterable[dict], paths_of: Callable[[dict], list[Path]], about: _About
) -> Iterable[tuple[list[dict], list[Path]]]:
    """Group comparisons by the repository evidence the ownership checks will use."""
    groups: dict[tuple[str, str | None], tuple[list[dict], list[Path]]] = {}
    for row in rows:
        row_paths: dict[tuple[str, str | None], list[Path]] = {}
        paths = paths_of(row)
        covered = [place for place in paths if about.covers(place[0], place[2] or "")]
        for repo, path, platform in covered or paths:
            row_paths.setdefault((repo, platform), []).append((repo, path, platform))
        if not row_paths:
            repo = str(row["repo"] or "").strip().lower() if row["scope"] == "repo" else ""
            platform = (
                about.file_platform(repo, str(row["repo_platform"] or "").lower()) if repo else ""
            )
            row_paths[repo, platform] = []
        for key, paths in row_paths.items():
            decisions, files = groups.setdefault(key, ([], []))
            decisions.append(row)
            files.extend(paths)
    return ((decisions, list(dict.fromkeys(paths))) for decisions, paths in groups.values())


def _by_id(reg: Registry, ids: Iterable[str], access: AccessContext) -> list[dict]:
    """The live shared decisions among ``ids`` that ``access`` reads, in the order given."""
    wanted = list(dict.fromkeys(ids))
    rows: dict[str, dict] = {}
    for start in range(0, len(wanted), _IN_BATCH):
        batch = wanted[start : start + _IN_BATCH]
        marks = ", ".join("?" for _ in batch)
        for row in reg._select_visible(access, f"id IN ({marks}) AND {_AREA_LIVE}", batch):
            rows[row["id"]] = row
    return [rows[i] for i in wanted if i in rows]


def _matches(
    reg: Registry,
    passages: list[str],
    tied: list[set[str]],
    people: frozenset[str],
    access: AccessContext,
    about: _About,
    indexed_words: _IndexedWords | None = None,
    goal_words: frozenset[str] = frozenset(),
) -> Iterator[tuple[int, list[dict]]]:
    """For each passage, its place and people's live shared decisions that share most words.

    A passage comes as soon as no other decision can be among its best, so a search that
    runs out of time on a longer one keeps it.

    ``tied`` names the decisions on each passage's files, which were looked at already. The
    words are read once for all passages. ``_human_word_candidates`` for each of them would
    take many times as long. A decision that is not indexed yet is not found.
    """
    words = [set(_index_words(_words(passage))) for passage in passages]
    proposal_words = set().union(*words)
    scope = _word_scope(reg, people, access, about)
    uses = _uses(reg, proposal_words, scope)
    if indexed_words is not None:
        indexed_words({word: uses.get(word, []) for word in proposal_words}, scope.live, False)
    ranks = []
    for each, known in zip(words, tied, strict=True):
        shared = Counter(i for word in each & uses.keys() for i in uses[word])
        ranks.append(_Rank(each, {i: n for i, n in shared.items() if i not in known}))
    # The index also holds words of a person that another decision copies. A decision never
    # shares more words than it has in the index, so reading on in that order is exact.
    reader = _readable_words.Reader(reg.db, wording.Viewer(people))
    left = dict(enumerate(ranks))
    while left:
        best = {place: rank.best() for place, rank in left.items() if not rank.next()}
        ids = (i for found in best.values() for i in found)
        rows = {row["id"]: row for row in _by_id(reg, ids, access)}
        yield from ((place, [rows[i] for i in best[place] if i in rows]) for place in best)
        left = {place: rank for place, rank in left.items() if place not in best}
        if left:
            reg.db.check_search_deadline()
            shown = reader.words(dict.fromkeys(i for rank in left.values() for i in rank.next()))
            for rank in left.values():
                rank.take(shown)
    # Last, so that a long request never takes time from the areas above.
    if indexed_words is not None and proposal_words and (extra := goal_words - proposal_words):
        indexed_words(_sparse_uses(reg, extra, scope), scope.live, True)


class _Rank:
    """The best matches of one passage, counted by the words that the reader may read."""

    def __init__(self, words: set[str], indexed: dict[str, int]):
        self.words, self.indexed = words, indexed
        self.order = sorted(indexed, key=lambda i: (-indexed[i], i))
        self.at = 0  # How many of them are counted.
        self.found: list[tuple[int, str]] = []  # (minus the shared words, id), best first

    def next(self) -> list[str]:
        """The decisions to count next, or none when no other one can be among the best."""
        if self.at >= len(self.order):
            return []
        first = (-self.indexed[self.order[self.at]], self.order[self.at])
        if len(self.found) >= MAX_CANDIDATES and self.found[MAX_CANDIDATES - 1] < first:
            return []
        return self.order[self.at : self.at + MAX_CANDIDATES]

    def take(self, shown: Mapping[str, Any]) -> None:
        batch = self.next()
        if not batch:
            return
        self.at += len(batch)
        for i in batch:
            if i not in shown:
                continue  # It could not be read, so nobody knows what may be shown of it.
            seen = shown[i]
            count = self.indexed[i] if seen is None else len(self.words & set(seen[1].split()))
            if count:
                self.found.append((-count, i))
        self.found.sort()

    def best(self) -> list[str]:
        return [i for _, i in self.found[:MAX_CANDIDATES]]


_IN_REPO = "(LOWER(repo) = ? AND LOWER(repo_platform) = ?)"


@dataclass(frozen=True)
class _WordScope:
    """The shared decisions whose words count, by id, and the same rule as SQL.

    ``live`` tells whether the person may read a decision's own wording. Where that is
    hidden, its plain wording alone counts.
    """

    live: dict[str, int]
    where: str
    params: list[Any]


def _word_scope(
    reg: Registry, people: frozenset[str], access: AccessContext, about: _About
) -> _WordScope:
    """Only shared decisions count. When the writer's repository is known, a decision for one
    repository counts only if the text is ``about`` it.
    """
    where, params = reg._live_human_where(access, {"scope": "org"})
    readable, mine = _search_words_readable(wording.Viewer(people))
    records = reg.db.execute(
        f"SELECT id, CASE WHEN {readable} THEN 1 ELSE 0 END, "
        "CASE WHEN scope = 'repo' THEN LOWER(repo) ELSE '' END, LOWER(repo_platform) "
        f"FROM {_tables.table('decision')} WHERE {where}",
        [*mine, *params],
    )
    places = {(repo, platform) for _, _, repo, platform in records}
    covered = {
        place for place in places if about.covers(place[0], place[1] or "", unnamed=not about.home)
    }
    live = {row[0]: row[1] for row in records if (row[2], row[3]) in covered}
    counted = f"{where} AND (plain <> 0 OR (original <> 0 AND {readable}))"
    values = [*params, *mine]
    if covered != places:
        named = sorted((repo, platform or "") for repo, platform in covered if repo)
        pairs = " OR ".join(["scope <> 'repo'", "repo = ''"] + [_IN_REPO] * len(named))
        counted = f"{counted} AND ({pairs})"
        values += [value for place in named for value in place]
    return _WordScope(live, counted, values)


def _uses(reg: Registry, words: set[str], scope: _WordScope) -> dict[str, list[str]]:
    """The decisions in ``scope`` that use each of ``words``."""
    found: dict[str, list[str]] = {}
    ordered = sorted(words)
    for start in range(0, len(ordered), _WORD_BATCH):
        reg.db.check_search_deadline()
        marks = _word_literals(ordered[start : start + _WORD_BATCH])
        for word, object_id, original, plain in reg.db.execute(
            f"SELECT word, object_id, original, plain FROM {_search_words.WORDS} "
            f"WHERE word IN ({marks})"
        ):
            own_words = scope.live.get(object_id)
            if own_words is not None and (plain or (own_words and original)):
                found.setdefault(word, []).append(object_id)
    return found


def _sparse_uses(reg: Registry, words: Iterable[str], scope: _WordScope) -> dict[str, list[str]]:
    """Like ``_uses``, for the words that at most ``_GOAL_POSTINGS`` decisions use.

    Each word stops at the first posting over that, so a common one costs little. Only what
    counts is limited: a posting that is hidden or not in force never uses up the limit.
    With a join instead of ``EXISTS``, SQLite reads every live decision for each word.
    """
    probe = (
        f"SELECT * FROM (SELECT word, object_id FROM {_search_words.WORDS} "
        f"WHERE word = ? AND EXISTS (SELECT 1 FROM {_tables.table('decision')} "
        f"WHERE id = object_id AND {scope.where}) LIMIT {_GOAL_POSTINGS + 1}) AS sparse"
    )
    found: dict[str, list[str]] = {}
    ordered = sorted(words)
    for start in range(0, len(ordered), _WORD_BATCH):
        reg.db.check_search_deadline()
        batch = ordered[start : start + _WORD_BATCH]
        for word, object_id in reg.db.execute(
            " UNION ALL ".join([probe] * len(batch)),
            [value for each in batch for value in (each, *scope.params)],
        ):
            found.setdefault(word, []).append(object_id)
    return {word: ids for word, ids in found.items() if len(ids) <= _GOAL_POSTINGS}


def _on_files(
    reg: Registry, files: list[str], access: AccessContext, about: _About
) -> dict[Path, list[dict]]:
    """Live shared decisions tied to each of ``files``, in the repositories the text is ``about``.

    The same path elsewhere is another file.
    """
    paths = list(dict.fromkeys(re.sub(r"^(?:\./)+", "", file) for file in files))[:_MAX_PATHS]
    if not paths:
        return {}
    visible, params = repository_scope.endpoint_visible_sql()
    marks = ", ".join("?" for _ in paths)
    tied = reg.db.execute(
        "SELECT DISTINCT repo, path, object_id, repo_platform FROM registry_anchors "
        f"WHERE path IN ({marks}) AND {visible}",
        [*paths, *params],
    )
    rows = {row["id"]: row for row in _by_id(reg, (row[2] for row in tied), access)}
    found: dict[Path, dict[str, dict]] = {}
    for repo, path, object_id, platform in tied:
        if not (row := rows.get(object_id)):
            continue
        repo, path, platform = _file(row, repo, path, platform)
        if about.covers(repo, platform or ""):
            repo = repo or about.home
            platform = about.file_platform(repo, platform)
            found.setdefault((repo, path, platform), {})[object_id] = row
    return {
        place: sorted(found[place].values(), key=_candidate_rank)
        for place in sorted(
            found,
            key=lambda place: (paths.index(place[1]), place[0], place[2] or "", place[2] is None),
        )
    }


# What can stand before a repository's name: a link or clone host, or a platform qualifier.
_REPO_PREFIX = (
    r"(?:(?:https?://|ssh://)?(?:[\w.-]+@)?([\w-]+(?:\.[\w-]+)+)(?::\d+)?[/:]"
    rf"|({'|'.join(sorted(repository_scope.PLATFORMS))}):)?"
)


def confirmed(reg: Registry, object_id: str, access: AccessContext) -> list[dict]:
    """The live shared decisions that limit or extend ``object_id``, oldest first.

    A person confirmed each of those changes, and it holds for everyone. Only what
    ``access`` reads counts, so a decision it may not read shows in no result.
    """
    links = reg.relationships(object_id, direction="in", type="conflicts_with")
    return _by_id(reg, (r["source_id"] for r in links if r["status"] == "kept_both"), access)


def standing(reg: Registry, ids: Iterable[str]) -> set[str]:
    """Those of ``ids`` that are still live shared decisions, whoever may read them."""
    wanted = sorted(set(ids))
    found: set[str] = set()
    for start in range(0, len(wanted), _IN_BATCH):
        batch = wanted[start : start + _IN_BATCH]
        marks = ", ".join("?" for _ in batch)
        found.update(row["id"] for row in reg._select(f"id IN ({marks}) AND {_AREA_LIVE}", batch))
    return found


def _anyone(reg: Registry, rows: list[dict]) -> bool:
    return any(reg.decision_owners(row) for row in rows[MAX_CANDIDATES:])


def _file(
    obj: dict, repo: str | None, path: str | None, platform: str | None
) -> tuple[str, str, str]:
    own = str(obj["repo"] or "").strip().lower()
    repo = str(repo or "").strip().lower() or own
    platform = platform or (obj.get("repo_platform") if repo == own else "")
    return repo, str(path or "").strip(), str(platform or "").strip().lower()


def _paths(obj: dict, anchors: Iterable[dict]) -> list[Path]:
    found = (_file(obj, a.get("repo"), a.get("path"), a.get("repo_platform")) for a in anchors)
    return list(dict.fromkeys(place for place in found if place[0] and place[1]))


def _anchor_paths(reg: Registry, rows: list[dict]) -> list[Path]:
    return list(dict.fromkeys(p for row in rows for p in _paths(row, reg.anchors(row["id"]))))


def _tied(reg: Registry, obj: dict, fields: dict, access: AccessContext) -> list[dict]:
    """Live shared decisions on the same files, symbols or concepts, best first."""
    ids: dict[str, None] = {}
    for anchor in fields.get("anchors") or []:
        repo, path, platform = _file(
            obj, anchor.get("repo"), anchor.get("path"), anchor.get("repo_platform")
        )
        name = str(anchor.get("qualified_name") or "").strip()
        ids |= dict.fromkeys(
            reg.objects_on_paths(
                repo, [path] if path else [], [name] if name else [], platform=platform
            )
        )
    for concept in fields.get("concepts") or []:
        ids |= dict.fromkeys(reg.concept_members(str(concept).strip()))
    rows: list[dict] = []
    wanted = list(ids)
    for start in range(0, len(wanted), _IN_BATCH):
        batch = wanted[start : start + _IN_BATCH]
        marks = ", ".join("?" for _ in batch)
        rows += reg._select_visible(access, f"id IN ({marks}) AND {_AREA_LIVE}", batch)
    return sorted(rows, key=_candidate_rank)


def _made_one(reg: Registry, rows: list[dict], people: frozenset[str]) -> bool:
    return next(_made_by(reg, rows, people), None) is not None


def _made_by(reg: Registry, rows: list[dict], people: frozenset[str]) -> Iterator[dict]:
    """The decisions of ``people`` among ``rows``.

    A popular area holds many decisions, so one query per few hundred of them picks
    those that name these people, and only they are read in full.
    """
    sessions = wording._session_systems()
    likely = {
        row["id"]: row
        for row in rows
        if row["source_system"] in sessions or wording.identity(row["author"]) in people
    }
    left = {row["id"]: row for row in rows}
    ids = list(left)
    for start in range(0, len(ids), _IN_BATCH):
        batch = ids[start : start + _IN_BATCH]
        marks = ", ".join("?" for _ in batch)
        for object_id, raw in reg.db.execute(
            "SELECT source_id, source_labels FROM registry_source_revisions "
            "WHERE source_system = 'registry' AND source_type = 'registry_write' "
            f"AND source_id IN ({marks})",
            batch,
        ):
            labels = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(labels, dict) and wording.identity(labels.get("owner")) in people:
                likely[object_id] = left[object_id]
    yield from (row for row in likely.values() if reg.decision_owners(row) & people)


# ── the past year's changes ──────────────────────────────────────────────


def _history() -> Any:
    """The dashboard's database, which holds the pull requests; None without a dashboard."""
    return repository_scope.app_db()


@contextmanager
def _history_until(deadline: float | None) -> Iterator[Any]:
    """``_history`` on a connection of its own, whose reads end with the search they serve."""
    db = _history()
    if db is None or deadline is None:
        yield db
        return
    with db.worker_connection(deadline=deadline) as limited:
        yield limited


def _history_paths(
    paths: list[Path], history: Callable[[], Any]
) -> tuple[Any, dict[str, list[str]]]:
    """The dashboard and the repository paths it can match against PR history."""
    by_repo: dict[str, list[str]] = {}
    eligible = 0
    for repo, path, platform in paths:
        owner, _, name = repo.partition("/")
        if platform in {"", "github"} and owner and name and "/" not in name:
            by_repo.setdefault(repo.lower(), []).append(path)
            eligible += 1
            if eligible == _MAX_PATHS:
                break
    return (history() if by_repo else None), by_repo


def _github_people(reg: Registry) -> dict[str, str]:
    return {
        str(login).lower(): wording.identity(person)
        for person, login in reg.db.execute(
            "SELECT person, github_login FROM registry_github_logins"
        )
    }


def _frequent(db: Any, by_repo: dict[str, list[str]], people: dict[str, str]) -> frozenset[str]:
    """People with a fifth or more of the past year's merged PRs to the grouped paths.

    Only a pull request that was reviewed has its files stored. A GitHub login that
    nobody linked to a person names nobody, but its pull requests still count.
    """
    if db is None or not people:
        return frozenset()
    merged: dict[str, int] = {}
    for full_name, files in by_repo.items():
        owner, name = full_name.split("/", 1)
        touches = " OR ".join("r.total_paths LIKE ? ESCAPE '!'" for _ in files)
        rows = db._rows(
            "SELECT LOWER(p.author), r.total_paths FROM pull_requests p "
            "JOIN pr_review_progress r ON r.platform = 'github' AND r.owner = p.owner "
            "AND r.repo = p.repo AND r.pr_number = p.number "
            "WHERE LOWER(p.owner) = ? AND LOWER(p.repo) = ? AND p.merged_at >= ? "
            f"AND ({touches})",  # noqa: S608 - placeholders only
            (owner, name, time.time() - YEAR_SECONDS, *map(_in_json_list, files)),
        )
        for author, changed in rows:
            # LIKE ignores case on SQLite, and a file name does not.
            if any(_covers(file, path) for path in json.loads(changed) for file in files):
                merged[author] = merged.get(author, 0) + 1
    total = sum(merged.values())
    return frozenset(
        people[author]
        for author, count in merged.items()
        if author in people and count >= CHANGE_SHARE * total
    )


def _in_json_list(path: str) -> str:
    """A LIKE pattern for a stored JSON list that names ``path``, or a file under it."""
    text = json.dumps(path)
    if path.endswith("/"):
        text = text[:-1]
    for special in "!%_":
        text = text.replace(special, f"!{special}")
    return f"%{text}%"


# ── page and monitor owners ──────────────────────────────────────────────


def listed(db: Any, paths: Iterable[Path]) -> frozenset[str]:
    """The owners the last page and monitor lists name for ``paths``."""
    found: set[str] = set()
    wanted: dict[str, list[str]] = {}
    for repo, path, platform in paths:
        if repo and platform is not None:
            wanted.setdefault(_owner_key(repo, platform), []).append(path)
    for repo, files in wanted.items():
        for (raw,) in db.execute("SELECT owners FROM registry_area_owners WHERE repo = ?", (repo,)):
            found.update(
                entry["person"]
                for entry in json.loads(raw)
                if any(_covers(entry["path"], file) for file in files)
            )
    return frozenset(found)


def _covers(owned: str, path: str) -> bool:
    return owned == path or (owned.endswith("/") and path.startswith(owned))


def _owner_key(repo: str, platform: str) -> str:
    """Existing unqualified owner lists belong to GitHub."""
    return repo.lower() if platform in {"", "github"} else f"{platform}:{repo.lower()}"


def set_owners(
    reg: Registry, operator: AccessContext, source: str, repo: str, owners: Any, set_by: str
) -> dict:
    """Replace one source's list for one repository. Import operators only.

    A list that is empty or wrong is refused whole, so the last good one stays.
    """
    _access.require_import(operator)
    if source not in SOURCES:
        raise RegistryError(f"source must be one of {', '.join(SOURCES)}")
    repo = str(repo or "").strip().lower()
    platform, sep, slug = repo.partition(":")
    if not sep:
        platform, slug = "", repo
    parts = slug.split("/")
    if (
        (sep and platform not in repository_scope.PLATFORMS)
        or len(parts) < 2
        or not all(parts)
        or (platform != "gitlab" and len(parts) != 2)
        or ":" in slug
    ):
        raise RegistryError("repo must be owner/name or a platform-qualified repository")
    if not isinstance(owners, list) or not 0 < len(owners) <= MAX_OWNERS:
        raise RegistryError(f"owners must be a list of 1 to {MAX_OWNERS} entries")
    entries = set()
    for entry in owners:
        path = entry.get("path") if isinstance(entry, dict) else None
        person = wording.identity(entry.get("person")) if isinstance(entry, dict) else ""
        if not isinstance(path, str) or not path.strip() or not person:
            raise RegistryError("each owner needs a path and a person")
        entries.add((path.strip(), person))
    reg.db.execute(
        "INSERT INTO registry_area_owners (source, repo, owners, set_by, set_at) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT (source, repo) DO UPDATE SET "
        "owners = excluded.owners, set_by = excluded.set_by, set_at = excluded.set_at",
        (
            source,
            _owner_key(slug, platform),
            json.dumps([{"path": path, "person": person} for path, person in sorted(entries)]),
            set_by,
            reg.clock(),
        ),
    )
    return {"source": source, "repo": repo, "owners": len(entries)}
