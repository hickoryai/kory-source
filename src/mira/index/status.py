"""In-memory indexing status tracker."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass


@dataclass
class RepoIndexStatus:
    repo: str
    status: str  # "indexing", "completed", "failed", "cancelled"
    files_total: int = 0
    files_done: int = 0
    started_at: float = 0.0
    finished_at: float = 0.0
    error: str = ""
    cancel_requested: bool = False
    platform: str = "github"


class IndexingTracker:
    """Thread-safe tracker for indexing progress."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[tuple[str, str], RepoIndexStatus] = {}

    def start(self, repo: str, files_total: int = 0, *, platform: str = "github") -> None:
        with self._lock:
            self._jobs[platform, repo.lower()] = RepoIndexStatus(
                repo=repo,
                platform=platform,
                status="indexing",
                files_total=files_total,
                started_at=time.time(),
            )

    def progress(self, repo: str, files_done: int, *, platform: str = "github") -> None:
        with self._lock:
            job = self._jobs.get((platform, repo.lower()))
            if job:
                job.files_done = files_done

    def complete(self, repo: str, files_done: int, *, platform: str = "github") -> None:
        with self._lock:
            job = self._jobs.get((platform, repo.lower()))
            if job:
                job.status = "completed"
                job.files_done = files_done
                job.finished_at = time.time()

    def fail(self, repo: str, error: str, *, platform: str = "github") -> None:
        with self._lock:
            job = self._jobs.get((platform, repo.lower()))
            if job:
                job.status = "failed"
                job.error = error
                job.finished_at = time.time()

    def request_cancel(
        self, repo: str, *, platform: str = "github", started_before: float | None = None
    ) -> bool:
        """Mark a job as cancel-requested. Returns True if there was an active job."""
        with self._lock:
            job = self._jobs.get((platform, repo.lower()))
            if not job or job.status != "indexing":
                return False
            if started_before is not None and job.started_at >= started_before:
                return False
            job.cancel_requested = True
            return True

    def is_cancel_requested(self, repo: str, *, platform: str = "github") -> bool:
        with self._lock:
            job = self._jobs.get((platform, repo.lower()))
            return bool(job and job.cancel_requested)

    def cancel(self, repo: str, files_done: int, *, platform: str = "github") -> None:
        """Mark a job as finished due to cancellation."""
        with self._lock:
            job = self._jobs.get((platform, repo.lower()))
            if job:
                job.status = "cancelled"
                job.files_done = files_done
                job.finished_at = time.time()

    def get_all(self) -> list[RepoIndexStatus]:
        with self._lock:
            return list(self._jobs.values())

    def get_active(self) -> list[RepoIndexStatus]:
        with self._lock:
            return [j for j in self._jobs.values() if j.status == "indexing"]


# Global singleton
tracker = IndexingTracker()
