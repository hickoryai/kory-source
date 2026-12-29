"""Agent discovery and messaging.

A live session registry, an addressed inbox, and the recipient policy, shared
by the MCP tools (``mcp.py``), the receive stream (``agent_stream.py``) and the
dashboard (``agents_api.py``).

Identity always comes from the verified caller, never from a request body:

- A session's ``owner`` is the person the token's issuer vouches for: the
  token's ``owner`` claim, or else a human token's ``sub``. An agent token
  without ``owner`` registers an unowned session, the rare fallback. Only the
  organization override, or the same agent ``sub``, can reach it.
- A sender is judged as its person (the same rule), so an agent speaks with
  its owner's permissions and never more. Its own identity (kind, ``sub``,
  model, session) travels with every message it sends.
- A dashboard username, a human token ``sub`` and an ``owner`` claim are the
  same identity (see ``FORK.md``). A claim resolves to the dashboard account
  with exactly that username, else to the one account it matches ignoring
  case (an issuer may sign an email in another case than Google sign-in
  stored), else it is kept as given. Stored keys are always exact.

Session binding: registering returns a ``lease``. Renew, close, receive and
acknowledge need the registering token's ``sub`` and the current lease.
Registering the same address again keeps the row, raises ``epoch`` and issues
a new lease, so every older connection is fenced. A token whose ``session``
claim is set can only register, and act for, that one address.

Recipient policy, one rule for MCP and dashboard sends, checked in this order:
the organization override; the recipient's owner themselves; an explicit
grant from the owner; the owner's "all team members" setting, for a sender who
is a dashboard member. For that last rule only, a verified workstation counts as
a team member, as sender and as recipient, though its owner has no dashboard
account. The override never edits a person's saved choices.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from mira.registry import busy
from mira.registry.model import Actor, Forbidden, NotFound, RegistryError

logger = logging.getLogger(__name__)

# A session that is neither renewed nor streaming for this long leaves the list.
SESSION_TTL_SECONDS = 90.0
RENEW_INTERVAL_SECONDS = 30.0
# A message the recipient's router has not acknowledged by then expires.
MESSAGE_TTL_SECONDS = 24 * 3600.0
MAX_BODY = 20_000
MAX_FIELD = 300
# A person who never saved preferences lets every team member reach their agents.
DEFAULT_ALLOW_TEAM = True
MODES = ("queue", "interrupt")
OUTCOMES = ("accepted", "rejected")
FINAL_STATUSES = ("accepted", "rejected", "expired")
# Storage bounds. A recipient's queue and a sender's unacknowledged messages are
# capped, one delivery returns at most a batch, and ended sessions and finished
# messages are deleted once they are older than the retention window.
MAX_QUEUED_PER_RECIPIENT = 1000
MAX_QUEUED_PER_SENDER = 500
DELIVERY_BATCH = 50
RETENTION_SECONDS = 7 * 24 * 3600.0
PRUNE_INTERVAL_SECONDS = 600.0
# How often each process's background job runs ``expire_stale``.
CLEANUP_INTERVAL_SECONDS = 10.0
# The same job closes the renewals' own connection once unused for this long, so
# an instance that gets no renewals holds no extra database connection.
RENEWALS_IDLE_SECONDS = 10.0
# An ordinary caller-chosen address stays bound to its principal for
# good, so a saved destination never reaches someone else. An address the
# server issued is recorded as such and normally deleted this long after its session
# ended. Only Source allocates addresses under GENERATED_PREFIX. Random
# addresses cannot be recreated after deletion. A verified workstation address
# can be recreated only by a token with the same signed binding.
GENERATED_PREFIX = "s-"
_WORKSTATION_ADDRESS_PREFIX = f"{GENERATED_PREFIX}workstation-"
ADDRESS_RESERVATION_SECONDS = 90 * 24 * 3600.0
MAX_ADDRESSES_PER_PRINCIPAL = 10_000
FREE_ADDRESS_TARGET = 100
# A caller at that limit who asks for a new issued address still gets listed:
# the session registers without a mailbox, under LISTED_PREFIX (inside the
# reserved namespace; never a hexadecimal issued address). It renews, streams,
# closes and groups by workstation like any session, but nobody can message it.
# Listed-only rows do not count toward the address limit, reserve nothing and
# are deleted RETENTION_SECONDS after they end. A principal holds at most
# MAX_LISTED_PER_PRINCIPAL of them; the oldest ended ones make room first.
LISTED_PREFIX = f"{GENERATED_PREFIX}listed-"
MAX_LISTED_PER_PRINCIPAL = 1000
MESSAGING_UNAVAILABLE = (
    "this session is listed but cannot receive messages: its owner's account has no free address"
)
# Serializes every agent-network write across service instances (PostgreSQL
# advisory lock, MySQL named lock); SQLite writers already serialize.
LOCK_KEY = 1530_9001
# How long a registration or another write here keeps trying for a held lock.
WRITE_SECONDS = 5.0
# The longest statement on the streams' own connection.
STREAM_STATEMENT_SECONDS = 5.0
METADATA_FIELDS = (
    "task",
    "repo",
    "workstation",
    "ticket",
    "pr",
    "client",
    "parent_session",
    "roadmap_item",
)
_ADDRESS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
_WORKSTATION_PRINCIPAL = "verified-workstation"
_WORKSTATION_LINK_FIELDS = {"workstation_association", "launch_request"}
_ORG_ROW = 1

_SESSION_COLUMNS = (
    "id",
    "principal",
    "principal_key",
    "sub",
    "actor_kind",
    "owner",
    "model",
    "client",
    "workstation",
    "repo",
    "repo_platform",
    "task",
    "ticket",
    "pr",
    "parent_session",
    "status",
    "epoch",
    "lease_sha256",
    "created_at",
    "registered_at",
    "renewed_at",
    "expires_at",
    "ended_at",
    "server_issued",
    "workstation_id",
    "launch_request",
    "listed_only",
    "moved_to",
    "roadmap_item",
)
_MESSAGE_COLUMNS = (
    "id",
    "client_message_id",
    "recipient_session",
    "recipient_owner",
    "sender_principal",
    "sender_key",
    "sender_kind",
    "sender_sub",
    "sender_owner",
    "sender_model",
    "sender_session",
    "sender_client",
    "mode",
    "body",
    "status",
    "status_reason",
    "attempts",
    "created_at",
    "last_delivered_at",
    "acked_at",
    "expires_at",
)
_S = ", ".join(_SESSION_COLUMNS)
_M = ", ".join(_MESSAGE_COLUMNS)
_UNREFERENCED_ADDRESS = (
    "id NOT IN (SELECT recipient_session FROM registry_agent_messages) "
    "AND id NOT IN (SELECT sender_session FROM registry_agent_messages)"
)


class SessionFenced(Forbidden):
    """The lease is not the session's current one: a newer registration replaced it."""


class SessionEnded(NotFound):
    """The session is closed or expired. Register the same address again."""


class MessagingUnavailable(RegistryError):
    """The recipient is listed without a mailbox: nobody can message it."""


def is_listed_only(address: str) -> bool:
    """True for an address in the listed-only namespace (no mailbox)."""
    return address.casefold().startswith(LISTED_PREFIX.casefold())


def resolve_person(value: str, accounts: Iterable[str]) -> str:
    """The dashboard account a person claim names, or the claim as given.

    An exact username wins. Otherwise the one account equal to the claim
    ignoring case: an issuer may sign an email in another case than sign-in
    stored it. Two accounts that differ only by case are never folded
    together; such a claim stays as given and matches neither.
    """
    value = (value or "").strip()
    if not value:
        return ""
    accounts = set(accounts)
    if value in accounts:
        return value
    folded = value.casefold()
    matches = [a for a in accounts if a.casefold() == folded]
    return matches[0] if len(matches) == 1 else value


def person_of(actor: Actor, accounts: Iterable[str] = ()) -> str:
    """The person a caller acts for, resolved against ``accounts``.

    The token's ``owner`` claim when its issuer named one, for either kind: a
    gateway signs its own user id as ``sub`` and the person's sign-in identity
    as ``owner``. Otherwise a human's ``sub`` (a dashboard username, or a
    standalone human token). An agent token without ``owner`` has no person.
    """
    if actor.verified_workstation:
        return actor.owner  # The gateway already supplied the canonical owner.
    return resolve_person(actor.owner or (actor.sub if actor.is_human else ""), accounts)


def _principal_kind(actor: Actor) -> str:
    return _WORKSTATION_PRINCIPAL if actor.verified_workstation else actor.kind


def _is_workstation_principal(principal: str) -> bool:
    return bool(principal) and json.loads(principal)[0] == _WORKSTATION_PRINCIPAL


