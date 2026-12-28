"""One update job per repository when the shared hooks, skills and rules change.

A push to the default branch of the one source repository (``named_source``)
starts it (``on_push``). A regular check in the ticket reconciliation loop finds a
change whose push was lost or came while dispatch was stopped. The version is the
digest of all the originals that the install script records as ``source`` in
``installed.json``, computed by the script's own ``install_state.py``. Each
repository in the ticket dispatch allowlist whose ``installed.json`` records
another version, or none, gets a job. A repository without that file is skipped:
the first install is made by a person. An archived repository is skipped too: it
takes no pull request.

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
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx

from mira.registry.github_reader import GitReadError, Reader, default_reader
from mira.registry.linear import DEFAULT_ENDPOINT, LinearError, LinearIssueCreator
from mira.registry.ticket_evidence import LINEAR_ENDPOINT_ENV, EvidenceUnavailable

logger = logging.getLogger(__name__)

SOURCE_ENV = "KORY_SOURCE_SHARED_TOOLING_SOURCE"
# The source has this name, under the owner of the enabled repositories, unless
# the setting names another repository. These settings stop the updates.
SOURCE_NAME = "kory-source"
SOURCE_OFF = ("off", "0", "false", "no")
SCAN_SECONDS = 900
CREATE_KEY_ENV = "KORY_SOURCE_TICKET_LINEAR_CREATE_KEY"
# A failed ticket creation, and a session that opened no pull request, are
# looked at again at most this often.
RECHECK_SECONDS = 300
# An install from before the version was recorded. It equals no version, so it gets a job.
UNRECORDED = "unrecorded"
# An archived repository is read-only. It gets no job, whatever it has installed.
ARCHIVED = "archived"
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
    "ticket_closed",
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


def named_source(repositories: Iterable[str]) -> str:
    """The one repository whose pushes count, or "" when updates are off or it is unclear."""
    setting = os.environ.get(SOURCE_ENV, "").strip().lower()
    if setting:
        return "" if setting in SOURCE_OFF else setting
    owners = {repository.split("/")[0].lower() for repository in repositories}
    return f"{owners.pop()}/{SOURCE_NAME}" if len(owners) == 1 else ""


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
                raise GitReadError(f"{path} must be a file, not a link")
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
            raise GitReadError(f"the shared files are incomplete ({type(exc).__name__})") from exc


def installed_version(reader: Reader, repository: str) -> str:
    """The version installed on the default branch, "" when nothing is, or ``ARCHIVED``."""
    state = install_state()
    head = reader.open_head(repository)
    if head is None:
        return ARCHIVED
    entry = reader.tree(repository, head).get(state.LOCK)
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
        """End a job nobody has started, or whose session has nothing left to do.

        Its ticket is closed by the next reconciliation (``needing_close``).
        """
        self.update(job, state=state, checked_at=0)
        self.db.execute(
            "UPDATE registry_ticket_assignments SET status = 'held', stall_reason = ?, "
            "updated_at = ? WHERE id = ? AND status IN ('queued', 'released')",
            (f"Shared files update closed: {state}", self.clock(), job["assignment_id"]),
        )

    def request(self, repository: str, version: str, source: str, *, installed: str) -> None:
        """Bring one repository's jobs in line with ``version``, given what it has installed."""
        jobs = self._rows("repository = ? ORDER BY created_at DESC, id", (repository,))
        waiting = [
            job
            for job in jobs
            if job["state"] == "needs_ticket"
            or (job["state"] == "ticketed" and self._assignment_status(job) in WAITING)
        ]
        if installed in (version, ARCHIVED):
            for job in waiting:
                self.close(job, ARCHIVED if installed == ARCHIVED else "current")
            return
        same = next((job for job in jobs if job["version"] == version), None)
        now = self.clock()
        # A closed job does not count: the repository is behind again, or open again.
        ended = same is not None and same["state"] not in ("needs_ticket", "ticketed")
        if (
            same
            and not ended
            and (same is jobs[0] or same in waiting or self._assignment_status(same) in LIVE)
        ):
            if same is not jobs[0]:
                # Newest means wanted now: ``finished_state`` accepts later versions.
                self.update(same, created_at=now)
            for job in waiting:
                if job is not same:
                    self.close(job, "superseded")
            return
        if same:
            # The source moved away from this version and came back to it, or the job
            # was closed and the repository is behind again.
            # Its row stays until its ticket is closed, and gives up the version.
            self.update(same, version=f"{version}#{same['id']}")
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
        """Why a session has nothing to do: current, not_installed or archived. Else ""."""
        try:
            installed = installed_version(self.reader, job["repository"])
        except GitReadError:
            raise EvidenceUnavailable("the repository's shared files could not be read") from None
        if not installed:
            return "not_installed"
        if installed == ARCHIVED:
            return ARCHIVED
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

    def needing_close(self) -> list[dict]:
        """Ended jobs whose ticket may still be open. A lost answer can hide a created one."""
        if not (self._linear or os.environ.get(CREATE_KEY_ENV)):
            return []
        return self._rows(
            "state IN ('current', 'not_installed', 'archived', 'superseded') AND ticket_closed = 0 "
            "AND checked_at <= ? ORDER BY created_at, id",
            (self.clock() - RECHECK_SECONDS,),
        )

    @contextmanager
    def _writer(self, action: str) -> Iterator[LinearIssueCreator]:
        writer = self._linear or LinearIssueCreator(
            os.environ.get(CREATE_KEY_ENV, ""),
            endpoint=os.environ.get(LINEAR_ENDPOINT_ENV, "") or DEFAULT_ENDPOINT,
        )
        try:
            yield writer
        except (LinearError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            logger.warning("Shared files ticket was not %s: %s", action, type(exc).__name__)
            raise EvidenceUnavailable(f"The ticket was not {action}") from None
        finally:
            if writer is not self._linear:
                writer.close()

    def create_ticket(self, job: dict, organization: str, team_id: str) -> dict:
        """The job's Linear ticket, created on the first call that reaches Linear."""
        names = {"source": job["source_repository"], "repository": job["repository"]}
        with self._writer("created") as linear:
            return linear.create(
                job["issue_id"],
                organization=organization,
                team_id=team_id,
                title=TITLE.format(**names),
                description=BODY.format(**names),
            )

    def close_ticket(self, job: dict, organization: str) -> None:
        """Completed when the repository is current, else canceled."""
        with self._writer("closed") as linear:
            linear.finish(
                job["issue_id"], organization=organization, completed=job["state"] == "current"
            )


def on_push(payload: Mapping[str, Any]) -> None:
    """A verified push event. Only a default-branch push to the named source counts."""
    try:
        repository = payload.get("repository") or {}
        name = str(repository.get("full_name") or "")
        branch = str(repository.get("default_branch") or "")
        wanted = os.environ.get(SOURCE_ENV, "").strip().lower() or SOURCE_NAME
        if name.lower().rpartition("/")[2] != wanted.rpartition("/")[2]:
            return  # Most pushes. The full name is compared below.
        if not branch or payload.get("ref") != f"refs/heads/{branch}" or payload.get("deleted"):
            return
        from mira.registry.ticket_api import dispatcher

        service = dispatcher()
        if name.lower() == named_source(service.config.repositories):
            service.request_shared_updates(name)
    except Exception as exc:
        logger.warning("Shared files update skipped: %s", type(exc).__name__)
