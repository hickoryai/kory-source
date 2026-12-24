"""Which workstation runs the next shared job: a review or a dispatched ticket.

Both paths ask :func:`choose`, so there is one rule for how much room a
workstation has. It reads the reserve and the last report that
``workstation_pool.py`` stores. The rules are described in
``docs/worker-pool.md``.

- A **dedicated** workstation is named by ``KORY_SOURCE_DEDICATED_WORKSTATIONS``.
  A worker that uses the shared review token and names no workstation is
  dedicated too, and has no reading. Every other workstation is personal.
- **Room** is a percentage: what is unused, less the reserve. A job started
  since the reading lowers it by ``BURST_POINTS``. No room means no new job.
- A personal workstation without a current reading is never chosen. A dedicated
  one is, but only after every workstation with known room.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from mira.registry import workstation_pool
from mira.registry.model import NotFound, RegistryError

if TYPE_CHECKING:
    from mira.registry.workstations import Workstations

logger = logging.getLogger(__name__)

# A workstation reads its accounts about once a minute.
READING_FRESH_SECONDS = 180.0
# How much one shared job lowers its workstation's room until the next reading.
BURST_POINTS = 5.0
# Job rows only matter until the next reading, and for breaking ties.
STARTS_KEPT_SECONDS = 24 * 3600.0
# Auto mode: no model is named, so the overall numbers decide.
AUTO = ""
# The shared review token with no workstation behind it.
UNNAMED = ""

_MODEL_NAMES = (
    "opus",
    "sonnet",
    "haiku",
    "fable",
    "sol",
    "astra",
    "terra",
    "luna",
    "grok",
)
_GITHUB_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_-]{0,98}[A-Za-z0-9])?")


@dataclass(frozen=True)
class Box:
    """One workstation as the pool sees it, at one moment."""

    id: str
    dedicated: bool
    reserve: float = 0
    # The last report, or None when there is none or it is old.
    report: dict | None = None
    read_at: float = 0
    # Shared jobs started since that reading, and when the last one started.
    started: int = 0
    last_job_at: float = 0
    connected: bool = False
    owner: str = ""
    owner_login: str = ""
    repositories: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Choice:
    box: Box
    # The model the box was chosen for. AUTO when no reading named one.
    model: str


def _names(text: str) -> set[str]:
    """The model names in ``text``, as whole words: ``claude-opus-5`` names opus."""
    words = set(re.findall(r"[a-z]+", text.lower()))
    return words.intersection(_MODEL_NAMES)


def _serves(model: str, wanted: str) -> bool:
    """Whether a reported model is ``wanted``: a family such as ``opus``, or one model."""
    model, wanted = (text.lower().rsplit("/", 1)[-1] for text in (model, wanted))
    return model == wanted or wanted in _names(model)


def _limits(scope: str | None, wanted: str) -> bool:
    """Whether a window with this scope limits ``wanted``.

    A scope that names only other models does not. One Source cannot read does,
    so an unknown limit is never ignored.
    """
    limited, names = _names(scope or ""), _names(wanted)
    return not limited or not names or bool(limited & names)


def _account_room(account: dict, wanted: str, reserve: float) -> float | None:
    """The room on one account, or None when it reports no limit for the model."""
    rooms = [
        100 - window["percent"] - max(reserve, account["reserve"][window["reserve_kind"]])
        for window in account["windows"]
        # A window with no reserve kind is a spend meter, not a plan limit.
        if window["reserve_kind"] and _limits(window["scope"], wanted)
    ]
    return min(rooms) if rooms else None


def room(box: Box, model: str = AUTO) -> float | None:
    """The box's room for ``model``, or None when its reading does not say.

    With no model, both overall numbers must be reported.
    """
    if box.report is None:
        return None
    if model == AUTO:
        overall = [box.report["overall"][key] for key in ("session", "week")]
        if None in overall:
            return None
        found = min(100 - bar["percent"] - box.reserve for bar in overall)
    else:
        serving = [
            _account_room(account, model, box.reserve)
            for account in box.report["accounts"]
            if account["signed_in"] and any(_serves(m, model) for m in account["models"])
        ]
        known = [value for value in serving if value is not None]
        if not known:
            # No account serves it: no room. One that reports no limit: unknown.
            return None if serving else 0
        found = max(known)
    return found - BURST_POINTS * box.started


def _could_get_room(box: Box, models: Sequence[str]) -> bool:
    """Whether the box can run one of ``models`` once its accounts have room.

    A box whose accounts serve none of them never will, however long a job waits.
    """
    if box.report is None:
        return box.dedicated
    if box.reserve >= 100:
        return False
    return any(
        account["signed_in"]
        and (
            not models
            or any(_serves(name, model) for name in account["models"] for model in models)
        )
        for account in box.report["accounts"]
    )


def choose(boxes: Iterable[Box], models: Sequence[str] = ()) -> Choice | None:
    """The box with the most room on the first model that any box has room for.

    ``models`` is the job's choices in order. Empty means auto mode. None means
    the job waits. A tie goes to a dedicated box, then to the box that got a
    shared job least recently.
    """
    boxes = list(boxes)
    wanted = tuple(models) or (AUTO,)
    for model in wanted:
        rooms = [(room(box, model), box) for box in boxes]
        open_ = [(value, box) for value, box in rooms if value is not None and value > 0]
        if open_:
            _, best = min(
                open_,
                key=lambda pair: (
                    -pair[0],
                    not pair[1].dedicated,
                    pair[1].last_job_at,
                    pair[1].id,
                ),
            )
            return Choice(best, model)
    unknown = [
        box for box in boxes if box.dedicated and any(room(box, model) is None for model in wanted)
    ]
    if not unknown:
        return None
    return Choice(min(unknown, key=lambda box: (box.last_job_at, box.id)), AUTO)


# ── reading the registry ────────────────────────────────────────────────


def _reading_time(report: dict, received_at: float) -> float:
    """When the numbers were read, on this server's clock at the latest.

    The workstation's own time counts, so an old reading that is sent again
    stays old. A clock that runs ahead cannot make a reading newer.
    """
    return min(float(report["read_at"]), received_at)


def load_boxes(service: Workstations, ids: Collection[str]) -> list[Box]:
    """The named boxes with their readings. An unknown id is left out."""
    now = service.clock()
    dedicated = workstation_pool.dedicated_workstations()
    members = service.net.members()
    logins = github_logins(service)
    boxes = []
    for workstation_id in sorted(set(ids)):
        if workstation_id == UNNAMED:
            boxes.append(Box(UNNAMED, dedicated=True))
            continue
        row = service._get(workstation_id)
        if row is None:
            continue
        owner = service._owner(row, members)
        reserve, raw, received_at = workstation_pool._saved(service, workstation_id)
        report = json.loads(raw) if raw else None
        read_at = _reading_time(report, received_at) if report else 0.0
        if now - read_at > READING_FRESH_SECONDS:
            report = None
        ((started, last_job_at),) = service.db.execute(
            "SELECT COALESCE(SUM(CASE WHEN started_at >= ? THEN 1 ELSE 0 END), 0), "
            "COALESCE(MAX(started_at), 0) FROM registry_pool_starts WHERE workstation_id = ?",
            (read_at, workstation_id),
        )
        is_dedicated = workstation_id in dedicated
        boxes.append(
            Box(
                id=workstation_id,
                dedicated=is_dedicated,
                reserve=0 if is_dedicated else reserve,
                report=report,
                read_at=read_at,
                started=int(started),
                last_job_at=float(last_job_at),
                connected=service._connected(row, now),
                owner=owner if owner in members else "",
                owner_login=logins.get(owner, "") if owner in members else "",
                repositories=frozenset(
                    entry["key"].lower()
                    for entry in json.loads(row["repositories_json"])
                    if entry["available"]
                ),
            )
        )
    return boxes


def record_start(service: Workstations, job: str, workstation_id: str) -> None:
    """Count one shared job against its box. A job that moved counts on the new box."""
    if workstation_id == UNNAMED:
        return
    now = service.clock()
    service.db.execute(
        "INSERT INTO registry_pool_starts (job, workstation_id, started_at) VALUES (?, ?, ?) "
        "ON CONFLICT (job) DO UPDATE SET workstation_id = excluded.workstation_id, "
        "started_at = excluded.started_at",
        (job, workstation_id, now),
    )
    service.db.execute(
        "DELETE FROM registry_pool_starts WHERE started_at < ?", (now - STARTS_KEPT_SECONDS,)
    )


# ── reviews ─────────────────────────────────────────────────────────────


def may_review(box: Box, repository: str, author: str) -> bool:
    """The rules a personal box must meet for one pull request, before and while
    it runs the review. Room is separate.

    Anything unknown refuses: the author, the owner, or the owner's login. A
    bot's pull request names no person, so its author is unknown.
    """
    if box.dedicated:
        return True
    author = author.strip().lower()
    return bool(
        repository.lower() in box.repositories
        and author
        and not author.endswith("[bot]")
        and box.owner
        and box.owner_login
        and box.owner_login.lower() != author
    )


class ReviewPool:
    """Decides which review calls one worker may claim.

    ``workstation_id`` is the box the worker proved it runs on, or ``UNNAMED``.
    Every method reads or writes the registry only, and must be called without
    an open review-store transaction.
    """

    def __init__(self, service: Workstations, workstation_id: str) -> None:
        self.service = service
        self.workstation_id = workstation_id
        self.personal = (
            workstation_id != UNNAMED
            and workstation_id not in workstation_pool.dedicated_workstations()
        )
        self._open: set[str] = set()
        self._boxes: dict[str, Box] = {}
        self._handbacks: dict[tuple[str, str], float] = {}

    @staticmethod
    def _job(request_id: str) -> str:
        return f"review:{request_id}"

    def load(
        self,
        open_workstations: Collection[str] = (),
        handbacks: Iterable[tuple[str, str, float]] = (),
    ) -> None:
        """Read the boxes that asked for review work a moment ago, and this one.

        ``handbacks`` are the review store's recent (review, workstation, time) rows.
        """
        self._open = set(open_workstations)
        self._boxes = {
            box.id: box for box in load_boxes(self.service, {*self._open, self.workstation_id})
        }
        self._handbacks = {(review, box): float(at) for review, box, at in handbacks}

    def may_continue(self, repository: str, author: str) -> bool:
        """Whether this box may still run a review it already has."""
        box = self._boxes.get(self.workstation_id)
        return box is not None and may_review(box, repository, author)

    def place(
        self, request_id: str, repository: str, author: str, models: Sequence[str]
    ) -> Choice | None:
        """The box for a review that no live worker has. None when it must wait."""
        return choose(
            (
                box
                for box in self._allowed(repository, author)
                if not self._skipped(request_id, box)
            ),
            models,
        )

    def _allowed(self, repository: str, author: str) -> list[Box]:
        """The boxes asking for reviews that may run this one. Room is separate."""
        return [
            box
            for box in self._boxes.values()
            if box.id in self._open
            and (box.dedicated or box.connected)
            and may_review(box, repository, author)
        ]

    def _skipped(self, request_id: str, box: Box) -> bool:
        """Whether the box handed this review back and has no newer reading.

        One that sends no readings is skipped as long as a reading would last.
        """
        at = self._handbacks.get((request_id, box.id))
        return at is not None and at >= self._skip_floor(box)

    def _skip_floor(self, box: Box | None) -> float:
        return max(box.read_at if box else 0, self.service.clock() - READING_FRESH_SECONDS)

    def skip_since(self) -> float:
        """This box does not get a review it handed back at this time or later."""
        return self._skip_floor(self._boxes.get(self.workstation_id))

    def waits_for_room(self, repository: str, author: str, models: Sequence[str]) -> bool:
        """Whether room is all that is missing for a review nobody can take now.

        Only a dedicated box that takes new reviews says so. A personal box's
        poll does not show that the dedicated pool is up. Some box that may run
        the review must serve one of its models.
        """
        box = self._boxes.get(self.workstation_id)
        if box is None or not box.dedicated or box.id not in self._open:
            return False
        return any(_could_get_room(other, models) for other in self._allowed(repository, author))

    def chosen_model(self, models: Sequence[str]) -> str:
        """The first choice this box has room for now, for a review it already has."""
        box = self._boxes.get(self.workstation_id)
        choice = choose([box], models) if box else None
        return choice.model if choice else AUTO

    def started(self, request_id: str) -> None:
        """Count a review that this box just took. Never fails the claim."""
        if self.workstation_id == UNNAMED:
            return
        try:
            with self.service.net._locked():
                record_start(self.service, self._job(request_id), self.workstation_id)
        except Exception:
            logger.warning("could not count a review for the worker pool", exc_info=True)

    def terms(self, model: str) -> dict[str, Any]:
        """What the box must obey while it runs the review."""
        box = self._boxes.get(self.workstation_id)
        if box is None:
            if self.personal:
                raise NotFound("unknown workstation")
            # The registry could not be read. A dedicated box has no reserve.
            box = Box(self.workstation_id, dedicated=True)
        terms: dict[str, Any] = {
            "workstation_id": box.id,
            "dedicated": box.dedicated,
            "reserve_percent": box.reserve,
            "model": model or None,
        }
        if not box.dedicated:
            terms["paid_usage"] = False
        return terms


# ── GitHub logins ───────────────────────────────────────────────────────


def github_logins(service: Workstations) -> dict[str, str]:
    return dict(service.db.execute("SELECT person, github_login FROM registry_github_logins"))


def set_github_login(service: Workstations, person: str, login: str, *, by: str) -> dict:
    """Save or clear the GitHub login of one dashboard account."""
    login = login.strip().removeprefix("@")
    if login and not _GITHUB_LOGIN.fullmatch(login):
        raise RegistryError("not a GitHub login")
    with service.net._locked():
        # A login left by a removed account can still be cleared.
        known = person in service.net.members()
        if not known and (login or person not in github_logins(service)):
            raise NotFound("unknown dashboard account")
        if login:
            service.db.execute(
                "INSERT INTO registry_github_logins (person, github_login, set_by, set_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (person) DO UPDATE SET "
                "github_login = excluded.github_login, set_by = excluded.set_by, "
                "set_at = excluded.set_at",
                (person, login, by, service.clock()),
            )
        else:
            service.db.execute("DELETE FROM registry_github_logins WHERE person = ?", (person,))
    return {"person": person, "github_login": login or None}