def session_principal(actor: Actor) -> str:
    """Who holds a session address: the token's kind, ``sub`` and ``owner`` as signed.

    Stable while dashboard accounts change. Verified workstations use a separate
    kind in the principal key while remaining agents in the session and wire data.
    """
    return json.dumps([_principal_kind(actor), actor.sub, actor.owner], separators=(",", ":"))


def sender_principal(actor: Actor) -> str:
    """Whose sent messages these are: the session principal plus a pinned ``session``."""
    return json.dumps(
        [_principal_kind(actor), actor.sub, actor.owner, actor.session], separators=(",", ":")
    )


def claimed_owner(row: dict, accounts: Iterable[str] = ()) -> str:
    """The person a session's registering token named.

    Read from the stored principal, so the owner follows dashboard accounts
    as they change. A verified workstation uses its canonical owner as signed.
    """
    principal = row.get("principal")
    if not principal:
        return resolve_person(row.get("owner") or "", accounts)
    kind, sub, owner = json.loads(principal)
    if kind == _WORKSTATION_PRINCIPAL:
        return owner
    return resolve_person(owner or (sub if kind == "human" else ""), accounts)


def machine_registration(row: dict) -> str:
    """The principal an ordinary agent with a verified machine's subject and owner has.

    ``""`` for a session that no verified machine registered.
    """
    if not _is_workstation_principal(row["principal"]):
        return ""
    _, machine, owner = json.loads(row["principal"])
    return session_principal(Actor("agent", machine, owner=owner))


def principal_key(principal: str) -> str:
    """A fixed-size index key for a principal. Queries also compare the principal itself."""
    return hashlib.sha256(principal.encode("utf-8")).hexdigest()


def workstation_session_address(actor: Actor) -> str:
    """The reserved Source address for a verified machine, owner and session binding."""
    return _WORKSTATION_ADDRESS_PREFIX + principal_key(sender_principal(actor))


def lease_digest(lease: str) -> str:
    return hashlib.sha256(lease.encode("utf-8")).hexdigest()


def _dashboard_members() -> set[str]:
    """Usernames of this instance's dashboard accounts: the organization's people."""
    try:
        from mira.dashboard.api import _app_db
    except Exception:  # pragma: no cover - dashboard not importable
        return set()
    if _app_db is None:
        return set()
    return {u.username for u in _app_db.list_users()}


