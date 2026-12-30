"""Bounded review reads shared by SQLite and the two server dialects."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from mira.index._store_shared import (
    REVIEW_ROUND_STATS_SELECT,
    ReviewRoundStats,
    combine_review_round_stats,
)


@dataclass
class ReviewSlot:
    timestamp: float
    reviews: int
    comments: int
    blockers: int
    warnings: int
    suggestions: int
    files: int
    lines: int
    tokens: int
    duration: int


class ReviewWindow:
    def __init__(
        self,
        fetch: Callable[..., Any],
        start: float,
        end: float,
        repository: tuple[str, str] | None = None,
    ):
        self.fetch = fetch
        self.params = (*(repository or ()), start, end)
        # Qualify the event columns for the comment join. Server event ids are global.
        self.where = ("e.owner=%s AND e.repo=%s AND " if repository else "") + (
            "e.created_at >= %s AND e.created_at < %s"
            if repository
            else "e.created_at >= ? AND e.created_at < ?"
        )
        self.whole = "FLOOR({})" if repository else "CAST({} AS INTEGER)"

    def _slot(self, seconds: int) -> str:
        # SQLite truncates positive timestamps, PostgreSQL rounds integer casts.
        return self.whole.format(f"e.created_at / {seconds}")

    def slots(self) -> list[ReviewSlot]:
        """Totals for each quarter hour."""
        rows = self.fetch(
            f"SELECT {self._slot(900)}, COUNT(*), SUM(comments_posted), SUM(blockers), "  # noqa: S608
            "SUM(warnings), SUM(suggestions), SUM(files_reviewed), SUM(lines_changed), "
            f"SUM(tokens_used), SUM(duration_ms) FROM review_events e WHERE {self.where} GROUP BY 1",
            self.params,
        )
        return [ReviewSlot(int(slot) * 900, *map(int, values)) for slot, *values in rows]

    def reviews(self) -> list[ReviewSlot]:
        """One slot for each review, at its whole second."""
        rows = self.fetch(
            f"SELECT {self._slot(1)}, 1, comments_posted, blockers, warnings, suggestions, "  # noqa: S608
            "files_reviewed, lines_changed, tokens_used, duration_ms "
            f"FROM review_events e WHERE {self.where}",
            self.params,
        )
        return [ReviewSlot(*map(int, row)) for row in rows]

    def categories(self, seconds: int = 900) -> list[tuple[int, str, int]]:
        # Event categories are deduplicated. Count the actual comment rows separately
        # so joining several comments never multiplies the event's lines or tokens.
        rows = self.fetch(
            f"SELECT {self._slot(seconds)}, c.category, COUNT(*) FROM review_events e "  # noqa: S608
            f"JOIN review_comments c ON c.review_id=e.id WHERE {self.where} GROUP BY 1, c.category",
            self.params,
        )
        return [
            (int(slot) * seconds, category.strip() or "Uncategorized", int(n))
            for slot, category, n in rows
        ]

    def rounds(self) -> list[ReviewRoundStats]:
        return combine_review_round_stats(
            self.fetch(
                REVIEW_ROUND_STATS_SELECT + f"e WHERE {self.where} GROUP BY pr_number, categories",
                self.params,
            )
        )

    def latest(self, numbers: list[int] | None = None) -> list[Any]:
        where = self.where
        params: tuple = self.params
        if numbers is not None:
            marker = "%s" if "%s" in where else "?"
            where += " AND pr_number IN (" + ", ".join([marker] * len(numbers)) + ")"
            params += tuple(numbers)
        return list(
            self.fetch(
                "SELECT id, pr_number, pr_title, pr_url, author, comments_posted, blockers, "  # noqa: S608
                "warnings, suggestions, files_reviewed, lines_changed, tokens_used, duration_ms, "
                "categories, created_at, author_avatar_url FROM ("
                "SELECT e.*, ROW_NUMBER() OVER (PARTITION BY pr_number ORDER BY created_at DESC, id DESC) AS rn "
                f"FROM review_events e WHERE {where}) ranked WHERE rn=1",
                params,
            )
        )
