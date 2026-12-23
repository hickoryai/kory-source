"""One update job per repository when the shared hooks, skills and rules change.

A push to the default branch of the one repository named by
``KORY_SOURCE_SHARED_TOOLING_SOURCE`` starts it (``on_push``). The version is the
digest of all the originals that the install script records as ``source`` in
``installed.json``, computed by the script's own ``install_state.py``. Each
repository in the ticket dispatch allowlist whose ``installed.json`` records
another version, or none, gets a job. A repository without that file is skipped:
the first install is made by a person.

A job becomes a Linear ticket and a normal queued ticket assignment.
``TicketDispatch`` does the rest, and its switch and pause decide whether
anything here runs. A read that fails decides nothing.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
import tempfile
import uuid
from collections.abc import Callable, Mapping
from functools import cache
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx

from mira.registry.linear import DEFAULT_ENDPOINT, LinearError, LinearIssueCreator
from mira.registry.repo_rules.mirror import Reader, RulesReadError, default_reader
from mira.registry.ticket_evidence import LINEAR_ENDPOINT_ENV, EvidenceUnavailable

logger = logging.getLogger(__name__)

SOURCE_ENV = "KORY_SOURCE_SHARED_TOOLING_SOURCE"
CREATE_KEY_ENV = "KORY_SOURCE_TICKET_LINEAR_CREATE_KEY"
# A failed ticket creation, and a session that opened no pull request, are
# looked at again at most this often.
RECHECK_SECONDS = 300
# An install from before the version was recorded. It equals no version, so it gets a job.
UNRECORDED = "unrecorded"
WAITING = ("queued", "released")
LIVE = ("claimed", "started", "stalled")
COLUMNS = (
    "id",
    "repository",
    "version",
    "source_repository",
    "state",
    "issue_id",
    "assignment_id",
    "checked_at",
    "created_at",
    "updated_at",
)
SELECT = f"SELECT {', '.join(COLUMNS)} FROM registry_shared_tooling_jobs"
TITLE = "Update the shared Kory Source files in {repository}"
BODY = """\
Kory Source created this ticket. The shared files in `{source}` changed.

1. Get an up-to-date checkout of `{source}`.
2. From it, run `python3 scripts/install_shared_tooling.py --target <checkout of this repository>`.
3. Commit exactly what the script changed. Do not edit those files by hand.
4. Open one pull request that names this ticket.
5. If the script prints "Nothing to change.", open no pull request and stop.
6. If it prints "Nothing installed", open no pull request, report the reason and stop.
"""


@cache
def install_state() -> ModuleType:
    """The install script's own module: packed in the wheel, or in this checkout."""
    folder = Path(__file__).with_name("shared_install")
    if not folder.is_dir():
        folder = Path(__file__).parents[3] / ".agents/hooks/kory-source"
    spec = importlib.util.spec_from_file_location(
        "mira.registry.shared_install_state", folder / "install_state.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # It imports its neighbour by bare name, as a hook does.
    sys.path.insert(0, str(folder))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(folder))
    return module


def source_version(reader: Reader, repository: str) -> str:
    """The version ``repository`` shares, or "" when it does not hold the originals."""
    state = install_state()
    tree = reader.tree(repository, reader.head(repository))
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)

        def fetch(path: str, *, copied: bool = False) -> None:
            if (entry := tree.get(path)) is None or (root / path).exists():
                return
            if entry.mode == "120000" and not copied:
                # Reading it would follow the link out of this folder.
                raise RulesReadError(f"{path} must be a file, not a link")
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            text = reader.blob(repository, entry.sha)
            if entry.mode == "120000":
                (root / path).symlink_to(text)
            else:
                (root / path).write_bytes(text.encode())

        for path in (state.INSTALLER, state.LOCK, state.LIST):
            fetch(path)
        if not state.is_source(root):
            return ""
        try:
            copy, merged = state.shared_files(root)
            # A missing path could otherwise be read through a copied link above it.
            if any(path not in tree for path in [*copy, *merged]):
                raise ValueError("a listed file is missing")
            for path in merged:
                fetch(path)
            for path in copy:
                # Only the target of a copied link is hashed; the link is never followed.
                fetch(path, copied=True)
            entries = {
                path: (kind, state.owned(kind, (root / path).read_bytes().decode()))
                for path, kind in merged.items()
            }
            if any(value is None for _, value in entries.values()):
                raise ValueError("a listed entry is missing")
            return state.source_digest(root, copy, entries)
        except (OSError, ValueError) as exc:
            raise RulesReadError(f"the shared files are incomplete ({type(exc).__name__})") from exc