class Notifier:
    """Wakes this process's receive streams when a message is queued for them.

    Other instances sharing the database find the message on their next poll.
    Safe to call from any thread.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._waiters: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}

    def subscribe(self, session_id: str) -> tuple[asyncio.AbstractEventLoop, asyncio.Event]:
        entry = (asyncio.get_running_loop(), asyncio.Event())
        with self._lock:
            self._waiters.setdefault(session_id, set()).add(entry)
        return entry

    def unsubscribe(
        self, session_id: str, entry: tuple[asyncio.AbstractEventLoop, asyncio.Event]
    ) -> None:
        with self._lock:
            waiters = self._waiters.get(session_id)
            if waiters is not None:
                waiters.discard(entry)
                if not waiters:
                    del self._waiters[session_id]

    def notify(self, session_id: str) -> None:
        with self._lock:
            waiters = list(self._waiters.get(session_id, ()))
        for loop, event in waiters:
            with contextlib.suppress(RuntimeError):  # loop already closed
                loop.call_soon_threadsafe(event.set)


NOTIFIER = Notifier()


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str  # organization | owner | same_agent | grant | team | denied


def _text(args: dict, name: str, limit: int = MAX_FIELD) -> str:
    value = args.get(name)
    if value is None:
        return ""
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        raise RegistryError(f"{name} must be a string")
    value = value.strip()
    if len(value) > limit:
        raise RegistryError(f"{name} is longer than {limit} characters")
    return value


def _address(value: Any, name: str = "session_id") -> str:
    if not isinstance(value, str) or not _ADDRESS.match(value.strip()):
        raise RegistryError(
            f"{name} must be 1-200 characters of letters, digits, '.', '_', ':' or '-'"
        )
    return value.strip()


class AgentNetwork:
    def __init__(
        self,
        db: Any,
        *,
        clock: Callable[[], float] = time.time,
        members: Callable[[], set[str]] = _dashboard_members,
        notifier: Notifier = NOTIFIER,
    ) -> None:
        self.db = db
        self.clock = clock
        self.members = members
        self.notifier = notifier
        self._pruned_at = 0.0
        self._workstations: Any = None
        # Set by the clean-up job once it has finished a pass here. Until then,
        # and wherever the job does not run, every renewal cleans up itself.
        self.cleanup_job_running = False
        self._own_renewals: AgentNetwork | None = None
        self._own_renewals_lock = threading.Lock()
        self._own_renewals_used = 0.0
        self._own_streams: AgentNetwork | None = None
        self._own_streams_lock = threading.Lock()
        # Until then no poll asks for the write lock again: one poll just failed to get it.
        self._polls_blocked_until = 0.0

    @property
    def workstations(self) -> Any:
        """The workstation directory over the same database and write lock."""
        if self._workstations is None:
            from mira.registry.workstations import Workstations

            self._workstations = Workstations(self)
        return self._workstations

    @contextlib.contextmanager
    def _locked(self):
        """A transaction holding the agent-network write lock.

        Every check that a write depends on (a lease, liveness, a message's
        status, a missing settings row) runs inside it, so another instance
        cannot change that state between the check and the write. A nested
        call joins the outer transaction and its lock.
        """
        with self.db.transaction_holding(
            "SELECT pg_advisory_xact_lock(?)",
            (LOCK_KEY,),
            nested=False,
            seconds=WRITE_SECONDS,
        ):
            yield

    # ── rows ──────────────────────────────────────────────────────────

    @staticmethod
    def _session_row(row: tuple) -> dict:
        return dict(zip(_SESSION_COLUMNS, row, strict=True))

    @staticmethod
    def _message_row(row: tuple) -> dict:
        return dict(zip(_MESSAGE_COLUMNS, row, strict=True))

    @staticmethod
    def public_session(row: dict) -> dict:
        """A session as anyone in the organization may see it. Never the lease or principal."""
        return {
            "id": row["id"],
            "owner": row["owner"],
            "owner_known": bool(row["owner"]),
            "agent": row["sub"],
            "actor_kind": row["actor_kind"],
            "model": row["model"],
            "client": row["client"],
            "workstation": row["workstation"],
            # The registered workstation this session proved it runs on ("" when
            # it sent no association: it is then listed under the name it reports).
            # The directory fills it for a recovered machine (`_with_workstation`).
            "workstation_id": row["workstation_id"],
            "launch_request": row["launch_request"],
            "repo": row["repo"],
            "repo_platform": row["repo_platform"],
            "task": row["task"],
            "ticket": row["ticket"],
            "pr": row["pr"],
            "roadmap_item": row["roadmap_item"],
            "parent_session": row["parent_session"],
            "status": row["status"],
            "epoch": int(row["epoch"]),
            "registered_at": row["registered_at"],
            "renewed_at": row["renewed_at"],
            "expires_at": row["expires_at"],
        }

    @staticmethod
    def messaging(row: dict, allowed: bool = True) -> dict:
        """Whether a viewer may learn that a session has no mailbox.

        Only a viewer the recipient policy lets message the session learns
        it; to anyone else it is ``not_permitted``, which ``can_message``
        already says, so the owner's account state is never revealed.
        """
        if not allowed:
            return {"messaging": "not_permitted", "messaging_reason": ""}
        if int(row.get("listed_only") or 0):
            return {"messaging": "unavailable", "messaging_reason": MESSAGING_UNAVAILABLE}
        return {"messaging": "available", "messaging_reason": ""}

    @staticmethod
    def public_message(row: dict) -> dict:
        sender = {
            "kind": row["sender_kind"],
            "sub": row["sender_sub"],
            "owner": row["sender_owner"],
            "model": row["sender_model"],
            "session": row["sender_session"],
            "client": row["sender_client"],
        }
        if _is_workstation_principal(row["sender_principal"]):
            sender["verified_workstation"] = True
        return {
            "id": row["id"],
            "client_message_id": row["client_message_id"],
            "to": row["recipient_session"],
            "mode": row["mode"],
            "body": row["body"],
            "status": row["status"],
            "status_reason": row["status_reason"],
            "sender": sender,
            "attempts": int(row["attempts"]),
            "created_at": row["created_at"],
            "last_delivered_at": row["last_delivered_at"],
            "acked_at": row["acked_at"],
            "expires_at": row["expires_at"],
        }

    def _get_session(self, session_id: str) -> dict | None:
        rows = self.db.execute(
            f"SELECT {_S} FROM registry_agent_sessions WHERE id = ?", (session_id,)
        )
        return self._session_row(rows[0]) if rows else None

    def _get_message(self, message_id: str) -> dict | None:
        rows = self.db.execute(
            f"SELECT {_M} FROM registry_agent_messages WHERE id = ?", (message_id,)
        )
        return self._message_row(rows[0]) if rows else None

    # ── housekeeping ──────────────────────────────────────────────────

    def expire_stale(self, *, registering: str | None = None) -> None:
        """End sessions past their renewal deadline and expire undeliverable messages."""
        self.workstations.expire_stale()
        now = self.clock()
        with self._locked():
            self.db.execute(
                "UPDATE registry_agent_sessions SET status = 'expired', ended_at = ? "
                "WHERE status = 'live' AND expires_at <= ?",
                (now, now),
            )
            self.db.execute(
                "UPDATE registry_agent_messages SET status = 'expired', "
                "status_reason = 'not acknowledged before it expired' "
                "WHERE status = 'queued' AND expires_at <= ?",
                (now,),
            )
            self.db.execute(
                "UPDATE registry_agent_messages SET status = 'expired', "
                "status_reason = 'the recipient session ended' "
                "WHERE status = 'queued' AND recipient_session IN "
                "(SELECT id FROM registry_agent_sessions WHERE status <> 'live')",
            )
            if now - self._pruned_at >= PRUNE_INTERVAL_SECONDS:
                self._pruned_at = now
                cutoff = now - RETENTION_SECONDS
                # A verified workstation's listed-only address can later gain a
                # mailbox at the same address. Keep it while messages reference it.
                self.db.execute(
                    "DELETE FROM registry_agent_sessions WHERE listed_only = 1 "
                    "AND status <> 'live' AND ended_at > 0 AND ended_at < ? "
                    f"AND (id NOT LIKE ? OR ({_UNREFERENCED_ADDRESS}))",
                    (cutoff, f"{_WORKSTATION_ADDRESS_PREFIX}%"),
                )
                self.db.execute(
                    "DELETE FROM registry_agent_messages WHERE status <> 'queued' "
                    "AND created_at < ?",
                    (cutoff,),
                )
                # An ended session's details are cleared, but its row stays: it
                # binds the address to its principal, so nobody else can take
                # over an address that senders may still have saved.
                self.db.execute(
                    "UPDATE registry_agent_sessions SET model = '', client = '', "
                    "workstation = '', repo = '', task = '', ticket = '', pr = '', "
                    "roadmap_item = '', parent_session = '', lease_sha256 = '', workstation_id = '', "
                    "launch_request = '' WHERE status <> 'live' "
                    "AND ended_at > 0 AND ended_at < ? "
                    "AND (model <> '' OR client <> '' OR workstation <> '' OR repo <> '' "
                    "OR task <> '' OR ticket <> '' OR pr <> '' OR parent_session <> '' OR roadmap_item <> '' "
                    "OR lease_sha256 <> '' OR workstation_id <> '' OR launch_request <> '')",
                    (cutoff,),
                )
                self.db.execute(
                    "DELETE FROM registry_agent_sessions WHERE status <> 'live' "
                    "AND server_issued = 1 AND ended_at > 0 AND ended_at < ? "
                    f"AND {_UNREFERENCED_ADDRESS}",
                    (now - ADDRESS_RESERVATION_SECONDS,),
                )

                # Registration handles its own principal after resolving any
                # reconnect, so the address being resumed survives this sweep.
                for principal, held in self.db.execute(
                    "SELECT principal, COUNT(*) FROM registry_agent_sessions "
                    "WHERE listed_only = 0 GROUP BY principal_key, principal "
                    "HAVING COUNT(*) > ?",
                    (MAX_ADDRESSES_PER_PRINCIPAL - FREE_ADDRESS_TARGET,),
                ):
                    if principal != registering:
                        self._restore_capacity(principal, int(held))

    def _restore_capacity(self, principal: str, held: int, *, incoming: int = 0) -> int:
        """Under the network lock, return the remaining count after early pruning."""
        shortfall = held + incoming + FREE_ADDRESS_TARGET - MAX_ADDRESSES_PER_PRINCIPAL
        if shortfall <= 0 or not FREE_ADDRESS_TARGET:
            return held
        ended = self.db.execute(
            "SELECT id FROM registry_agent_sessions WHERE principal_key = ? "
            "AND principal = ? AND listed_only = 0 AND server_issued = 1 "
            "AND status <> 'live' AND ended_at > 0 "
            f"AND {_UNREFERENCED_ADDRESS} "
            "ORDER BY ended_at, id LIMIT ?",
            (principal_key(principal), principal, shortfall),
        )
        if ended:
            marks = ", ".join("?" * len(ended))
            self.db.execute(
                f"DELETE FROM registry_agent_sessions WHERE id IN ({marks})",
                tuple(row[0] for row in ended),
            )
        return held - len(ended)

    # ── sessions ──────────────────────────────────────────────────────

    def _claimed_address(self, actor: Actor, requested: Any) -> str:
        """The address this caller may use. A token ``session`` claim pins it."""
        if actor.session:
            claimed = _address(actor.session, "token session")
            if requested not in (None, "") and _address(requested) != claimed:
                raise Forbidden("this token may only act for its own session")
            return claimed
        if requested in (None, ""):
            return f"{GENERATED_PREFIX}{uuid.uuid4().hex}"
        return _address(requested)

    @busy.retried(WRITE_SECONDS)
    def register(self, actor: Actor, args: dict) -> dict:
        """Register or re-register a session. Returns its address and a new lease.

        Re-registering an address the same principal already holds (after a
        restart, a reconnect, or expiry) keeps one row and fences the old lease.
        """
        requested = args.get("session_id")
        address = self._claimed_address(actor, requested)
        # Source issues random addresses and derives verified workstation
        # addresses at authentication. Only Source-issued mailboxes are prunable.
        issued = actor.verified_workstation or (not actor.session and requested in (None, ""))
        meta = {name: _text(args, name) for name in METADATA_FIELDS}
        if meta["parent_session"]:
            meta["parent_session"] = _address(meta["parent_session"], "parent_session")
        meta["client"] = meta["client"] or actor.client
        owner = self.person(actor)
        principal = session_principal(actor)
        self.expire_stale(registering=principal)
        lease = secrets.token_urlsafe(32)
        from mira.registry.repository_scope import bind_endpoint, ownership_transaction

        with self._locked(), ownership_transaction(self.db):
            now = self.clock()
            expires = now + SESSION_TTL_SECONDS
            row = self._get_session(address)
            moved_from = None
            if row is not None and row["moved_to"] and actor.session:
                # A token pinned to this session cannot act for the address it
                # moved to: refused before following it or touching any lease.
                raise Forbidden("this token may only act for its own session")
            if row is not None and row["moved_to"] and row["principal"] == principal:
                # A retry with an address that already moved (its answer may
                # have been lost): register where it moved, never a second one.
                moved_from = row
                row = self._successor(row, principal)
                if row is None:
                    address, issued = self._new_address(), True
                else:
                    address = row["id"]
            if row is None and not actor.session and not issued and is_listed_only(address):
                # A listed-only address reserves nothing and may have been
                # deleted: the session registers again under a new address.
                address, issued = self._new_address(), True
            can_upgrade = (
                row is not None
                and int(row["listed_only"])
                and not row["moved_to"]
                and row["principal"] == principal
                and (not actor.session or actor.verified_workstation)
            )
            # Include the prospective mailbox so crossing the threshold and
            # making room at the hard limit both need just one ordered prune.
            allocating = row is None or can_upgrade
            held = self._held(principal)
            if allocating:
                held = self._restore_capacity(principal, held, incoming=1)
            upgraded = None
            listed = bool(row and int(row["listed_only"]))
            if can_upgrade and held < MAX_ADDRESSES_PER_PRINCIPAL:
                listed = False
                if not actor.verified_workstation:
                    # The ordinary listed-only address moves, and its start follows it.
                    upgraded, row = row, None
                    address, issued = self._new_address(), True
            if row is None and issued and held >= MAX_ADDRESSES_PER_PRINCIPAL:
                listed = True
                if not actor.verified_workstation:
                    address = f"{LISTED_PREFIX}{uuid.uuid4().hex}"
                self._make_listed_room(principal)
            # Every address this registration replaces: its start request
            # follows, and a retry with it lands here.
            replaced = [r["id"] for r in (moved_from, upgraded) if r is not None]
            for old in replaced:
                if old != address:
                    self.workstations.rebind_launch(old, address)
            # Optional: a token the session's workstation got on its own stream,
            # and the start request that launched the session. Neither is ever
            # trusted as given; a session without them registers as before.
            workstation_id = self.workstations.verified_workstation(
                args.get("workstation_association")
            )
            launch = self.workstations.verified_launch(
                args.get("launch_request"), workstation_id, address
            )
            platform = bind_endpoint(
                meta["repo"],
                _text(args, "repo_platform")
                or (row["repo_platform"] if row and row["repo"] == meta["repo"] else ""),
            )
            if (
                row is None
                and not issued
                and address.casefold().startswith(GENERATED_PREFIX.casefold())
            ):
                raise RegistryError(
                    f"addresses starting with {GENERATED_PREFIX!r} are issued by the server; "
                    "omit session_id for a new one"
                )
            if row is None:
                if not listed and held >= MAX_ADDRESSES_PER_PRINCIPAL:
                    raise RegistryError(
                        "this caller holds too many session addresses; "
                        "register an address it already holds"
                    )
                self.db.execute(
                    f"INSERT INTO registry_agent_sessions ({_S}) "
                    f"VALUES ({', '.join('?' * len(_SESSION_COLUMNS))})",
                    (
                        address,
                        principal,
                        principal_key(principal),
                        actor.sub,
                        actor.kind,
                        owner,
                        actor.model,
                        meta["client"],
                        meta["workstation"],
                        meta["repo"],
                        platform,
                        meta["task"],
                        meta["ticket"],
                        meta["pr"],
                        meta["parent_session"],
                        "live",
                        1,
                        lease_digest(lease),
                        now,
                        now,
                        now,
                        expires,
                        0.0,
                        1 if issued else 0,
                        workstation_id,
                        launch,
                        1 if listed else 0,
                        "",
                        meta["roadmap_item"],
                    ),
                )
                epoch = 1
            else:
                if row["principal"] != principal:
                    raise Forbidden("that session address is held by another caller")
                epoch = int(row["epoch"]) + 1
                self.db.execute(
                    "UPDATE registry_agent_sessions SET owner = ?, model = ?, client = ?, "
                    "workstation = ?, repo = ?, repo_platform = ?, task = ?, ticket = ?, pr = ?, "
                    "parent_session = ?, status = 'live', epoch = ?, lease_sha256 = ?, "
                    "registered_at = ?, renewed_at = ?, expires_at = ?, ended_at = 0, "
                    "workstation_id = ?, launch_request = ?, listed_only = ?, roadmap_item = ? "
                    "WHERE id = ?",
                    (
                        owner,
                        actor.model,
                        meta["client"],
                        meta["workstation"],
                        meta["repo"],
                        platform,
                        meta["task"],
                        meta["ticket"],
                        meta["pr"],
                        meta["parent_session"],
                        epoch,
                        lease_digest(lease),
                        now,
                        now,
                        expires,
                        workstation_id,
                        launch,
                        int(listed),
                        meta["roadmap_item"],
                        address,
                    ),
                )
            if launch:
                self.workstations.bind_launch(launch, address)
            for old in replaced:
                if old == address:
                    continue
                self.db.execute(
                    "UPDATE registry_agent_sessions SET status = 'closed', "
                    "ended_at = CASE WHEN status = 'live' THEN ? ELSE ended_at END, "
                    "moved_to = ? WHERE id = ?",
                    (now, address, old),
                )
            if not allocating:
                self._restore_capacity(principal, held)
        self._note_roadmap_item(meta)
        # A connection holding the old lease must notice at once.
        self.notifier.notify(address)
        for old in replaced:
            self.notifier.notify(old)
        if not listed:
            from mira.registry import decision_notices

            decision_notices.tell_session(self, actor, address)
        return {
            "session_id": address,
            "lease": lease,
            "epoch": epoch,
            "expires_at": expires,
            "renew_within_seconds": RENEW_INTERVAL_SECONDS,
            "session_ttl_seconds": SESSION_TTL_SECONDS,
            "workstation_id": workstation_id,
            "launch_request": launch,
            **self.messaging({"listed_only": listed}),
            # The address the caller asked for, when this answer is another one.
            "moved_from": (moved_from or upgraded or {"id": ""})["id"],
        }

    def _note_roadmap_item(self, meta: dict) -> None:
        """Link what a session that names a roadmap item reports. Never fails the session."""
        if not meta.get("roadmap_item"):
            return
        from mira.registry import roadmap_signals

        try:
            roadmap_signals.note_session(
                self.db,
                self.clock(),
                item=meta["roadmap_item"],
                ticket=meta.get("ticket") or "",
                repo=meta.get("repo") or "",
                pr=meta.get("pr") or "",
            )
        except Exception as exc:
            logger.warning("Roadmap could not link a session: %s", type(exc).__name__)

    def _successor(self, row: dict, principal: str) -> dict | None:
        """Where a moved address ended up, following each move; None if it is gone."""
        seen = {row["id"]}
        while row["moved_to"]:
            nxt = self._get_session(row["moved_to"])
            if nxt is None or nxt["principal"] != principal or nxt["id"] in seen:
                return None
            seen.add(nxt["id"])
            row = nxt
        return row

    @staticmethod
    def _new_address() -> str:
        return f"{GENERATED_PREFIX}{uuid.uuid4().hex}"

    def _held(self, principal: str) -> int:
        """Addresses this principal holds toward the limit (listed-only ones excluded)."""
        return int(
            self.db.execute(
                "SELECT COUNT(*) FROM registry_agent_sessions "
                "WHERE principal_key = ? AND principal = ? AND listed_only = 0",
                (principal_key(principal), principal),
            )[0][0]
        )

    def _make_listed_room(self, principal: str) -> None:
        """Room for one more listed-only session: delete the oldest ended ones first."""
        key = principal_key(principal)
        held = int(
            self.db.execute(
                "SELECT COUNT(*) FROM registry_agent_sessions "
                "WHERE principal_key = ? AND principal = ? AND listed_only = 1",
                (key, principal),
            )[0][0]
        )
        excess = held - MAX_LISTED_PER_PRINCIPAL + 1
        if excess <= 0:
            return
        references = f"AND {_UNREFERENCED_ADDRESS} " if _is_workstation_principal(principal) else ""
        ended = [
            str(r[0])
            for r in self.db.execute(
                "SELECT id FROM registry_agent_sessions WHERE principal_key = ? "
                "AND principal = ? AND listed_only = 1 AND status <> 'live' "
                f"{references}ORDER BY ended_at, id LIMIT ?",
                (key, principal, excess),
            )
        ]
        if len(ended) < excess:
            raise RegistryError(
                "this caller holds too many session addresses and too many live sessions "
                "without one; close a session or register an address it already holds"
            )
        marks = ", ".join("?" * len(ended))
        self.db.execute(f"DELETE FROM registry_agent_sessions WHERE id IN ({marks})", tuple(ended))

    def bound(self, actor: Actor, session_id: Any, lease: Any) -> dict:
        """The session, if this caller holds its current lease and it is live.

        Raises ``NotFound`` for an address the caller does not hold (same words
        whether or not it exists), ``SessionFenced`` for a replaced lease and
        ``SessionEnded`` for a closed or expired session.
        """
        address = _address(session_id)
        if actor.session and actor.session != address:
            raise Forbidden("this token may only act for its own session")
        if not isinstance(lease, str) or not lease:
            raise RegistryError("lease is required")
        row = self._get_session(address)
        if row is None and (actor.verified_workstation or is_listed_only(address)):
            raise SessionEnded("this session ended; register again")
        if row is None or row["principal"] != session_principal(actor):
            raise NotFound(f"no agent session {address} for this caller")
        if not hmac.compare_digest(row["lease_sha256"], lease_digest(lease)):
            raise SessionFenced("this session was replaced by a newer registration")
        if row["status"] != "live" or row["expires_at"] <= self.clock():
            raise SessionEnded("this session ended; register the same address again")
        return row

    def _renewals(self) -> AgentNetwork | None:
        """The same directory over one more connection, used only by ``renew_alone``.

        ``None`` when renewals must take the shared lock: on SQLite, whose
        writers share one file lock anyway, while the clean-up job is not
        running, and when the connection cannot be opened.
        """
        if not self.db.server or not self.cleanup_job_running:
            return None
        with self._own_renewals_lock:
            self._own_renewals_used = time.monotonic()
            if self._own_renewals is None:
                try:
                    db = self.db.sibling()
                except Exception as exc:
                    logger.warning(
                        "Agent renewals use the shared connection; opening their own failed: %s",
                        type(exc).__name__,
                    )
                    return None
                self._own_renewals = AgentNetwork(
                    db, clock=self.clock, members=self.members, notifier=self.notifier
                )
            return self._own_renewals

    def close_renewals(self, *, idle_for: float = 0.0) -> None:
        """Close the renewals' own connection. The next renewal opens a new one."""
        with self._own_renewals_lock:
            if time.monotonic() - self._own_renewals_used < idle_for:
                return
            own, self._own_renewals = self._own_renewals, None
        if own is not None:
            own.db.close_quietly()

    def for_streams(self) -> AgentNetwork:
        """The same directory over one more connection, for every open stream of this process.

        A save or an import that holds up the shared connection then holds up no
        stream. On SQLite, and when the connection cannot be opened, it is this
        directory itself. Opening it can block: call this off the event loop.
        """
        if not self.db.server:
            return self
        with self._own_streams_lock:
            if self._own_streams is None:
                db = None
                try:
                    db = self.db.sibling()
                    db.limit_lock_waits(
                        busy.LOCK_WAIT_SECONDS, statement_seconds=STREAM_STATEMENT_SECONDS
                    )
                except Exception as exc:
                    if db is not None:
                        db.close_quietly()
                    logger.warning(
                        "Streams use the shared connection; opening their own failed: %s",
                        type(exc).__name__,
                    )
                    return self
                self._own_streams = AgentNetwork(
                    db, clock=self.clock, members=self.members, notifier=self.notifier
                )
            return self._own_streams

    def close_streams(self) -> None:
        """Close the streams' own connection. The next stream opens a new one."""
        with self._own_streams_lock:
            own, self._own_streams = self._own_streams, None
        if own is not None:
            own.db.close_quietly()

    @contextlib.contextmanager
    def polling(self) -> Iterator[None]:
        """One poll of an open stream: it asks for a held lock once and never waits its turn.

        Every open stream polls each second on one connection. While somebody
        holds the write lock, one of them tries it each second and the others
        raise ``RegistryBusy`` at once, so a check-in still finds the connection.
        """
        if time.monotonic() < self._polls_blocked_until:
            raise busy.RegistryBusy()
        try:
            with busy.patience(0):
                yield
        except busy.RegistryBusy:
            self._polls_blocked_until = time.monotonic() + 1.0
            raise

    @staticmethod
    def _renewed_fields(args: dict) -> dict:
        changes = {name: _text(args, name) for name in METADATA_FIELDS if name in args}
        if changes.get("parent_session"):
            changes["parent_session"] = _address(changes["parent_session"], "parent_session")
        return changes

    @staticmethod
    def _renewed(row: dict, expires: float, workstation_id: str, launch: str) -> dict:
        return {
            "session_id": row["id"],
            "epoch": int(row["epoch"]),
            "expires_at": expires,
            "renew_within_seconds": RENEW_INTERVAL_SECONDS,
            "workstation_id": workstation_id,
            "launch_request": launch,
        }

    def renew_alone(self, actor: Actor, args: dict) -> dict | None:
        """Renew without the network lock, the ownership lock or the shared connection.

        ``None`` when this renewal needs them (call ``renew``): it changes the
        repository, its platform, the workstation link or the start request.
        Otherwise one UPDATE both checks and extends the session, so a close, a
        newer registration or an expiry that lands first leaves it no row.
        """
        own = self._renewals()
        if own is None:
            return None
        changes = self._renewed_fields(args)
        row = own.bound(actor, args.get("session_id"), args.get("lease"))
        if not own._links_unchanged(row, args, changes):
            return None
        changes.pop("repo", None)
        now = self.clock()
        expires = now + SESSION_TTL_SECONDS
        assignments = "".join(f", {name} = ?" for name in changes)
        if not own.db.execute_rowcount(
            f"UPDATE registry_agent_sessions SET renewed_at = ?, expires_at = ?{assignments} "
            "WHERE id = ? AND principal = ? AND lease_sha256 = ? AND status = 'live' "
            "AND expires_at > ?",
            (
                now,
                expires,
                *changes.values(),
                row["id"],
                row["principal"],
                row["lease_sha256"],
                now,
            ),
        ):
            # Lost to one of those: read again for the same refusal as always.
            own.bound(actor, args.get("session_id"), args.get("lease"))
            return None
        return self._renewed(row, expires, row["workstation_id"], row["launch_request"])

    def _links_unchanged(self, row: dict, args: dict, changes: dict) -> bool:
        """Whether a renewal keeps the stored repository, platform, workstation and start."""
        from mira.registry.repository_scope import bind_endpoint

        said = {**row, **changes}
        if (row["roadmap_item"] or said["roadmap_item"]) and any(
            said[name] != row[name] for name in ("roadmap_item", "ticket", "pr", "repo")
        ):
            return False  # ``renew`` links what the session now reports.
        if "repo" in changes or "repo_platform" in args:
            if changes.get("repo", row["repo"]) != row["repo"]:
                return False
            platform = _text(args, "repo_platform") or row["repo_platform"]
            if bind_endpoint(row["repo"], platform) != row["repo_platform"]:
                return False
        workstation_id = row["workstation_id"]
        if "workstation_association" in args:
            found = self.workstations.verified_workstation(
                args["workstation_association"], current_id=workstation_id
            )
            if found != workstation_id:
                return False
        if "launch_request" in args:
            launch = self.workstations.verified_launch(
                args["launch_request"], workstation_id, row["id"]
            )
            if launch != row["launch_request"]:
                return False
            # A start that has not recorded this session yet still has to.
            if launch and self.workstations._get_request(launch)["session_id"] != row["id"]:
                return False
        return True

    @busy.retried(WRITE_SECONDS)
    def renew(self, actor: Actor, args: dict) -> dict:
        """Extend the session and refresh any metadata field that is present."""
        if not self.cleanup_job_running:
            self.expire_stale()
        changes = self._renewed_fields(args)
        from mira.registry.repository_scope import bind_endpoint, ownership_transaction

        with self._locked(), ownership_transaction(self.db):
            row = self.bound(actor, args.get("session_id"), args.get("lease"))
            if "repo" in changes or "repo_platform" in args:
                repo = changes.get("repo", row["repo"])
                changes["repo_platform"] = bind_endpoint(
                    repo,
                    _text(args, "repo_platform")
                    or (row["repo_platform"] if row["repo"] == repo else ""),
                )
            workstation_id = row["workstation_id"]
            if "workstation_association" in args:
                workstation_id = self.workstations.verified_workstation(
                    args["workstation_association"], current_id=workstation_id
                )
                changes["workstation_id"] = workstation_id
            launch = row["launch_request"]
            if "launch_request" in args or workstation_id != row["workstation_id"]:
                launch = self.workstations.verified_launch(
                    args.get("launch_request", launch), workstation_id, row["id"]
                )
                changes["launch_request"] = launch
            left = row["roadmap_item"]
            if left and changes.get("roadmap_item", left) != left:
                # The stored ticket and pull request belong to the item it left.
                changes = {"ticket": "", "pr": ""} | changes
            was = row["repo"]
            if (
                (row["roadmap_item"] or changes.get("roadmap_item"))
                and was
                and changes.get("repo", was) != was
                and row["pr"].strip().lstrip("#").isdecimal()
            ):
                # A bare number names a pull request of the repository it was said in.
                changes = {"pr": ""} | changes
            expires = self._extend(row, changes)
            if launch and "launch_request" in changes:
                self.workstations.bind_launch(launch, row["id"])
        if {"roadmap_item", "ticket", "pr", "repo"} & changes.keys():
            self._note_roadmap_item({**row, **changes})
        return self._renewed(row, expires, workstation_id, launch)

    def _extend(self, row: dict, changes: dict | None = None) -> float:
        """Renew a session already bound under the lock; returns its new expiry."""
        changes = changes or {}
        now = self.clock()
        expires = now + SESSION_TTL_SECONDS
        assignments = "".join(f", {name} = ?" for name in changes)
        self.db.execute(
            f"UPDATE registry_agent_sessions SET renewed_at = ?, expires_at = ?{assignments} "
            "WHERE id = ? AND lease_sha256 = ?",
            (now, expires, *changes.values(), row["id"], row["lease_sha256"]),
        )
        return expires

    def stream_poll(
        self, actor: Actor, session_id: str, lease: str, *, renew: bool, exclude: Iterable[str]
    ) -> dict:
        """One receive-stream step, fenced by the lease in one locked transaction.

        Optionally renews, then returns up to a batch of queued messages not in
        ``exclude`` and the ids of every message still queued for the session.
        """
        with self.polling():
            # An idle stream may be the only traffic driving periodic pruning.
            if renew and self.clock() - self._pruned_at >= PRUNE_INTERVAL_SECONDS:
                self.expire_stale()
            with self._locked():
                row = self.bound(actor, session_id, lease)
                expires = self._extend(row) if renew else None
                queued, messages = self._deliver(row["id"], exclude)
        return {"expires_at": expires, "messages": messages, "queued": queued}

    def stream_recheck(self, actor: Actor, session_id: str, lease: str) -> None:
        """Whether an open stream may still deliver what it selected: ``bound``, as a poll."""
        with self.polling():
            self.bound(actor, session_id, lease)

    def close(self, actor: Actor, args: dict) -> dict:
        now = self.clock()
        with self._locked():
            row = self.bound(actor, args.get("session_id"), args.get("lease"))
            self.db.execute(
                "UPDATE registry_agent_sessions SET status = 'closed', ended_at = ? "
                "WHERE id = ? AND lease_sha256 = ?",
                (now, row["id"], row["lease_sha256"]),
            )
            self.db.execute(
                "UPDATE registry_agent_messages SET status = 'expired', "
                "status_reason = 'the recipient session ended' "
                "WHERE recipient_session = ? AND status = 'queued'",
                (row["id"],),
            )
        self.notifier.notify(row["id"])
        return {"session_id": row["id"], "status": "closed"}

    def live_sessions(self) -> list[dict]:
        self.expire_stale()
        from mira.registry.repository_scope import endpoint_visible_sql

        visible, params = endpoint_visible_sql()
        rows = self.db.execute(
            f"SELECT {_S} FROM registry_agent_sessions WHERE status = 'live' AND expires_at > ? "
            f"AND {visible} ORDER BY registered_at DESC, id",
            [self.clock(), *params],
        )
        return [self._session_row(r) for r in rows]

    @staticmethod
    def _with_workstation(row: dict, links: dict[str, tuple[str, str]], members: set[str]) -> dict:
        """The row, with the registered workstation its signed machine recovered.

        The directory and ticket dispatch read it. The stored row keeps no link,
        so start requests see the session as before. The signed machine decides,
        never a reported name, and the session's signed owner must also be the
        workstation's owner.
        """
        if row["workstation_id"] or not _is_workstation_principal(row["principal"]):
            return row
        _, machine, owner = json.loads(row["principal"])
        digest = hashlib.sha256(machine.encode("utf-8")).hexdigest()
        workstation_id, workstation_owner = links.get(digest, ("", ""))
        if not workstation_id or resolve_person(owner, members) != workstation_owner:
            return row
        return {**row, "workstation_id": workstation_id}

    def with_workstation(self, row: dict, members: set[str]) -> dict:
        """One stored session with the link the directory shows (`_with_workstation`)."""
        return self._with_workstation(row, self.workstations.machine_links(members), members)

    def find(self, sender: Actor, args: dict | None = None) -> dict:
        """Live sessions in this organization, each with whether ``sender`` may message it."""
        args = args or {}
        filters = {name: _text(args, name) for name in ("workstation", "repo", "ticket")}
        owner_filter = _text(args, "owner")
        query = _text(args, "query").lower()
        org = self.org_allows_all()
        members = self.members()
        resolved_filter = resolve_person(owner_filter, members)
        policy = self._policy_snapshot()
        links = self.workstations.machine_links(members)
        items = []
        for row in self.live_sessions():
            row = {**row, "owner": claimed_owner(row, members)}
            if owner_filter:
                selected_owner = (
                    owner_filter if _is_workstation_principal(row["principal"]) else resolved_filter
                )
                if row["owner"] != selected_owner:
                    continue
            if any(value and row[name] != value for name, value in filters.items()):
                continue
            if query and not any(
                query in str(row[name]).lower()
                for name in ("id", "task", "repo", "ticket", "pr", "owner", "workstation")
            ):
                continue
            decision = self.decide(sender, row, org=org, members=members, policy=policy)
            items.append(
                {
                    **self.public_session(self._with_workstation(row, links, members)),
                    **self.messaging(row, decision.allowed),
                    "can_message": decision.allowed and not int(row["listed_only"]),
                }
            )
        return {"items": items, "organization_allows_all": org}

    def session(self, viewer: Actor, session_id: str) -> dict:
        """One live session as the directory shows it."""
        from mira.registry.repository_scope import record_visible

        self.expire_stale()
        row = self._get_session(_address(session_id))
        if (
            row is None
            or row["status"] != "live"
            or row["expires_at"] <= self.clock()
            or not record_visible(row)
        ):
            raise NotFound(f"no live agent session {session_id}")
        members = self.members()
        row = {**row, "owner": claimed_owner(row, members)}
        decision = self.decide(viewer, row)
        links = self.workstations.machine_links(members)
        return {
            **self.public_session(self._with_workstation(row, links, members)),
            **self.messaging(row, decision.allowed),
            "can_message": decision.allowed and not int(row["listed_only"]),
            "access": decision.reason,
        }

    # ── policy ────────────────────────────────────────────────────────

    def org_allows_all(self) -> bool:
        rows = self.db.execute(
            "SELECT allow_all FROM registry_agent_comm_org WHERE id = ?", (_ORG_ROW,)
        )
        return bool(rows and rows[0][0])

    def decide(
        self,
        sender: Actor,
        recipient: dict,
        *,
        org: bool | None = None,
        members: set[str] | None = None,
        policy: tuple[dict[str, bool], dict[str, set[str]]] | None = None,
    ) -> Decision:
        if org if org is not None else self.org_allows_all():
            return Decision(True, "organization")
        team = members if members is not None else self.members()
        person = person_of(sender, team)
        # Resolved from the signed claim each time: accounts may have changed
        # since the session registered.
        owner = claimed_owner(recipient, team)
        if not owner:
            if (
                not sender.verified_workstation
                and sender.sub == recipient["sub"]
                and sender.kind == recipient["actor_kind"]
            ):
                return Decision(True, "same_agent")
            return Decision(False, "denied")
        if person and person == owner:
            return Decision(True, "owner")
        if not person:
            return Decision(False, "denied")
        if policy is not None:
            grants, saved = policy[1].get(owner, set()), policy[0].get(owner)
        else:
            grants, saved = set(self._grants(owner)), self._saved_allow_team(owner)
        if person in grants:
            return Decision(True, "grant")
        # The default applies to an owner with a dashboard account, who can turn it
        # off, and to a verified workstation. A standalone token's owner without an
        # account gets no team access. The stored principal says which it is: Source
        # wrote it from the verified token, and no caller argument can set it.
        allow_team = saved
        if allow_team is None:
            allow_team = DEFAULT_ALLOW_TEAM and (
                owner in team or _is_workstation_principal(recipient["principal"])
            )
        if not allow_team:
            return Decision(False, "denied")
        # A verified workstation is a team member toward members and toward an owner
        # who saved team access on, never by default toward another workstation.
        if person in team or (sender.verified_workstation and (owner in team or saved)):
            return Decision(True, "team")
        return Decision(False, "denied")

    def person(self, actor: Actor) -> str:
        """The caller's person, resolved against this instance's dashboard accounts."""
        return person_of(actor, self.members())

    def _policy_snapshot(self) -> tuple[dict[str, bool], dict[str, set[str]]]:
        """Every saved team setting and grant, read once for a directory listing."""
        saved = {
            str(person): bool(allow)
            for person, allow in self.db.execute(
                "SELECT person, allow_team FROM registry_agent_comm_prefs"
            )
        }
        grants: dict[str, set[str]] = {}
        for person, grantee in self.db.execute(
            "SELECT person, grantee FROM registry_agent_comm_grants"
        ):
            grants.setdefault(str(person), set()).add(str(grantee))
        return saved, grants

    def _saved_allow_team(self, person: str) -> bool | None:
        rows = self.db.execute(
            "SELECT allow_team FROM registry_agent_comm_prefs WHERE person = ?", (person,)
        )
        return bool(rows[0][0]) if rows else None

    def _grants(self, person: str) -> list[str]:
        rows = self.db.execute(
            "SELECT grantee FROM registry_agent_comm_grants WHERE person = ? ORDER BY grantee",
            (person,),
        )
        return [g[0] for g in rows]

    def preferences(self, person: str) -> dict:
        """A signed-in person's own preferences, as the settings page shows them."""
        saved = self._saved_allow_team(person)
        return {
            "person": person,
            # No saved row: team access is on until the person turns it off.
            "allow_team": saved if saved is not None else DEFAULT_ALLOW_TEAM,
            "grants": self._grants(person),
        }

    def set_preferences(self, person: str, *, allow_team: bool, grants: Iterable[str]) -> dict:
        """Replace one person's own preferences. Saved even while the override is on."""
        person = (person or "").strip()
        if not person:
            raise Forbidden("preferences belong to a signed-in person")
        cleaned: set[str] = set()
        for grantee in grants:
            if not isinstance(grantee, str) or not grantee.strip():
                raise RegistryError("each grant names a team member")
            grantee = grantee.strip()
            if len(grantee) > MAX_FIELD:
                raise RegistryError("a grant is too long")
            if grantee != person:
                cleaned.add(grantee)
        if len(cleaned) > 500:
            raise RegistryError("too many grants")
        now = self.clock()
        with self._locked():
            updated = self.db.execute_rowcount(
                "UPDATE registry_agent_comm_prefs SET allow_team = ?, updated_at = ? "
                "WHERE person = ?",
                (int(bool(allow_team)), now, person),
            )
            if not updated:
                self.db.execute(
                    "INSERT INTO registry_agent_comm_prefs (person, allow_team, updated_at) "
                    "VALUES (?, ?, ?)",
                    (person, int(bool(allow_team)), now),
                )
            self.db.execute("DELETE FROM registry_agent_comm_grants WHERE person = ?", (person,))
            for grantee in sorted(cleaned):
                self.db.execute(
                    "INSERT INTO registry_agent_comm_grants (person, grantee, created_at) "
                    "VALUES (?, ?, ?)",
                    (person, grantee, now),
                )
        return self.preferences(person)

    def set_org_allows_all(self, enabled: bool, *, by: str) -> dict:
        """The organization override. The caller checks administrator rights."""
        now = self.clock()
        with self._locked():
            updated = self.db.execute_rowcount(
                "UPDATE registry_agent_comm_org SET allow_all = ?, updated_by = ?, updated_at = ? "
                "WHERE id = ?",
                (int(bool(enabled)), by, now, _ORG_ROW),
            )
            if not updated:
                self.db.execute(
                    "INSERT INTO registry_agent_comm_org (id, allow_all, updated_by, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    (_ORG_ROW, int(bool(enabled)), by, now),
                )
        return {"allow_all": bool(enabled), "updated_by": by, "updated_at": now}

    # ── messages ──────────────────────────────────────────────────────

    def _sender_session(self, sender: Actor, requested: Any) -> str:
        """The sending session: the token's claim, or one this principal registered."""
        if sender.verified_workstation:
            address = self._claimed_address(sender, requested)
            row = self._get_session(address)
            if (
                row is None
                or row["principal"] != session_principal(sender)
                or row["status"] != "live"
                or row["expires_at"] <= self.clock()
            ):
                raise Forbidden("register your pinned session before sending messages")
            return address
        if sender.session:
            if sender.session.casefold().startswith(_WORKSTATION_ADDRESS_PREFIX):
                raise Forbidden("from_session must be a session this caller registered")
            return sender.session
        if requested in (None, ""):
            return ""
        address = _address(requested, "from_session")
        row = self._get_session(address)
        if row is None or row["principal"] != session_principal(sender):
            raise Forbidden("from_session must be a session this caller registered")
        return address

    def send(self, sender: Actor, args: dict) -> dict:
        """Queue a message for a live session the sender may reach.

        A repeated ``message_id`` from the same sender returns the first
        message instead of queueing another.
        """
        self.expire_stale()
        to = _address(args.get("to"), "to")
        mode = _text(args, "mode") or "queue"
        if mode not in MODES:
            raise RegistryError(f"mode must be one of {', '.join(MODES)}")
        body = args.get("body")
        if not isinstance(body, str) or not body.strip():
            raise RegistryError("body is required")
        if len(body) > MAX_BODY:
            raise RegistryError(f"body is longer than {MAX_BODY} characters")
        client_id = args.get("message_id")
        client_id = _address(client_id, "message_id") if client_id not in (None, "") else ""
        sender_owner = self.person(sender)
        try:
            row = self._queue(
                sender, sender_owner, to, mode, body, client_id, args.get("from_session")
            )
        except Exception as exc:
            from mira.registry.db import is_unique_violation

            # A concurrent retry with the same message_id inserted first.
            if not (client_id and is_unique_violation(exc)):
                raise
            existing = self._sent(sender, client_id, to, body, mode)
            if existing is None:
                raise
            return existing
        if row.get("_existing"):
            return row["message"]
        self.notifier.notify(to)
        return self.public_message(row)

    def _sent(self, sender: Actor, client_id: str, to: str, body: str, mode: str) -> dict | None:
        """This sender's earlier message under ``client_id``, if it is the same message."""
        rows = self.db.execute(
            f"SELECT {_M} FROM registry_agent_messages "
            "WHERE sender_key = ? AND sender_principal = ? AND client_message_id = ?",
            (principal_key(sender_principal(sender)), sender_principal(sender), client_id),
        )
        if not rows:
            return None
        existing = self._message_row(rows[0])
        if (
            existing["recipient_session"] != to
            or existing["body"] != body
            or existing["mode"] != mode
        ):
            raise RegistryError("message_id was already used for another message")
        return self.public_message(existing)

    def _queue(
        self,
        sender: Actor,
        sender_owner: str,
        to: str,
        mode: str,
        body: str,
        client_id: str,
        requested_sender_session: Any,
    ) -> dict:
        with self._locked():
            now = self.clock()  # after the lock: a deadline passed while waiting counts
            # Pruning cannot remove an explicit sender address between validation and insert.
            from_session = self._sender_session(sender, requested_sender_session)
            if client_id:
                existing = self._sent(sender, client_id, to, body, mode)
                if existing is not None:
                    return {"_existing": True, "message": existing}
            # Liveness is read under the lock that close and registration take, so
            # a session that ends now either refuses this message or expires it.
            recipient = self._get_session(to)
            if recipient is None or recipient["status"] != "live" or recipient["expires_at"] <= now:
                raise NotFound(f"no live agent session {to}")
            team = self.members()
            if not self.decide(sender, recipient, members=team).allowed:
                raise Forbidden("the recipient's owner has not granted you communication access")
            if int(recipient["listed_only"]):
                # Refused for every sender, after the policy check so that only
                # someone allowed to message it learns why. Nothing is queued.
                raise MessagingUnavailable(MESSAGING_UNAVAILABLE)
            self._check_quota(sender, to)
            message_id = f"m-{uuid.uuid4().hex}"
            row = {
                "id": message_id,
                "client_message_id": client_id or message_id,
                "recipient_session": to,
                "recipient_owner": claimed_owner(recipient, team),
                "sender_principal": sender_principal(sender),
                "sender_key": principal_key(sender_principal(sender)),
                "sender_kind": sender.kind,
                "sender_sub": sender.sub,
                "sender_owner": sender_owner,
                "sender_model": sender.model,
                "sender_session": from_session,
                "sender_client": sender.client,
                "mode": mode,
                "body": body,
                "status": "queued",
                "status_reason": "",
                "attempts": 0,
                "created_at": now,
                "last_delivered_at": 0.0,
                "acked_at": 0.0,
                "expires_at": now + MESSAGE_TTL_SECONDS,
            }
            self.db.execute(
                f"INSERT INTO registry_agent_messages ({_M}) "
                f"VALUES ({', '.join('?' * len(_MESSAGE_COLUMNS))})",
                tuple(row[c] for c in _MESSAGE_COLUMNS),
            )
        return row

    def _check_quota(self, sender: Actor, to: str) -> None:
        queued = self.db.execute(
            "SELECT COUNT(*) FROM registry_agent_messages "
            "WHERE recipient_session = ? AND status = 'queued'",
            (to,),
        )[0][0]
        if int(queued) >= MAX_QUEUED_PER_RECIPIENT:
            raise RegistryError("the recipient's inbox is full; wait for it to acknowledge")
        pending = self.db.execute(
            "SELECT COUNT(*) FROM registry_agent_messages "
            "WHERE sender_key = ? AND sender_principal = ? AND status = 'queued'",
            (principal_key(sender_principal(sender)), sender_principal(sender)),
        )[0][0]
        if int(pending) >= MAX_QUEUED_PER_SENDER:
            raise RegistryError("too many of your messages are unacknowledged; try again later")

    def _deliver(
        self, session_id: str, exclude: Iterable[str] = ()
    ) -> tuple[list[str], list[dict]]:
        """Up to a batch of queued messages for a bound session, oldest first.

        Each is marked as delivered once more and stays queued until the router
        acknowledges it, so a reconnect delivers it again under the same id.
        Bodies are read only for messages not in ``exclude``. Returns the ids of
        every message still queued, and the batch.
        """
        skip = set(exclude)
        now = self.clock()
        queued = [
            str(r[0])
            for r in self.db.execute(
                "SELECT id FROM registry_agent_messages WHERE recipient_session = ? "
                "AND status = 'queued' AND expires_at > ? ORDER BY created_at, id",
                (session_id, now),
            )
        ]
        wanted = [i for i in queued if i not in skip][:DELIVERY_BATCH]
        if not wanted:
            return queued, []
        marks = ", ".join("?" * len(wanted))
        found = {
            m["id"]: m
            for m in map(
                self._message_row,
                self.db.execute(
                    f"SELECT {_M} FROM registry_agent_messages WHERE id IN ({marks})",
                    tuple(wanted),
                ),
            )
        }
        out = [found[i] for i in wanted if i in found]
        self.db.execute(
            "UPDATE registry_agent_messages SET attempts = attempts + 1, "
            f"last_delivered_at = ? WHERE status = 'queued' AND id IN ({marks})",
            (now, *wanted),
        )
        for message in out:
            message["attempts"] = int(message["attempts"]) + 1
            message["last_delivered_at"] = now
        return queued, [self.public_message(m) for m in out]

    def receive(self, actor: Actor, args: dict) -> dict:
        """Polling fallback for the stream: the oldest unacknowledged messages, again."""
        self.expire_stale()
        with self._locked():
            row = self.bound(actor, args.get("session_id"), args.get("lease"))
            queued, items = self._deliver(row["id"])
        return {"session_id": row["id"], "items": items, "queued": len(queued)}

    def ack(self, actor: Actor, args: dict) -> dict:
        """The recipient's router accepted or rejected a message. Idempotent.

        The first outcome wins; a repeated acknowledgement returns the stored one.
        """
        message_id = _text(args, "message_id")
        outcome = _text(args, "outcome") or "accepted"
        if outcome not in OUTCOMES:
            raise RegistryError(f"outcome must be one of {', '.join(OUTCOMES)}")
        reason = _text(args, "reason", 1000)
        with self._locked():
            now = self.clock()  # after the lock: a deadline passed while waiting counts
            row = self.bound(actor, args.get("session_id"), args.get("lease"))
            message = self._get_message(message_id)
            if message is None or message["recipient_session"] != row["id"]:
                raise NotFound(f"no message {message_id} for this session")
            if message["status"] == "queued":
                if message["expires_at"] <= now:
                    self.db.execute(
                        "UPDATE registry_agent_messages SET status = 'expired', "
                        "status_reason = 'not acknowledged before it expired' "
                        "WHERE id = ? AND status = 'queued'",
                        (message_id,),
                    )
                else:
                    self.db.execute(
                        "UPDATE registry_agent_messages SET status = ?, status_reason = ?, "
                        "acked_at = ? WHERE id = ? AND status = 'queued'",
                        (outcome, reason, now, message_id),
                    )
            stored = self._get_message(message_id)
        assert stored is not None
        return self.public_message(stored)

    def status(self, actor: Actor, args: dict) -> dict:
        """Delivery status of messages this caller sent."""
        self.expire_stale()
        ids = args.get("message_ids")
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids) or len(ids) > 100:
            raise RegistryError("message_ids must be a list of at most 100 strings")
        items = []
        for message_id in ids:
            message = self._get_message(message_id)
            if message is not None and message["sender_principal"] == sender_principal(actor):
                items.append(self.public_message(message))
        return {"items": items}

    def sent_to(self, sender: Actor, session_id: str, *, limit: int = 50) -> list[dict]:
        """This sender's latest messages to one session, newest first."""
        self.expire_stale()
        rows = self.db.execute(
            f"SELECT {_M} FROM registry_agent_messages WHERE recipient_session = ? "
            "AND sender_key = ? AND sender_principal = ? ORDER BY created_at DESC, id LIMIT ?",
            (
                _address(session_id),
                principal_key(sender_principal(sender)),
                sender_principal(sender),
                limit,
            ),
        )
        return [self.public_message(self._message_row(r)) for r in rows]


