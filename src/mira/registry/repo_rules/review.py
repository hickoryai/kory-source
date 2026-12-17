"""Repository rules for one review, pinned to one trusted default-branch revision.

``load`` reads the default branch's head once on the server, with the
mirror's repository-scoped token. It never takes a revision or rule text from
the pull request or from a client, so a change cannot edit, add, move or
delete the rules used on itself. Every chunk, the self-critique pass, the
``.github/review-rules.yml`` pass and snapshot reviews use that one revision.

- ``current``: the head was read and the snapshot matches it (synced now if
  it was behind).
- ``stale``: the head or the sync could not be read; the stored snapshot is
  used and the review says how old it is.
- ``unavailable``: there is no snapshot to fall back on, the repository is not
  a registered GitHub repository, or the deployment has no GitHub App.

A repository still in preparation keeps its dashboard rules too; one switched
to Git-only rules (``git_only``) uses nothing else.
"""

from __future__ import annotations

import asyncio
import json
import logging
import posixpath
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from mira.registry.repo_rules import mirror, resolve
from mira.registry.repo_rules.resolve import Budget, Gap, RuleSet

logger = logging.getLogger(__name__)

CURRENT = "current"
STALE = "stale"
UNAVAILABLE = "unavailable"
RULE_PACK_PATH = ".github/review-rules.yml"
_SHOWN_GAPS = 5