def installed_version(reader: Reader, repository: str) -> str:
    """The version installed on the default branch, or "" when nothing is installed."""
    state = install_state()
    entry = reader.tree(repository, reader.head(repository)).get(state.LOCK)
    if entry is None:
        return ""
    return state.recorded_source(reader.blob(repository, entry.sha)) or UNRECORDED


class SharedToolingJobs:
    """The job rows. Callers hold the agent-network lock around every write."""

    def __init__(
        self,
        db: Any,
        clock: Callable[[], float],
        *,
        reader: Reader | None = None,
        linear: LinearIssueCreator | None = None,
    ) -> None:
        self.db = db
        self.clock = clock
        self._reader = reader
        self._linear = linear

    @property
    def reader(self) -> Reader:
        return self._reader or default_reader()

    def _rows(self, where: str, params: tuple = ()) -> list[dict]:
        # Every WHERE/ORDER fragment is a constant at its call site.
        return [
            dict(zip(COLUMNS, row, strict=True))
            for row in self.db.execute(f"{SELECT} WHERE {where}", params)  # noqa: S608
        ]

    def get(self, job_id: str) -> dict | None:
        return next(iter(self._rows("id = ?", (job_id,))), None)

    def for_assignment(self, assignment_id: str) -> dict | None:
        return next(iter(self._rows("assignment_id = ?", (assignment_id,))), None)

    def owns_ticket(self, repository: str, issue_id: str) -> bool:
        return bool(
            self._rows(
                "repository = ? AND issue_id = ? AND state = 'ticketed'", (repository, issue_id)
            )
        )

    def update(self, job: dict, **changes: object) -> None:
        changes["updated_at"] = self.clock()
        fields = ", ".join(f"{column} = ?" for column in changes)
        self.db.execute(
            f"UPDATE registry_shared_tooling_jobs SET {fields} WHERE id = ?",  # noqa: S608
            (*changes.values(), job["id"]),
        )

    def _assignment_status(self, job: dict) -> str:
        rows = self.db.execute(
            "SELECT status FROM registry_ticket_assignments WHERE id = ?", (job["assignment_id"],)
        )
        return rows[0][0] if rows else ""

    def blocked(self, assignment_id: str) -> bool:
        """Whether another job in the repository is running, or is newer and waiting."""
        job = self.for_assignment(assignment_id)
        if job is None:
            return False
        for other in self._rows("repository = ? AND assignment_id <> ''", (job["repository"],)):
            if other["id"] == job["id"]:
                continue
            status = self._assignment_status(other)
            if status in LIVE or (status in WAITING and other["created_at"] > job["created_at"]):
                return True
        return False

    def close(self, job: dict, state: str) -> None:
        """End a job nobody has started, or whose session has nothing left to do."""
        self.update(job, state=state)
        self.db.execute(
            "UPDATE registry_ticket_assignments SET status = 'held', stall_reason = ?, "
            "updated_at = ? WHERE id = ? AND status IN ('queued', 'released')",
            (f"Shared files update closed: {state}", self.clock(), job["assignment_id"]),
        )

    def request(self, repository: str, version: str, source: str, *, current: bool) -> None:
        """Bring one repository's jobs in line with ``version``."""
        jobs = self._rows("repository = ? ORDER BY created_at DESC, id", (repository,))
        waiting = [
            job
            for job in jobs
            if job["state"] == "needs_ticket"
            or (job["state"] == "ticketed" and self._assignment_status(job) in WAITING)
        ]
        if current:
            for job in waiting:
                self.close(job, "current")
            return
        same = next((job for job in jobs if job["version"] == version), None)
        now = self.clock()
        if same and (same is jobs[0] or same in waiting or self._assignment_status(same) in LIVE):
            if same is not jobs[0]:
                # Newest means wanted now: ``finished_state`` accepts later versions.
                self.update(same, created_at=now)
            for job in waiting:
                if job is not same:
                    self.close(job, "superseded")
            return
        if same:
            # The source moved away from this version and came back to it.
            self.db.execute("DELETE FROM registry_shared_tooling_jobs WHERE id = ?", (same["id"],))
        if waiting:
            self.update(waiting[0], version=version, source_repository=source, created_at=now)
            for job in waiting[1:]:
                self.close(job, "superseded")
            return
        row = {
            "id": uuid.uuid4().hex,
            "repository": repository,
            "version": version,
            "source_repository": source,
            "state": "needs_ticket",
            "issue_id": str(uuid.uuid4()),
            "created_at": now,
            "updated_at": now,
        }
        self.db.execute(
            f"INSERT INTO registry_shared_tooling_jobs ({', '.join(row)}) "  # noqa: S608
            f"VALUES ({', '.join('?' for _ in row)})",
            tuple(row.values()),
        )

    def finished_state(self, job: dict) -> str:
        """``current`` or ``not_installed`` when a session has nothing to do, else ""."""
        try:
            installed = installed_version(self.reader, job["repository"])
        except RulesReadError:
            raise EvidenceUnavailable("the repository's shared files could not be read") from None
        if not installed:
            return "not_installed"
        # The session installs what the source holds then, which may be newer.
        wanted = self._rows(
            "repository = ? AND created_at >= ? AND state <> 'superseded'",
            (job["repository"], job["created_at"]),
        )
        return "current" if installed in {row["version"] for row in wanted} else ""

    def needing_ticket(self) -> list[dict]:
        if not (self._linear or os.environ.get(CREATE_KEY_ENV)):
            return []
        return self._rows(
            "state = 'needs_ticket' AND checked_at <= ? ORDER BY created_at, id",
            (self.clock() - RECHECK_SECONDS,),
        )

    def create_ticket(self, job: dict, organization: str, team_id: str) -> dict:
        """The job's Linear ticket, created on the first call that reaches Linear."""
        names = {"source": job["source_repository"], "repository": job["repository"]}
        creator = self._linear or LinearIssueCreator(
            os.environ.get(CREATE_KEY_ENV, ""),
            endpoint=os.environ.get(LINEAR_ENDPOINT_ENV, "") or DEFAULT_ENDPOINT,
        )
        try:
            return creator.create(
                job["issue_id"],
                organization=organization,
                team_id=team_id,
                title=TITLE.format(**names),
                description=BODY.format(**names),
            )
        except (LinearError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            logger.warning("Shared files ticket was not created: %s", type(exc).__name__)
            raise EvidenceUnavailable("Linear did not create the ticket") from None
        finally:
            if creator is not self._linear:
                creator.close()


def on_push(payload: Mapping[str, Any]) -> None:
    """A verified push event. Only a default-branch push to the named source counts."""
    try:
        source = os.environ.get(SOURCE_ENV, "").strip()
        repository = payload.get("repository") or {}
        name = str(repository.get("full_name") or "")
        branch = str(repository.get("default_branch") or "")
        if not source or name.lower() != source.lower():
            return
        if not branch or payload.get("ref") != f"refs/heads/{branch}" or payload.get("deleted"):
            return
        from mira.registry.ticket_api import dispatcher

        dispatcher().request_shared_updates(name)
    except Exception as exc:
        logger.warning("Shared files update skipped: %s", type(exc).__name__)