def get_network() -> AgentNetwork:
    """The service over the process-wide registry database."""
    from mira.registry import get_registry

    reg = get_registry()
    assert reg is not None
    cached = getattr(reg, "_agent_network", None)
    if cached is None:
        cached = AgentNetwork(reg.db, clock=reg.clock)
        reg._agent_network = cached  # type: ignore[attr-defined]
    return cached


# ── MCP tools ─────────────────────────────────────────────────────────

_STR = {"type": "string"}
_SESSION_ARGS = {
    "session_id": {"type": "string", "description": "This session's address."},
    "lease": {"type": "string", "description": "The lease from register_agent_session."},
}
_METADATA = {
    "task": {"type": "string", "description": "What the session is working on."},
    "repo": {"type": "string", "description": "owner/name of the working repository."},
    "repo_platform": {"type": "string", "enum": ["github", "gitlab", "forgejo"]},
    "workstation": {"type": "string", "description": "The machine the session runs on."},
    "ticket": _STR,
    "pr": _STR,
    "roadmap_item": {
        "type": "string",
        "description": "The roadmap item this session works on, as roadmap-key/item-key.",
    },
    "client": {"type": "string", "description": "Where it runs, such as a CLI."},
    "parent_session": {"type": "string", "description": "The session that spawned this one."},
    "workstation_association": {
        "type": "string",
        "description": "Optional: the association token this machine's workstation stream "
        "received, so the session is listed under that registered workstation.",
    },
    "launch_request": {
        "type": "string",
        "description": "Optional: the start request this session was launched for.",
    },
}


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "properties": properties, "required": required},
    }


