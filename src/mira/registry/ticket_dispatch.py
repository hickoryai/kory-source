"""Durable ticket assignments over the workstation registry's write lock."""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from mira.registry import worker_pool
from mira.registry.agent_network import (
    MessagingUnavailable,
    claimed_owner,
    machine_registration,
    resolve_person,
    session_principal,
)
from mira.registry.github_reader import GitReadError
from mira.registry.model import Actor, Forbidden, NotFound, RegistryError
from mira.registry.repository_scope import record_visible
from mira.registry.shared_tooling_jobs import (
    ARCHIVED,
    RECHECK_SECONDS,
    SharedToolingJobs,
    installed_version,
    named_source,
    source_version,
)
from mira.registry.ticket_evidence import EvidenceUnavailable, TicketEvidence, pr_number, pr_url
from mira.registry.workstation_pool import dedicated_workstations
from mira.registry.workstations import StartRefused

if TYPE_CHECKING:
    from mira.registry.agent_network import AgentNetwork

logger = logging.getLogger(__name__)

REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
ACTIVE = ("claimed", "started", "stalled")
ACTIONABLE = {
    "pr_missing": "Open the pull request for the completed ticket work.",
    "review_feedback": "Address the outstanding pull request review feedback.",
    "checks_failed": "Investigate the failing pull request checks.",
    "session_idle": "Check the current pull request and resume the pending ticket work.",
}
ProgressState = Literal[
    "working",
    "waiting_ci",
    "waiting_review",
    "stopped",
    "policy_hold",
    "grant_revoked",
    "pr_missing",
    "review_feedback",
    "checks_failed",
    "session_idle",
    "shipped",
]
REPORT_FRESH_SECONDS = 90
STALL_SECONDS = 300
WAKE_GRACE_SECONDS = 180
# How long a workstation is not offered a ticket it could not start. Only failed
# launches in a row make the wait longer.
RELEASE_WAIT_SECONDS = 60
MAX_RELEASE_WAIT_SECONDS = 1800
WARN_LAUNCH_FAILURES = 3
# States a session with no pull request may report once its work is over.
NO_PR_STATES = ("stopped", "pr_missing", "session_idle")
NOTHING_CHANGED = "The install changed nothing, but the repository is not current"
COLUMNS = (
    "id",
    "organization",
    "repository",
    "issue_id",
    "ticket",
    "ticket_url",
    "status",
    "workstation_id",
    "claim_id",
    "authorized_owner",
    "authorization_id",
    "session_id",
    "pr_number",
    "merge_sha",
    "report_sequence",
    "progress",
    "progress_state",
    "report_at",
    "progress_at",
    "wake_progress",
    "wake_at",
    "stall_reason",
    "released_by",
    "release_count",
    "retry_at",
    "created_at",
    "updated_at",
)
NO_RELEASE = {"released_by": "", "release_count": 0, "retry_at": 0}
SELECT = f"SELECT {', '.join(COLUMNS)} FROM registry_ticket_assignments"


@dataclass(frozen=True)
class DispatchConfig:
    enabled: bool
    organization: str
    repositories: dict[str, str]
    candidates: tuple[str, ...]
    seats: int = 1
    review_reserve: int = 1

    @classmethod
    def from_env(cls) -> DispatchConfig:
        prefix = "KORY_SOURCE_TICKET_"
        organization = os.environ.get(prefix + "LINEAR_ORGANIZATION", "").strip()
        candidates = tuple(
            dict.fromkeys(
                key.strip()
                for key in os.environ.get(prefix + "WORKSTATIONS", "").split(",")
                if key.strip()
            )
        )
        try:
            mapping = json.loads(os.environ.get(prefix + "REPOSITORIES", "{}"))
            if not isinstance(mapping, dict) or any(
                not REPOSITORY.fullmatch(repo) or not isinstance(team, str) or not team.strip()
                for repo, team in mapping.items()
            ):
                raise ValueError
            seats = int(os.environ.get(prefix + "SEATS", "1"))
            reserve = int(os.environ.get(prefix + "REVIEW_RESERVE", "1"))
            if not 1 <= seats <= 100 or not 1 <= reserve <= 100 or len(organization) > 128:
                raise ValueError
        except (ValueError, TypeError):
            raise RegistryError("Invalid ticket dispatch configuration") from None
        return cls(
            # On by default. Only these exact values run: anything else, including
            # an empty or mistyped setting, stops dispatch. ENABLED is the older
            # opt-in switch; a deployment that sets it to hold dispatch stays held.
            os.environ.get(prefix + "DISABLED", "0") == "0"
            and os.environ.get(prefix + "ENABLED", "1") == "1",
            organization,
            {repo.lower(): team.strip() for repo, team in mapping.items()},
            candidates,
            seats,
            reserve,
        )