def md_code(value: str) -> str:
    """A repository path for the review note: one inline code span it cannot close.

    The fence is one backtick longer than the longest run inside, so a path such as
    ``x`[a](https://example.com)/AGENTS.md`` stays literal text, and an ``@name`` in
    it notifies nobody.
    """
    flat = " ".join(value.splitlines())
    longest = max((len(run) for run in re.findall(r"`+", flat)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if flat[:1] == "`" or flat[-1:] == "`" else ""
    return f"{fence}{pad}{flat}{pad}{fence}"


def md_text(value: str) -> str:
    """Prose on one line: Markdown punctuation escaped, and no ``@`` mentions."""
    flat = " ".join(value.splitlines())
    escaped = re.sub(r"([\\`*_{}\[\]()#+\-.!<>|~])", r"\\\1", flat)
    return escaped.replace("@", "@\u2060")  # a word joiner stops GitHub's mention


@dataclass
class ReviewRules:
    repo: str
    status: str
    reason: str = ""
    revision: str = ""
    ruleset: RuleSet | None = None
    git_only: bool = False
    synced_at: float = 0.0
    unmatched: int = 0
    budget: Budget = field(default_factory=Budget.from_env)
    gaps: list[Gap] = field(default_factory=list)
    # True outside a dashboard deployment or for an unregistered repository:
    # Git rules were never expected, so the review prints nothing about them.
    quiet: bool = False
    # Sources some prompt showed in full. A budget gap for one of these is not
    # a gap: the critic sees every file at once and can run out where no chunk did.
    shown: set[str] = field(default_factory=set)

    # ── the engine's hooks (mira.core.engine) ──

    @property
    def pin(self) -> str | None:
        """The pinned default-branch revision, or None when there is none."""
        return self.revision or None

    def conventions(self, text: str) -> str:
        """Indexing-time conventions, without ``AGENTS.md`` once Git rules replace it."""
        return drop_agents_conventions(text) if self.git_only else text

    def dashboard(self, entries: Iterable[Any]) -> list[Any]:
        """Dashboard rules still apply until the repository switches to Git-only rules."""
        return [] if self.git_only else list(entries)

    def dashboard_text(self, text: str) -> str:
        return "" if self.git_only else text

    def with_blocks(
        self, rules: list[dict[str, str]], files: Iterable[Any]
    ) -> list[dict[str, str]]:
        """``rules`` followed by the Git rule blocks for ``files``."""
        return rules + self.blocks(files)

    def finish(self, audit: list[dict], files: Iterable[Any], all_files: Iterable[Any]) -> str:
        """Record the audit entry and return the note printed on the review."""
        paths = rule_paths(files)
        audit.append(self.audit(paths))
        return self.section(paths, self.rule_changes(rule_paths(all_files)))

    def blocks(self, files: Iterable[Any]) -> list[dict[str, str]]:
        """Rule blocks for some files (paths or diffs); budget gaps are kept for the note."""
        if self.ruleset is None:
            return []
        paths = rule_paths(files)
        blocks, gaps = resolve.prompt_blocks(self.ruleset, paths, self.budget)
        cut = {g.target for g in gaps}
        self.shown |= {s.key for s, _ in resolve.applicable(self.ruleset, paths)} - cut
        for gap in gaps:
            if gap not in self.gaps:
                self.gaps.append(gap)
        return blocks

    def audit(self, paths: Iterable[str]) -> dict[str, Any]:
        wanted = list(paths)
        sources = resolve.applicable(self.ruleset, wanted) if self.ruleset else []
        return {
            "stage": "repository_rules",
            "status": self.status,
            "reason": self.reason,
            "revision": self.revision,
            "git_only": self.git_only,
            "sources": [s.key for s, _ in sources],
            "gaps": [g.describe() for g in self._gaps(wanted)],
        }

    def _gaps(self, paths: list[str]) -> list[Gap]:
        found = resolve.gaps_for(self.ruleset, paths) if self.ruleset else []
        budget = [g for g in self.gaps if g.target not in self.shown]
        return sorted(set(found) | set(budget), key=lambda g: (g.path, g.line, g.target))

    def section(self, changed: Iterable[str], rule_changes: Iterable[str]) -> str:
        """The note printed on the review, or "" when there is nothing to say."""
        if self.quiet:
            return ""
        paths = list(changed)
        lines: list[str] = []
        if self.status == UNAVAILABLE:
            lines.append(f"⚠️ **Repository rules unavailable:** {md_text(self.reason)}")
        elif self.status == STALE:
            age = _age(time.time() - self.synced_at) if self.synced_at else "an unknown time"
            lines.append(
                f"⚠️ **Repository rules may be stale:** reviewed with the rules at "
                f"{md_code(self.revision[:12])}, synced {age} ago. {md_text(self.reason)}"
            )
        changed_rules = sorted(set(rule_changes))
        if changed_rules:
            names = ", ".join(md_code(p) for p in changed_rules[:5])
            more = f" and {len(changed_rules) - 5} more" if len(changed_rules) > 5 else ""
            lines.append(
                f"This change edits rule files ({names}{more}). Reviews use the rules merged on "
                "the default branch, so these edits apply after merge, not to this review."
            )
        gaps = self._gaps(paths)
        if gaps:
            shown = "\n".join(f"  - {g.describe(code=md_code)}" for g in gaps[:_SHOWN_GAPS])
            more = (
                f"\n  - and {len(gaps) - _SHOWN_GAPS} more (see the Rules page)"
                if len(gaps) > _SHOWN_GAPS
                else ""
            )
            lines.append(f"**Rule coverage is incomplete** for these files:\n{shown}{more}")
        if not lines:
            return ""
        return "#### Repository rules\n\n" + "\n\n".join(f"- {line}" for line in lines)

    def rule_changes(self, paths: Iterable[str]) -> list[str]:
        """Changed paths that are rule files, documents they pull in, or the rule pack."""
        linked = {s.path for s in self.ruleset.sources} if self.ruleset else set()
        return sorted(
            p
            for p in paths
            if posixpath.basename(p) in resolve.RULE_FILE_NAMES
            or p in linked
            or p == RULE_PACK_PATH
        )


def rule_paths(files: Iterable[Any]) -> list[str]:
    """Paths whose rules apply: each file's path and, for a move, its old path too."""
    paths: list[str] = []
    for f in files:
        for path in (f, None) if isinstance(f, str) else (f.path, getattr(f, "old_path", None)):
            if path and path != "/dev/null" and path not in paths:
                paths.append(path)
    return paths


async def for_engine(engine: Any) -> ReviewRules:
    """The rules pinned for the review ``engine`` is running. Never raises."""
    info = getattr(engine, "_pr_info", None)
    if info is None or not info.owner or not info.repo:
        return ReviewRules("", UNAVAILABLE, "no repository", quiet=True)
    return await load(info.owner, info.repo, info.platform or "github")


def _age(seconds: float) -> str:
    minutes = max(1, int(seconds // 60))
    if minutes < 120:
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    hours = minutes // 60
    if hours < 48:
        return f"{hours} hours"
    return f"{hours // 24} days"


def _from_row(repo: str, row: dict[str, Any] | None) -> tuple[RuleSet | None, bool, int, float]:
    if not row or not row.get("ruleset"):
        return None, bool(row and row.get("cutover_revision")), 0, 0.0
    ruleset = RuleSet.from_json(json.loads(row["ruleset"]))
    unmatched = 0
    if row.get("inventory"):
        unmatched = int(json.loads(row["inventory"]).get("unmatched") or 0)
    return ruleset, bool(row.get("cutover_revision")), unmatched, float(row.get("synced_at") or 0)


def load_sync(
    owner: str,
    repo: str,
    platform: str = "github",
    *,
    db: Any = None,
    reader: mirror.Reader | None = None,
) -> ReviewRules:
    """Blocking form of :func:`load`."""
    full = f"{owner}/{repo}"
    try:
        db = db if db is not None else mirror._db()
    except Exception:
        db = None
    if db is None:
        return ReviewRules(full, UNAVAILABLE, "the dashboard database is not open", quiet=True)
    if platform != "github":
        return ReviewRules(
            full, UNAVAILABLE, f"rules are read from Git on GitHub only, not {platform}"
        )
    try:
        known = mirror.registered(db, owner, repo, platform)
    except Exception as exc:
        logger.warning("Repository list for %s not read: %s", full, type(exc).__name__)
        return ReviewRules(
            full, UNAVAILABLE, f"the repository list could not be read ({type(exc).__name__})"
        )
    if not known:
        return ReviewRules(
            full, UNAVAILABLE, "the repository is not registered on the dashboard", quiet=True
        )
    row = db.get_rule_source(owner, repo, platform)
    if reader is None and not mirror.configured():
        ruleset, git_only, unmatched, synced = _from_row(full, row)
        if ruleset is None:
            return ReviewRules(
                full,
                UNAVAILABLE,
                "the deployment has no GitHub App to read rules",
                git_only=git_only,
            )
        return ReviewRules(
            full,
            STALE,
            "The deployment has no GitHub App to read the current rules.",
            ruleset.revision,
            ruleset,
            git_only,
            synced,
            unmatched,
        )
    result = mirror.sync_repo(
        owner, repo, db=db, reader=reader, platform=platform, trigger="review"
    )
    # The stored row decides: a newer read that failed makes these rules stale.
    row_error = str((result.row or {}).get("error") or "")
    if (
        result.status in ("synced", "unchanged", "superseded")
        and result.ruleset is not None
        and not row_error
    ):
        git_only = bool((result.row or {}).get("cutover_revision"))
        _, _, unmatched, synced = _from_row(full, result.row)
        return ReviewRules(
            full, CURRENT, "", result.revision, result.ruleset, git_only, synced, unmatched
        )
    error = row_error or result.error
    ruleset, git_only, unmatched, synced = _from_row(
        full, db.get_rule_source(owner, repo, platform)
    )
    if ruleset is None:
        return ReviewRules(
            full,
            UNAVAILABLE,
            f"the default branch could not be read ({error}) and there is no snapshot",
            git_only=git_only,
        )
    return ReviewRules(
        full,
        STALE,
        f"The default branch could not be read: {error}.",
        ruleset.revision,
        ruleset,
        git_only,
        synced,
        unmatched,
    )


async def load(
    owner: str,
    repo: str,
    platform: str = "github",
    *,
    db: Any = None,
    reader: mirror.Reader | None = None,
) -> ReviewRules:
    """Pin the rules for one review. Never raises."""
    try:
        return await asyncio.to_thread(load_sync, owner, repo, platform, db=db, reader=reader)
    except Exception as exc:
        logger.warning("Repository rules for %s/%s not loaded: %s", owner, repo, exc)
        return ReviewRules(f"{owner}/{repo}", UNAVAILABLE, f"loading failed ({type(exc).__name__})")


_CONVENTION_SECTION = re.compile(r"(?m)^### From `([^`]+)`[ \t]*$")


def drop_agents_conventions(conventions: str) -> str:
    """Conventions text without its ``AGENTS.md`` section (Git rules replace it)."""
    marks = list(_CONVENTION_SECTION.finditer(conventions or ""))
    if not marks:
        return conventions
    kept = [conventions[: marks[0].start()]]
    for i, mark in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(conventions)
        if mark.group(1) != resolve.AGENTS_FILE:
            kept.append(conventions[mark.start() : end])
    return "".join(kept).strip()
