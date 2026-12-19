"""Methods shared verbatim between SQLite and Postgres index stores.

Both `IndexStore` and `PgIndexStore` mix this in. The methods here only call
primitives (`get_summary`, `_load_*`, etc.) that each backend implements;
they don't touch SQL themselves, so they live in one place.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

    from mira.index.store import (
        DirectorySummary,
        ExternalRef,
        FileSummary,
    )


@dataclass
class ReviewRoundStats:
    pr_number: int
    count: int = 0
    duration_ms: int = 0
    last_reviewed_at: float = 0
    comments: int = 0
    blockers: int = 0
    warnings: int = 0
    suggestions: int = 0
    categories: set[str] = field(default_factory=set)


# Group the stored category strings in SQL to avoid transferring a row per round
# or truncating categories at a database-specific string aggregation limit.
REVIEW_ROUND_STATS_SELECT = (
    "SELECT pr_number, categories, COUNT(*), SUM(duration_ms), MAX(created_at), "
    "SUM(comments_posted), SUM(blockers), SUM(warnings), SUM(suggestions) "
    "FROM review_events "
)


def combine_review_round_stats(
    rows: Iterable[tuple[int, str, int, int, float, int, int, int, int]],
) -> list[ReviewRoundStats]:
    by_pr: dict[int, ReviewRoundStats] = {}
    for n, categories, count, duration, latest, comments, blockers, warnings, suggestions in rows:
        if n not in by_pr:
            by_pr[n] = ReviewRoundStats(n, last_reviewed_at=latest)
        stats = by_pr[n]
        stats.count += count
        stats.duration_ms += int(duration)
        stats.last_reviewed_at = max(stats.last_reviewed_at, latest)
        stats.comments += int(comments)
        stats.blockers += int(blockers)
        stats.warnings += int(warnings)
        stats.suggestions += int(suggestions)
        stats.categories.update(
            category for token in categories.split(",") if (category := token.strip())
        )
    return [by_pr[number] for number in sorted(by_pr)]


class _StoreSharedMixin:
    @staticmethod
    def _group_external_refs(
        rows: Iterable[tuple[str, str, str, str, str | None]],
    ) -> dict[str, list[ExternalRef]]:
        from mira.index.store import ExternalRef

        by_target: dict[str, list[ExternalRef]] = {}
        for target, path, kind, description, indexed_path in rows:
            refs = by_target.setdefault(target, [])
            # Older server indexes can contain refs whose file no longer exists.
            # Their targets were discoverable, but their refs were never attached.
            if indexed_path is not None:
                refs.append(ExternalRef(path, kind, target, description))
        return by_target

    def get_summaries(self, paths: list[str]) -> dict[str, FileSummary]:
        result: dict[str, FileSummary] = {}
        for path in paths:
            s = self.get_summary(path)  # type: ignore[attr-defined]
            if s is not None:
                result[path] = s
        return result

    def get_directory_summaries(self, paths: list[str]) -> dict[str, DirectorySummary]:
        result: dict[str, DirectorySummary] = {}
        for path in paths:
            ds = self.get_directory_summary(path)  # type: ignore[attr-defined]
            if ds is not None:
                result[path] = ds
        return result

    def upsert_batch(self, summaries: list[FileSummary]) -> None:
        for s in summaries:
            self.upsert_summary(s)  # type: ignore[attr-defined]

    def get_external_refs_for_paths(self, paths: list[str]) -> list[ExternalRef]:
        result: list[ExternalRef] = []
        for path in paths:
            result.extend(self._load_external_refs(path))  # type: ignore[attr-defined]
        return result

    def get_all_review_context_text(self) -> str:
        entries = self.list_review_context()  # type: ignore[attr-defined]
        if not entries:
            return ""
        parts = ["## Repository Documentation Context\n"]
        for entry in entries:
            parts.append(f"### {entry.title}\n{entry.content}\n")
        return "\n".join(parts)

    def get_learned_rules_text(self) -> list[str]:
        rules = self.list_active_learned_rules()  # type: ignore[attr-defined]
        return [r.rule_text for r in rules[:10]]