class TicketDispatch:
    def __init__(
        self,
        net: AgentNetwork,
        config: DispatchConfig,
        evidence: TicketEvidence | None = None,
        jobs: SharedToolingJobs | None = None,
    ) -> None:
        self.net = net
        self.db = net.db
        self.boxes = net.workstations
        self.config = config
        self.evidence = evidence if evidence is not None else TicketEvidence()
        self.jobs = jobs if jobs is not None else SharedToolingJobs(net.db, net.clock)

    def _rows(self, where: str, params: tuple = ()) -> list[dict]:
        # Every WHERE/ORDER fragment is a constant at its call site.
        return [
            dict(zip(COLUMNS, row, strict=True))
            for row in self.db.execute(f"{SELECT} WHERE {where}", params)  # noqa: S608
        ]

    def _get(self, assignment_id: str) -> dict:
        rows = self._rows("id = ?", (assignment_id,))
        if not rows:
            raise NotFound("Unknown ticket assignment")
        return rows[0]

    def _session_assigned(self, session_id: str) -> bool:
        return bool(
            session_id
            and self.db.execute(
                "SELECT id FROM registry_ticket_assignments WHERE session_id = ? LIMIT 1",
                (session_id,),
            )
        )

    def _hold_link(self, session_id: str, number: int) -> tuple[str, int]:
        return ("", 0) if self._session_assigned(session_id) else (session_id, number)

    def _update(self, row: dict, **changes: object) -> dict:
        changes["updated_at"] = self.net.clock()
        fields = ", ".join(f"{column} = ?" for column in changes)
        self.db.execute(
            f"UPDATE registry_ticket_assignments SET {fields} WHERE id = ?",  # noqa: S608
            (*changes.values(), row["id"]),
        )
        return {**row, **changes}

    def view(self, row: dict) -> dict:
        return {
            "id": row["id"],
            "repository": row["repository"],
            "issue_id": row["issue_id"],
            "ticket": row["ticket"],
            "ticket_url": row["ticket_url"],
            "status": row["status"],
            "workstation_id": row["workstation_id"],
            "claim_id": row["claim_id"],
            "session_id": row["session_id"],
            "pr": pr_url(row["repository"], row["pr_number"]) if row["pr_number"] else "",
            "merge_sha": row["merge_sha"],
            "stall_reason": row["stall_reason"],
        }

    def detail(self, session_id: str) -> dict | None:
        rows = self._rows("session_id = ? ORDER BY created_at DESC LIMIT 1", (session_id,))
        if not rows:
            return None
        view = self.view(rows[0])
        return {key: view[key] for key in ("status", "pr", "stall_reason")}

    def _worker_view(self, row: dict) -> dict:
        return {
            **self.view(row),
            "authorized_owner": row["authorized_owner"],
            "authorization_id": row["authorization_id"],
        }

    def enabled(self) -> bool:
        return bool(
            self.config.enabled
            and self.config.organization
            and self.config.repositories
            and (self.config.candidates or dedicated_workstations())
            and not self.db.execute(
                "SELECT id FROM registry_ticket_dispatch_switch WHERE id = 1 AND paused = 1"
            )
        )

    def switch(self, paused: bool) -> dict:
        with self.net._locked():
            self.db.execute(
                "INSERT INTO registry_ticket_dispatch_switch (id, paused) VALUES (1, ?) "
                "ON CONFLICT (id) DO UPDATE SET paused = excluded.paused",
                (int(paused),),
            )
            return {"paused": paused, "enabled": self.enabled()}

    def _repo_allowed(self, repository: str) -> bool:
        return repository in self.config.repositories and record_visible(
            {"repo": repository, "repo_platform": "github"}
        )

    def _grant(self, box: dict, repository: str) -> tuple[str, str] | None:
        members = self.net.members()
        owner = self.boxes._owner(box, members)
        if not self.boxes.accepts_owner(box["id"], owner, members):
            return None
        grants = self.db.execute(
            "SELECT owner, id FROM registry_ticket_authorizations WHERE workstation_id = ? "
            "AND repository = ? AND owner = ?",
            (box["id"], repository, owner),
        )
        if grants:
            return grants[0]
        if box["id"] in dedicated_workstations():
            # Always on, for every repository. A claim saves this id and is
            # compared with it later, so it is the same on every call.
            return owner, uuid.uuid5(uuid.NAMESPACE_URL, f"dedicated:{box['id']}").hex
        return None

    def _listed(self, workstation_id: str) -> bool:
        """Whether this box may take tickets. A personal one also needs its owner's switch.

        With a dedicated pool configured, every registered box may. Without one,
        only the boxes in ``KORY_SOURCE_TICKET_WORKSTATIONS``.
        """
        if dedicated_workstations():
            return bool(self.config.repositories)
        return workstation_id in self.config.candidates

    def authorization_workstations(self) -> set[str]:
        if dedicated_workstations():
            return {key for (key,) in self.db.execute("SELECT id FROM registry_workstations")}
        previous = self.db.execute(
            "SELECT DISTINCT workstation_id FROM registry_ticket_authorizations"
        )
        return set(self.config.candidates) | {workstation for (workstation,) in previous}

    def authorization(self, box: dict, user: str, is_admin: bool) -> dict | None:
        owner = self.boxes._owner(box)
        is_owner = bool(owner and user == owner)
        if not (is_owner or is_admin):
            return None
        eligible = [
            repo
            for repo in sorted(self.config.repositories)
            if self._repo_allowed(repo) and self._advertises(box, repo)
        ]
        if box["id"] in dedicated_workstations():
            if not self._listed(box["id"]):
                return None
            # No switch. It is off only for an owner Source refuses.
            accepted = self.boxes.accepts_owner(box["id"], owner, self.net.members())
            return {
                "always_on": accepted,
                "can_enable": False,
                "can_revoke": False,
                "repositories": eligible if accepted else [],
                "eligible_repositories": eligible,
            }
        rows = self.db.execute(
            "SELECT repository FROM registry_ticket_authorizations "
            "WHERE workstation_id = ? ORDER BY repository",
            (box["id"],),
        )
        if not rows and not self._listed(box["id"]):
            return None
        return {
            "always_on": False,
            "can_enable": is_owner and self._listed(box["id"]),
            "can_revoke": True,
            "repositories": [repo for (repo,) in rows],
            "eligible_repositories": eligible,
        }

    def authorize(
        self, workstation_id: str, repository: str, user: str, *, is_admin: bool, enabled: bool
    ) -> dict:
        repository = repository.lower()
        with self.net._locked():
            box = self.boxes._get(workstation_id)
            if box is None:
                raise NotFound("Unknown workstation")
            access = self.authorization(box, user, is_admin)
            if access and workstation_id in dedicated_workstations():
                raise RegistryError("A dedicated workstation has no ticket execution switch")
            if access is None or (enabled and not access["can_enable"]):
                raise Forbidden("Only the workstation owner can enable ticket execution")
            if enabled:
                if not self._repo_allowed(repository) or not self._advertises(box, repository):
                    raise RegistryError("Repository is unavailable for ticket execution")
                if not self._grant(box, repository):
                    self.db.execute(
                        "INSERT INTO registry_ticket_authorizations "
                        "(workstation_id, repository, owner, id) VALUES (?, ?, ?, ?) "
                        "ON CONFLICT (workstation_id, repository) DO UPDATE SET "
                        "owner = excluded.owner, id = excluded.id",
                        (workstation_id, repository, user, uuid.uuid4().hex),
                    )
            else:
                self.db.execute(
                    "DELETE FROM registry_ticket_authorizations "
                    "WHERE workstation_id = ? AND repository = ?",
                    (workstation_id, repository),
                )
            return self.authorization(box, user, is_admin) or {
                "always_on": False,
                "can_enable": False,
                "can_revoke": True,
                "repositories": [],
                "eligible_repositories": [],
            }

    @staticmethod
    def _advertises(box: dict, repository: str) -> bool:
        return any(
            entry["available"] and entry["key"].lower() == repository
            for entry in json.loads(box["repositories_json"])
        )

    def _local_work(
        self,
        repo: str,
        issue_id: str,
        ticket: str,
        url: str,
        *,
        original_session: str = "",
        include_inactive: bool = False,
    ) -> tuple[str, int]:
        """Read the registry again under the claim lock, including delayed sessions."""
        sessions = self.db.execute(
            "SELECT id, pr, status, expires_at FROM registry_agent_sessions "
            "WHERE LOWER(repo) = ? AND repo_platform IN ('', 'github') "
            "AND LOWER(ticket) IN (?, ?, ?) AND moved_to = '' "
            "ORDER BY registered_at DESC, id",
            (repo, issue_id.lower(), ticket.lower(), url.lower()),
        )
        now = self.net.clock()
        for session_id, link, status, deadline in sessions:
            if session_id != original_session and (
                include_inactive or (status == "live" and deadline > now)
            ):
                return session_id, pr_number(repo, link)
        for _, link, _, _ in sessions:
            if number := pr_number(repo, link):
                return "", number
        decisions = self.db.execute(
            "SELECT pr FROM registry_decisions WHERE LOWER(repo) = ? "
            "AND repo_platform IN ('', 'github') AND LOWER(ticket) IN (?, ?, ?) AND pr <> '' "
            "ORDER BY updated_at DESC, id",
            (repo, issue_id.lower(), ticket.lower(), url.lower()),
        )
        return "", next((number for (pr,) in decisions if (number := pr_number(repo, pr))), 0)

    def _assignment_local_work(
        self,
        row: dict,
        issue: dict | None,
        *,
        original_session: str = "",
        include_inactive: bool = False,
    ) -> tuple[str, int]:
        repo, issue_id = row["repository"], row["issue_id"]
        saved = row["ticket"], row["ticket_url"]
        session, number = self._local_work(
            repo,
            issue_id,
            *saved,
            original_session=original_session,
            include_inactive=include_inactive,
        )
        if session or not issue:
            return session, number
        current = issue["identifier"], issue["url"]
        if current != saved:
            current_session, current_number = self._local_work(
                repo,
                issue_id,
                *current,
                original_session=original_session,
                include_inactive=include_inactive,
            )
            if current_session:
                return current_session, current_number
            number = number or current_number
        return session, number

    def _saved(self, repository: str, issue_id: str) -> dict | None:
        rows = self._rows(
            "organization = ? AND repository = ? AND issue_id = ?",
            (self.config.organization, repository, issue_id),
        )
        return rows[0] if rows else None

    def _issue(self, repo: str, issue_id: str) -> dict | None:
        issue = self.evidence.issue(
            issue_id, self.config.organization, self.config.repositories[repo]
        )
        if issue and self.jobs.owns_ticket(repo, issue_id):
            # Kory Source created this ticket for a job, so it needs no label.
            # Evidence already answers None once it is closed or in another team.
            return {**issue, "eligible": True}
        return issue

    def intake(self, repository: str, issue_id: str, *, legacy_started: bool) -> dict:
        repository = repository.lower()
        if not self.enabled():
            return {"status": "disabled"}
        if not self._repo_allowed(repository):
            raise Forbidden("Repository is outside the ticket dispatch allowlist")
        with self.net._locked():
            if saved := self._saved(repository, issue_id):
                if legacy_started and saved["status"] in ("queued", "released"):
                    saved = self._update(saved, status="held", stall_reason="Existing runner")
                return self.view(saved)
        issue = self._issue(repository, issue_id)
        if not issue or not issue["eligible"]:
            raise Forbidden("Linear ticket is outside the dispatch policy")
        existing_pr = self.evidence.existing_pr(repository, issue)
        with self.net._locked():
            if not self.enabled():
                return {"status": "disabled"}
            if saved := self._saved(repository, issue_id):
                if legacy_started and saved["status"] in ("queued", "released"):
                    saved = self._update(saved, status="held", stall_reason="Existing runner")
                return self.view(saved)
            session, number = self._local_work(
                repository, issue_id, issue["identifier"], issue["url"]
            )
            if not session:
                number = number or pr_number(repository, existing_pr)
            hold = bool(legacy_started or session or number)
            session, number = self._hold_link(session, number)
            return self.view(
                self._insert(
                    repository,
                    issue,
                    status="held" if hold else "queued",
                    session_id=session,
                    pr_number=number,
                    stall_reason="Existing ticket work" if hold else "",
                )
            )

    def _insert(self, repository: str, issue: dict, **fields: object) -> dict:
        now = self.net.clock()
        row = {
            "id": uuid.uuid4().hex,
            "organization": self.config.organization,
            "repository": repository,
            "issue_id": issue["id"],
            "ticket": issue["identifier"],
            "ticket_url": issue["url"],
            **fields,
            "created_at": now,
            "updated_at": now,
        }
        self.db.execute(
            f"INSERT INTO registry_ticket_assignments ({', '.join(row)}) "  # noqa: S608
            f"VALUES ({', '.join('?' for _ in row)})",
            tuple(row.values()),
        )
        return self._get(str(row["id"]))

    def request_shared_updates(self, source: str) -> None:
        """Give each enabled repository that is behind ``source`` one update job."""
        if not self.enabled():
            return
        version = source_version(self.jobs.reader, source)
        if not version:
            logger.warning("The shared files source does not hold the originals")
            return
        for repository in self.config.repositories:
            if repository == source.lower() or not self._repo_allowed(repository):
                continue
            try:
                installed = installed_version(self.jobs.reader, repository)
            except GitReadError as exc:
                logger.warning("Shared files of %s not read: %s", repository, exc)
                continue
            if not installed:
                continue
            with self.net._locked():
                if not self.enabled():
                    return
                self.jobs.request(repository, version, source, installed=installed)
        self.create_job_tickets()

    def scan_shared_updates(self) -> None:
        """Find a change whose push was lost or came while dispatch was stopped."""
        if source := named_source(self.config.repositories):
            try:
                self.request_shared_updates(source)
            except GitReadError as exc:
                logger.warning("Shared files source %s not read: %s", source, exc)

    def close_job_tickets(self) -> None:
        """Close the ticket of each job that ended without a pull request."""
        for job in self.jobs.needing_close():
            if not self.enabled() or not self._repo_allowed(job["repository"]):
                continue
            try:
                self.jobs.close_ticket(job, self.config.organization)
                done: dict = {"ticket_closed": 1}
            except EvidenceUnavailable:
                done = {"checked_at": self.net.clock()}
            with self.net._locked():
                self.jobs.update(job, **done)

    def create_job_tickets(self) -> None:
        """Create the ticket and the queued assignment of each job that has none."""
        for job in self.jobs.needing_ticket():
            repository = job["repository"]
            if not self.enabled() or not self._repo_allowed(repository):
                continue
            issue = None
            try:
                finished = self.jobs.finished_state(job)
                if not finished:
                    issue = self.jobs.create_ticket(
                        job, self.config.organization, self.config.repositories[repository]
                    )
            except EvidenceUnavailable:
                with self.net._locked():
                    self.jobs.update(job, checked_at=self.net.clock())
                continue
            with self.net._locked():
                current = self.jobs.get(job["id"])
                if not current or current["state"] != "needs_ticket":
                    continue
                if issue:
                    # Intake may have saved the ticket while its creation was retried.
                    row = self._saved(repository, issue["id"]) or self._insert(
                        repository, issue, status="queued"
                    )
                    self.jobs.update(job, state="ticketed", assignment_id=row["id"])
                elif current["version"] == job["version"]:
                    self.jobs.close(job, finished)

    def _eligible_grant(self, workstation_id: str, row: dict) -> tuple[str, str] | None:
        repo = row["repository"]
        if row["organization"] != self.config.organization or not self._repo_allowed(repo):
            return None
        box = self.boxes._get(workstation_id)
        if not box or not self.boxes._connected(box, self.net.clock()):
            return None
        if not self._advertises(box, repo):
            return None
        return self._grant(box, repo)

    def _waiting(self, workstation_id: str, row: dict) -> bool:
        """Whether this box gave the ticket back too recently to have it again."""
        return row["released_by"] == workstation_id and self.net.clock() < row["retry_at"]

    def candidate(self, row: dict) -> tuple[str, str, str] | None:
        """The box for this ticket now. Claim rechecks under lock.

        With a dedicated pool configured, it is the box with the most overall
        room (``worker_pool.choose``). Without one, it is the first suitable
        box in the configured list.
        """
        if self.jobs.blocked(row["id"]):
            return None
        if dedicated_workstations():
            return self._pool_candidate(row)
        for workstation_id in self.config.candidates:
            if self._waiting(workstation_id, row):
                continue
            if not (grant := self._eligible_grant(workstation_id, row)):
                continue
            box = self.boxes._get(workstation_id)
            if not box:
                continue
            ((active,),) = self.db.execute(
                "SELECT COUNT(*) FROM registry_ticket_assignments "
                "WHERE workstation_id = ? AND status IN (?, ?, ?)",
                (workstation_id, *ACTIVE),
            )
            ((starts,),) = self.db.execute(
                "SELECT COUNT(*) FROM registry_workstation_starts "
                "WHERE workstation_id = ? AND status IN ('pending', 'claimed', 'unconfirmed')",
                (workstation_id,),
            )
            free = min(box["capacity_free"], box["capacity_total"])
            if active < self.config.seats and active + starts < free - self.config.review_reserve:
                return workstation_id, *grant
        return None

    def _pool_candidate(self, row: dict) -> tuple[str, str, str] | None:
        grants = {}
        switched_on = {
            workstation_id
            for (workstation_id,) in self.db.execute(
                "SELECT workstation_id FROM registry_ticket_authorizations WHERE repository = ?",
                (row["repository"],),
            )
        }
        for workstation_id in dedicated_workstations() | switched_on:
            if self._waiting(workstation_id, row):
                continue
            grant = self._eligible_grant(workstation_id, row)
            if grant and self._free_checkout(workstation_id):
                grants[workstation_id] = grant
        choice = worker_pool.choose(worker_pool.load_boxes(self.boxes, grants))
        return (choice.box.id, *grants[choice.box.id]) if choice else None

    def _free_checkout(self, workstation_id: str) -> bool:
        """Room for one more ticket, apart from the accounts."""
        box = self.boxes._get(workstation_id)
        if not box:
            return False
        free = min(box["capacity_free"], box["capacity_total"])
        ((starts,),) = self.db.execute(
            "SELECT COUNT(*) FROM registry_workstation_starts "
            "WHERE workstation_id = ? AND status IN ('pending', 'claimed', 'unconfirmed')",
            (workstation_id,),
        )
        ((active, unseen),) = self.db.execute(
            # A session the last check-in already counted is not counted twice.
            "SELECT COUNT(*), COALESCE(SUM(CASE WHEN status = 'claimed' OR started_at >= ? "
            "THEN 1 ELSE 0 END), 0) FROM registry_ticket_assignments "
            "WHERE workstation_id = ? AND status IN (?, ?, ?)",
            (box["last_seen_at"], workstation_id, *ACTIVE),
        )
        if workstation_id in dedicated_workstations():
            return int(unseen) + starts < free
        # A personal box runs one ticket, and keeps the slot held for reviews.
        return active == 0 and starts < free - self.config.review_reserve

    def _worker_owner(self, workstation_id: str, identity: Actor | None) -> str:
        if identity is None:
            return ""  # The existing REST worker authenticates by association.
        binding = identity.ticket_dispatch
        members = self.net.members()
        owner = resolve_person(identity.owner, members)
        box = self.boxes._get(workstation_id)
        if (
            identity.kind != "agent"
            or not binding
            or binding.workstation_id != workstation_id
            or not box
            or not self.boxes._connected(box, self.net.clock())
            or box["connection_id"] != binding.connection_id
            or owner != self.boxes._owner(box, members)
            or not self.boxes.accepts_owner(workstation_id, owner, members)
        ):
            raise Forbidden("A live, verified workstation and owner binding is required")
        return owner

    def poll(self, workstation_id: str, *, identity: Actor | None = None) -> dict:
        if identity is None:
            return self._poll(workstation_id, "")
        with self.net._locked():
            return self._poll(workstation_id, self._worker_owner(workstation_id, identity))

    def _poll(self, workstation_id: str, owner: str) -> dict:
        pending = self._rows(
            "workstation_id = ? AND status = 'claimed' ORDER BY created_at, id",
            (workstation_id,),
        )
        offers = []
        if self.enabled() and self._listed(workstation_id):
            for row in self._rows("status IN ('queued', 'released') ORDER BY created_at, id"):
                candidate = self.candidate(row)
                if (
                    candidate
                    and candidate[0] == workstation_id
                    and (not owner or candidate[1] == owner)
                ):
                    offers.append({"id": row["id"], "repository": row["repository"]})
                    break
        return {
            "offers": offers,
            "unconfirmed": [
                self._worker_view(row)
                for row in pending
                if not owner or row["authorized_owner"] == owner
            ],
        }

    def _launch_allowed(self, workstation_id: str, row: dict) -> bool:
        return bool(
            self.enabled()
            and self._listed(workstation_id)
            and self._eligible_grant(workstation_id, row)
            == (row["authorized_owner"], row["authorization_id"])
        )

    def _claim_retry(self, row: dict, workstation_id: str, owner: str) -> dict:
        if row["workstation_id"] != workstation_id or (owner and row["authorized_owner"] != owner):
            raise NotFound("Unknown ticket assignment")
        return {**self._worker_view(row), "launch_allowed": False}

    def claim(
        self, assignment_id: str, workstation_id: str, *, identity: Actor | None = None
    ) -> dict:
        with self.net._locked():
            owner = self._worker_owner(workstation_id, identity)
            row = self._get(assignment_id)
            if row["status"] not in ("queued", "released"):
                return self._claim_retry(row, workstation_id, owner)
            self._claim_candidate(row, workstation_id, owner)
            job = self.jobs.for_assignment(assignment_id)
        finished = self.jobs.finished_state(job) if job else ""
        issue = self._issue(row["repository"], row["issue_id"])
        pr = self.evidence.existing_pr(row["repository"], issue) if issue else ""
        with self.net._locked():
            owner = self._worker_owner(workstation_id, identity)
            row = self._get(assignment_id)
            if row["status"] not in ("queued", "released"):
                return self._claim_retry(row, workstation_id, owner)
            candidate = self._claim_candidate(row, workstation_id, owner)
            if job != self.jobs.for_assignment(assignment_id):
                raise StartRefused("unavailable", "The shared files changed; poll again", 409)
            if job and finished:
                self.jobs.close(job, finished)
                return {**self.view(self._get(assignment_id)), "launch_allowed": False}
            repo = row["repository"]
            session, number = self._assignment_local_work(row, issue)
            if not session:
                number = number or pr_number(repo, pr)
            if session or number or not issue or not issue["eligible"]:
                reason = "Existing ticket work" if session or number else "Ticket ineligible"
                session, number = self._hold_link(session, number)
                row = self._update(
                    row,
                    status="held",
                    session_id=session,
                    pr_number=number,
                    stall_reason=reason,
                )
                return {**self.view(row), "launch_allowed": False}
            row = self._update(
                row,
                status="claimed",
                workstation_id=workstation_id,
                claim_id=uuid.uuid4().hex,
                authorized_owner=candidate[1],
                authorization_id=candidate[2],
                ticket=issue["identifier"],
                ticket_url=issue["url"],
                stall_reason="",
                **(NO_RELEASE if row["released_by"] != workstation_id else {}),
            )
            worker_pool.record_start(self.boxes, f"ticket:{row['claim_id']}", workstation_id)
            return {**self._worker_view(row), "launch_allowed": True}

    def _claim_candidate(self, row: dict, workstation_id: str, owner: str) -> tuple[str, str, str]:
        candidate = self.candidate(row) if self.enabled() else None
        if not candidate or candidate[0] != workstation_id or (owner and candidate[1] != owner):
            raise StartRefused("unavailable", "Ticket or workstation is unavailable", 409)
        return candidate

    def _claim(
        self, assignment_id: str, workstation_id: str, claim_id: str, identity: Actor | None
    ) -> dict:
        owner = self._worker_owner(workstation_id, identity)
        row = self._get(assignment_id)
        if (
            row["workstation_id"] != workstation_id
            or row["claim_id"] != claim_id
            or (owner and row["authorized_owner"] != owner)
        ):
            raise NotFound("Unknown ticket claim")
        return row

    def launch_policy(
        self,
        assignment_id: str,
        workstation_id: str,
        claim_id: str,
        *,
        privileged: bool,
        first_prompt: bool = False,
        identity: Actor | None = None,
    ) -> dict:
        """Check assignment authorization immediately before a start or privileged step."""
        with self.net._locked():
            row = self._claim(assignment_id, workstation_id, claim_id, identity)
            allowed = self._launch_allowed(workstation_id, row)
            if privileged:
                return {"allowed": allowed and row["status"] in ("started", "stalled")}
            statuses = ("claimed", "started") if first_prompt else ("claimed",)
            if not allowed or row["status"] not in statuses or row["stall_reason"]:
                return {"allowed": False}
        issue = self._issue(row["repository"], row["issue_id"])
        if (
            not issue
            or not issue["eligible"]
            or self.evidence.existing_pr(row["repository"], issue)
            or (
                first_prompt
                and issue["identifier"] != row["ticket"]
                and self.evidence.existing_pr(
                    row["repository"], {**issue, "identifier": row["ticket"]}
                )
            )
        ):
            return {"allowed": False}
        with self.net._locked():
            current = self._claim(assignment_id, workstation_id, claim_id, identity)
            if current != row or not self._launch_allowed(workstation_id, current):
                return {"allowed": False}
            if first_prompt:
                return {"allowed": self._first_prompt_clear(current, issue, identity)}
            session, number = self._assignment_local_work(current, issue)
            return {"allowed": not session and not number}

    def _first_prompt_clear(self, row: dict, issue: dict, identity: Actor | None) -> bool:
        if not identity or not identity.ticket_dispatch or row["pr_number"]:
            return False
        proof = identity.ticket_dispatch.original_session
        original = ""
        if proof:
            if (proof.assignment_id, proof.claim_id) != (row["id"], row["claim_id"]):
                return False
            original = proof.session_id
            if (
                not original
                or not proof.registration_principal
                or (row["session_id"] and row["session_id"] != original)
            ):
                return False
            if not row["session_id"] and self._session_assigned(original):
                return False
            session = self.net._get_session(original)
            if (
                not session
                or not self._registered_by(session, proof.registration_principal, identity)
                or not self._matches_session(row, session, issue)
                or session["status"] != "live"
                or session["expires_at"] <= self.net.clock()
            ):
                return False
        elif row["session_id"]:
            return False
        conflicting_session, number = self._assignment_local_work(
            row, issue, original_session=original, include_inactive=True
        )
        return not conflicting_session and not number

    @staticmethod
    def _registered_by(session: dict, principal: str, identity: Actor) -> bool:
        """Whether the first-prompt evidence names who registered this session.

        A verified machine registers under its own kind of principal, which the
        evidence cannot carry. For its session the evidence names the machine, or
        the worker that reports the session. ``_matches_session`` then requires
        that machine's recovered workstation and owner to be the claim's.
        """
        if session["principal"] == principal:
            return True
        machine = machine_registration(session)
        return bool(machine) and principal in (
            machine,
            session_principal(Actor("agent", identity.sub, owner=identity.owner)),
        )

    def receipt(
        self,
        assignment_id: str,
        workstation_id: str,
        claim_id: str,
        *,
        outcome: str,
        session_id: str,
        reason: str,
        identity: Actor | None = None,
    ) -> dict:
        with self.net._locked():
            row = self._claim(assignment_id, workstation_id, claim_id, identity)
            if row["status"] != "claimed":
                already_started = (
                    outcome == "started"
                    and row["session_id"] == session_id
                    and (row["status"] in ("started", "stalled") or self._finished(row))
                )
                already_unstarted = outcome == "not_started" and row["status"] in (
                    "released",
                    "held",
                )
                if already_started or already_unstarted:
                    return self.view(row)
                raise StartRefused("settled", "Ticket claim is already settled", 409)
            if outcome == "unknown":
                return self.view(self._update(row, stall_reason="Start outcome unconfirmed"))
            if outcome == "not_started":
                existing_session, number = self._local_work(
                    row["repository"], row["issue_id"], row["ticket"], row["ticket_url"]
                )
                if existing_session or number:
                    existing_session, number = self._hold_link(existing_session, number)
                    return self.view(
                        self._update(
                            row,
                            status="held",
                            session_id=existing_session,
                            pr_number=number,
                            stall_reason="Existing ticket work",
                        )
                    )
                # The worker durably fences this claim before sending this receipt.
                return self.view(self._release(row, reason))
            session = self.net._get_session(session_id)
            if session is None:
                raise StartRefused("registration_pending", "Session has not registered yet", 409)
            if not self._matches_session(row, session):
                raise Forbidden("The registered session does not match the ticket claim")
            if self._session_assigned(session_id):
                raise StartRefused(
                    "session_in_use", "Session already belongs to another claim", 409
                )
            row = self._update(
                row,
                status="started",
                session_id=session_id,
                started_at=self.net.clock(),
                progress_at=self.net.clock(),
                stall_reason="",
                **NO_RELEASE,
            )
            return self.view(row)

    def _release(self, row: dict, reason: str) -> dict:
        """Queue the ticket again, and let newer ones go first on this box."""
        failures, wait = row["release_count"], RELEASE_WAIT_SECONDS
        if reason == "launch_failed":
            failures += 1
            # The exponent is capped so that a long run of failures stays a small number.
            wait = min(wait * 2 ** min(failures - 1, 10), MAX_RELEASE_WAIT_SECONDS)
            if failures >= WARN_LAUNCH_FAILURES:
                logger.warning(
                    "Ticket %s failed to launch %d times in a row on workstation %s; "
                    "next offer there in %d seconds",
                    row["ticket"],
                    failures,
                    row["workstation_id"],
                    wait,
                )
        return self._update(
            row,
            status="released",
            stall_reason=reason,
            released_by=row["workstation_id"],
            release_count=failures,
            retry_at=self.net.clock() + wait,
        )

    def _finished(self, row: dict) -> bool:
        """Shipped, or an update job whose started session had nothing to change."""
        if row["status"] != "held" or not row["progress_state"]:
            return row["status"] == "shipped"
        job = self.jobs.for_assignment(row["id"])
        return job is not None and job["state"] == "current"

    def _matches_session(self, row: dict, session: dict, issue: dict | None = None) -> bool:
        members = self.net.members()
        session = self.net.with_workstation(session, members)
        owner = resolve_person(claimed_owner(session), members)
        tickets = {row["ticket"].lower(), row["issue_id"], row["ticket_url"].lower()}
        if issue:
            tickets.update((issue["identifier"].lower(), issue["url"].lower()))
        return (
            session["workstation_id"] == row["workstation_id"]
            and owner == row["authorized_owner"]
            and session["repo"].lower() == row["repository"]
            and session["repo_platform"] in ("", "github")
            and not session["moved_to"]
            and session["ticket"].lower() in tickets
        )

    def progress(
        self,
        assignment_id: str,
        workstation_id: str,
        claim_id: str,
        *,
        sequence: int,
        progress: int,
        state: ProgressState,
        number: int,
        merge_sha: str,
        identity: Actor | None = None,
    ) -> dict:
        verified_pr = False
        if number:
            with self.net._locked():
                row = self._claim(assignment_id, workstation_id, claim_id, identity)
            if (
                row["status"] in ("started", "stalled")
                and sequence > row["report_sequence"]
                and not row["pr_number"]
            ):
                repo = row["repository"]
                if row["organization"] != self.config.organization or not self._repo_allowed(repo):
                    raise Forbidden("Repository is outside the ticket dispatch allowlist")
                pull = self.evidence.pull(repo, number, ticket=row["ticket"])
                verified_pr = self._belongs_to_ticket(row, number, pull)
        with self.net._locked():
            row = self._claim(assignment_id, workstation_id, claim_id, identity)
            if self._finished(row):
                return self.view(row)
            if row["status"] not in ("started", "stalled"):
                raise StartRefused("not_started", "A start receipt is required", 409)
            if sequence <= row["report_sequence"]:
                return self.view(row)
            if progress < row["progress"] or (number and row["pr_number"] not in (0, number)):
                raise RegistryError(
                    "Progress cannot move backward or replace a linked pull request"
                )
            if number and not row["pr_number"] and not verified_pr:
                raise StartRefused(
                    "pr_unlinked",
                    "No verified link between this pull request and ticket",
                    409,
                )
            number = number or row["pr_number"]
            if state == "shipped" and not (number and merge_sha):
                raise RegistryError("A shipped report requires a pull request and merge SHA")
            now = self.net.clock()
            changes: dict = {
                "progress_state": state,
                "report_sequence": sequence,
                "report_at": now,
                "pr_number": number,
                "merge_sha": merge_sha if state == "shipped" else "",
            }
            if progress > row["progress"] or number != row["pr_number"]:
                changes.update(
                    progress=progress, progress_at=now, status="started", stall_reason=""
                )
            elif (
                row["status"] == "stalled"
                and state not in ACTIONABLE
                and not (row["stall_reason"] == NOTHING_CHANGED and state == row["progress_state"])
            ):
                changes.update(status="started", stall_reason="")
            return self.view(self._update(row, **changes))

    def _belongs_to_ticket(self, row: dict, number: int, pull: dict) -> bool:
        if pull.get("references_ticket") is True:
            return True
        repo = row["repository"]
        issue = self.evidence.issue(
            row["issue_id"],
            row["organization"],
            self.config.repositories[repo],
            include_closed=True,
        )
        return bool(issue and any(pr_number(repo, url) == number for url in issue.get("prs", ())))

    def _wake_eligible(self, row: dict) -> bool:
        now = self.net.clock()
        return (
            row["progress_state"] in ACTIONABLE
            and row["status"] in ("started", "stalled")
            and now - row["progress_at"] >= STALL_SECONDS
            and now - row["report_at"] < REPORT_FRESH_SECONDS
            and self._launch_allowed(row["workstation_id"], row)
        )

    def reconcile(self) -> None:
        """Verify ship evidence and send at most one recovery message per progress counter."""
        for row in self._rows(
            "status IN ('started', 'stalled') AND (progress_state <> '' OR pr_number <> 0) "
            "ORDER BY created_at, id"
        ):
            try:
                self._reconcile(row)
            except EvidenceUnavailable:
                logger.warning("Ticket dispatch could not verify GitHub evidence for %s", row["id"])
        self.create_job_tickets()
        self.close_job_tickets()

    def _settle_job(self, row: dict) -> bool:
        """Settle an update job whose session opened no pull request."""
        if row["pr_number"] or row["progress_state"] not in NO_PR_STATES:
            return False
        if row["organization"] != self.config.organization or not self._repo_allowed(
            row["repository"]
        ):
            return False
        job = self.jobs.for_assignment(row["id"])
        if not job or self.net.clock() - job["checked_at"] < RECHECK_SECONDS:
            return False
        ticket = {"identifier": row["ticket"], "url": row["ticket_url"], "pr": ""}
        try:
            if self.evidence.existing_pr(row["repository"], ticket):
                return False
            finished = self.jobs.finished_state(job)
        except EvidenceUnavailable:
            with self.net._locked():
                self.jobs.update(job, checked_at=self.net.clock())
            raise
        with self.net._locked():
            current = self._get(row["id"])
            fields = ("status", "session_id", "progress", "progress_state", "pr_number")
            if any(current[field] != row[field] for field in fields):
                return True
            self.jobs.update(job, checked_at=self.net.clock())
            if finished in ("current", ARCHIVED):
                self.jobs.close(job, finished)
                reason = "The repository is archived" if finished == ARCHIVED else ""
                self._update(current, status="held", stall_reason=reason)
                return True
            if row["progress_state"] == "stopped":
                self._update(current, status="stalled", stall_reason=NOTHING_CHANGED)
                return True
        return False

    def _reconcile(self, row: dict) -> None:
        repo, number, state = row["repository"], row["pr_number"], row["progress_state"]
        if self._settle_job(row):
            return
        if state != "shipped" and not self._wake_eligible(row):
            return
        if row["organization"] != self.config.organization or not self._repo_allowed(repo):
            return
        pull = self.evidence.pull(repo, number, ticket=row["ticket"]) if number else None
        if state == "shipped" and not (
            pull
            and pull.get("merged") is True
            and pull.get("merge_commit_sha") == row["merge_sha"]
            and self._belongs_to_ticket(row, number, pull)
        ):
            return
        if pull is None:
            existing = self.evidence.existing_pr(
                repo, {"identifier": row["ticket"], "url": row["ticket_url"], "pr": ""}
            )
            if existing:
                # A delayed worker report may still establish which session owns this PR.
                return
        with self.net._locked():
            current = self._get(row["id"])
            fields = (
                "status",
                "session_id",
                "progress",
                "progress_state",
                "pr_number",
                "merge_sha",
            )
            if any(current[field] != row[field] for field in fields):
                return
            if state == "shipped":
                self._update(current, status="shipped", stall_reason="")
                return
            if not self._wake_eligible(current) or (pull and pull.get("state") != "open"):
                return
            if (state == "pr_missing") != (not number) and state != "session_idle":
                return
            self._wake(current)

    def _wake(self, row: dict) -> None:
        if row["wake_progress"] == row["progress"]:
            if (
                self.net.clock() - row["wake_at"] >= WAKE_GRACE_SECONDS
                and row["status"] != "stalled"
            ):
                self._update(row, status="stalled", stall_reason=ACTIONABLE[row["progress_state"]])
            return
        sender = Actor(kind="agent", sub="Kory Source dispatcher", owner=row["authorized_owner"])
        session = self.net._get_session(row["session_id"])
        if session is None or not self._matches_session(row, session):
            self._update(row, status="stalled", stall_reason="Registered session unavailable")
            return
        try:
            self.net.send(
                sender,
                {
                    "to": row["session_id"],
                    "mode": "queue",
                    "message_id": f"ticket-{row['id']}-{row['progress']}",
                    "body": f"Ticket {row['ticket']}. {ACTIONABLE[row['progress_state']]}",
                },
            )
        except (Forbidden, NotFound, MessagingUnavailable):
            self._update(row, status="stalled", stall_reason="Recovery message unavailable")
        else:
            self._update(row, wake_progress=row["progress"], wake_at=self.net.clock())