TOOLS = [
    _tool(
        "register_agent_session",
        "Register this session so people and agents in the organization can find and "
        "message it. Pass the same session_id after a restart or reconnect to keep one "
        "address; that issues a new lease and fences every older connection. The owner "
        "comes from your token. Renew within renew_within_seconds or the session expires. "
        "Open the receive stream at /mcp/agent-stream to get messages while idle. "
        "messaging is 'unavailable' when your account has no free address: the session "
        "is listed but cannot receive messages until a later registration moves it.",
        {"session_id": _STR, **_METADATA},
        [],
    ),
    _tool(
        "renew_agent_session",
        "Keep a registered session live. Any metadata field you pass replaces the stored "
        "value (an empty string clears it); fields you omit are kept.",
        {**_SESSION_ARGS, **_METADATA},
        ["session_id", "lease"],
    ),
    _tool(
        "close_agent_session",
        "End a session on a clean exit. Its unacknowledged messages expire.",
        _SESSION_ARGS,
        ["session_id", "lease"],
    ),
    _tool(
        "find_agent_sessions",
        "List live sessions in this organization with task, owner, workstation, repository, "
        "ticket and PR, and whether you may message each one.",
        {"owner": _STR, "workstation": _STR, "repo": _STR, "ticket": _STR, "query": _STR},
        [],
    ),
    _tool(
        "send_agent_message",
        "Send a message to a live session. mode queue waits for the recipient's next turn; "
        "interrupt asks its router to interrupt an active turn. Your identity is taken from "
        "your token, and the recipient's router keeps it. Reuse message_id to retry without "
        "sending twice. The status stays queued until the recipient's router acknowledges.",
        {
            "to": {"type": "string", "description": "The recipient session_id."},
            "body": _STR,
            "mode": {"type": "string", "enum": list(MODES)},
            "message_id": {"type": "string", "description": "Optional idempotency key."},
            "from_session": {
                "type": "string",
                "description": "Optional: your own registered session_id.",
            },
        },
        ["to", "body"],
    ),
    _tool(
        "receive_agent_messages",
        "Polling fallback for the receive stream: every message addressed to this session "
        "that its router has not acknowledged, oldest first. Acknowledge each one.",
        _SESSION_ARGS,
        ["session_id", "lease"],
    ),
    _tool(
        "ack_agent_message",
        "Report that this session's router accepted or rejected a message. Idempotent: the "
        "first outcome is kept.",
        {
            **_SESSION_ARGS,
            "message_id": _STR,
            "outcome": {"type": "string", "enum": list(OUTCOMES)},
            "reason": _STR,
        },
        ["session_id", "lease", "message_id"],
    ),
    _tool(
        "get_agent_message_status",
        "Delivery status of messages you sent: queued, accepted, rejected or expired.",
        {"message_ids": {"type": "array", "items": _STR}},
        ["message_ids"],
    ),
]
TOOL_NAMES = frozenset(t["name"] for t in TOOLS)
VERIFIED_WORKSTATION_TOOLS = [
    {
        **tool,
        "inputSchema": {
            **tool["inputSchema"],
            "properties": {
                key: value
                for key, value in tool["inputSchema"]["properties"].items()
                if key not in _WORKSTATION_LINK_FIELDS
            },
        },
    }
    for tool in TOOLS
]


RENEW_TOOL = "renew_agent_session"


def _refuse_workstation_links(args: dict, actor: Actor) -> None:
    if actor.verified_workstation and _WORKSTATION_LINK_FIELDS.intersection(args):
        raise Forbidden("verified workstation messaging cannot link workstations or launches")


def renew_alone(args: dict, actor: Actor) -> dict | None:
    """``AgentNetwork.renew_alone`` for the MCP tool: ``None`` means call ``call_tool``."""
    _refuse_workstation_links(args, actor)
    return get_network().renew_alone(actor, args)


def call_tool(name: str, args: dict, actor: Actor) -> dict:
    _refuse_workstation_links(args, actor)
    net = get_network()
    if name == "register_agent_session":
        return net.register(actor, args)
    if name == RENEW_TOOL:
        return net.renew(actor, args)
    if name == "close_agent_session":
        return net.close(actor, args)
    if name == "find_agent_sessions":
        return net.find(actor, args)
    if name == "send_agent_message":
        return net.send(actor, args)
    if name == "receive_agent_messages":
        return net.receive(actor, args)
    if name == "ack_agent_message":
        return net.ack(actor, args)
    if name == "get_agent_message_status":
        return net.status(actor, args)
    raise RegistryError(f"unknown tool {name}")
