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
is a dashboard member. The override never edits a person's saved choices.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import logging
import re
import secrets
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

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
METADATA_FIELDS = ("task", "repo", "workstation", "ticket", "pr", "client", "parent_session")
_ADDRESS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
_ORG_ROW = 1

_SESSION_COLUMNS = (
    "id",
    "sub",
    "actor_kind",
    "owner",
    "model",
    "client",
    "workstation",
    "repo",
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
)
_MESSAGE_COLUMNS = (
    "id",
    "client_message_id",
    "recipient_session",
    "recipient_owner",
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


class SessionFenced(Forbidden):
    """The lease is not the session's current one: a newer registration replaced it."""


class SessionEnded(NotFound):
    """The session is closed or expired. Register the same address again."""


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
    return resolve_person(actor.owner or (actor.sub if actor.is_human else ""), accounts)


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

    # ── rows ──────────────────────────────────────────────────────────

    @staticmethod
    def _session_row(row: tuple) -> dict:
        return dict(zip(_SESSION_COLUMNS, row, strict=True))

    @staticmethod
    def _message_row(row: tuple) -> dict:
        return dict(zip(_MESSAGE_COLUMNS, row, strict=True))

    @staticmethod
    def public_session(row: dict) -> dict:
        """A session as anyone in the organization may see it. Never the lease."""
        return {
            "id": row["id"],
            "owner": row["owner"],
            "owner_known": bool(row["owner"]),
            "agent": row["sub"],
            "actor_kind": row["actor_kind"],
            "model": row["model"],
            "client": row["client"],
            "workstation": row["workstation"],
            "repo": row["repo"],
            "task": row["task"],
            "ticket": row["ticket"],
            "pr": row["pr"],
            "parent_session": row["parent_session"],
            "status": row["status"],
            "epoch": int(row["epoch"]),
            "registered_at": row["registered_at"],
            "renewed_at": row["renewed_at"],
            "expires_at": row["expires_at"],
        }

    @staticmethod
    def public_message(row: dict) -> dict:
        return {
            "id": row["id"],
            "client_message_id": row["client_message_id"],
            "to": row["recipient_session"],
            "mode": row["mode"],
            "body": row["body"],
            "status": row["status"],
            "status_reason": row["status_reason"],
            "sender": {
                "kind": row["sender_kind"],
                "sub": row["sender_sub"],
                "owner": row["sender_owner"],
                "model": row["sender_model"],
                "session": row["sender_session"],
                "client": row["sender_client"],
            },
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

    def expire_stale(self) -> None:
        """End sessions past their renewal deadline and expire undeliverable messages."""
        now = self.clock()
        with self.db.transaction():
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

    # ── sessions ──────────────────────────────────────────────────────

    def _claimed_address(self, actor: Actor, requested: Any) -> str:
        """The address this caller may use. A token ``session`` claim pins it."""
        if actor.session:
            claimed = _address(actor.session, "token session")
            if requested not in (None, "") and _address(requested) != claimed:
                raise Forbidden("this token may only act for its own session")
            return claimed
        if requested in (None, ""):
            return f"s-{uuid.uuid4().hex}"
        return _address(requested)

    def register(self, actor: Actor, args: dict) -> dict:
        """Register or re-register a session. Returns its address and a new lease.

        Re-registering an address the same principal already holds (after a
        restart, a reconnect, or expiry) keeps one row and fences the old lease.
        """
        self.expire_stale()
        address = self._claimed_address(actor, args.get("session_id"))
        meta = {name: _text(args, name) for name in METADATA_FIELDS}
        if meta["parent_session"]:
            meta["parent_session"] = _address(meta["parent_session"], "parent_session")
        meta["client"] = meta["client"] or actor.client
        owner = self.person(actor)
        lease = secrets.token_urlsafe(32)
        now = self.clock()
        expires = now + SESSION_TTL_SECONDS
        with self.db.transaction():
            row = self._get_session(address)
            if row is None:
                self.db.execute(
                    f"INSERT INTO registry_agent_sessions ({_S}) "
                    f"VALUES ({', '.join('?' * len(_SESSION_COLUMNS))})",
                    (
                        address,
                        actor.sub,
                        actor.kind,
                        owner,
                        actor.model,
                        meta["client"],
                        meta["workstation"],
                        meta["repo"],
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
                    ),
                )
                epoch = 1
            else:
                if row["sub"] != actor.sub or row["owner"] != owner:
                    raise Forbidden("that session address is held by another caller")
                epoch = int(row["epoch"]) + 1
                self.db.execute(
                    "UPDATE registry_agent_sessions SET actor_kind = ?, model = ?, client = ?, "
                    "workstation = ?, repo = ?, task = ?, ticket = ?, pr = ?, "
                    "parent_session = ?, status = 'live', epoch = ?, lease_sha256 = ?, "
                    "registered_at = ?, renewed_at = ?, expires_at = ?, ended_at = 0 "
                    "WHERE id = ?",
                    (
                        actor.kind,
                        actor.model,
                        meta["client"],
                        meta["workstation"],
                        meta["repo"],
                        meta["task"],
                        meta["ticket"],
                        meta["pr"],
                        meta["parent_session"],
                        epoch,
                        lease_digest(lease),
                        now,
                        now,
                        expires,
                        address,
                    ),
                )
        # A connection holding the old lease must notice at once.
        self.notifier.notify(address)
        return {
            "session_id": address,
            "lease": lease,
            "epoch": epoch,
            "expires_at": expires,
            "renew_within_seconds": RENEW_INTERVAL_SECONDS,
            "session_ttl_seconds": SESSION_TTL_SECONDS,
        }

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
        if row is None or row["sub"] != actor.sub or row["owner"] != self.person(actor):
            raise NotFound(f"no agent session {address} for this caller")
        if not hmac.compare_digest(row["lease_sha256"], lease_digest(lease)):
            raise SessionFenced("this session was replaced by a newer registration")
        if row["status"] != "live" or row["expires_at"] <= self.clock():
            raise SessionEnded("this session ended; register the same address again")
        return row

    def renew(self, actor: Actor, args: dict) -> dict:
        """Extend the session and refresh any metadata field that is present."""
        self.expire_stale()
        row = self.bound(actor, args.get("session_id"), args.get("lease"))
        changes = {name: _text(args, name) for name in METADATA_FIELDS if name in args}
        if changes.get("parent_session"):
            changes["parent_session"] = _address(changes["parent_session"], "parent_session")
        now = self.clock()
        expires = now + SESSION_TTL_SECONDS
        assignments = "".join(f", {name} = ?" for name in changes)
        self.db.execute(
            f"UPDATE registry_agent_sessions SET renewed_at = ?, expires_at = ?{assignments} "
            "WHERE id = ? AND lease_sha256 = ?",
            (now, expires, *changes.values(), row["id"], row["lease_sha256"]),
        )
        return {
            "session_id": row["id"],
            "epoch": int(row["epoch"]),
            "expires_at": expires,
            "renew_within_seconds": RENEW_INTERVAL_SECONDS,
        }

    def touch(self, actor: Actor, session_id: str, lease: str) -> dict:
        """A heartbeat from the receive stream: renew without metadata."""
        return self.renew(actor, {"session_id": session_id, "lease": lease})

    def close(self, actor: Actor, args: dict) -> dict:
        row = self.bound(actor, args.get("session_id"), args.get("lease"))
        now = self.clock()
        with self.db.transaction():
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
        rows = self.db.execute(
            f"SELECT {_S} FROM registry_agent_sessions WHERE status = 'live' AND expires_at > ? "
            "ORDER BY registered_at DESC, id",
            (self.clock(),),
        )
        return [self._session_row(r) for r in rows]

    def find(self, sender: Actor, args: dict | None = None) -> dict:
        """Live sessions in this organization, each with whether ``sender`` may message it."""
        args = args or {}
        filters = {name: _text(args, name) for name in ("owner", "workstation", "repo", "ticket")}
        query = _text(args, "query").lower()
        org = self.org_allows_all()
        members = self.members()
        filters["owner"] = resolve_person(filters["owner"], members)
        items = []
        for row in self.live_sessions():
            if any(value and row[name] != value for name, value in filters.items()):
                continue
            if query and not any(
                query in str(row[name]).lower()
                for name in ("id", "task", "repo", "ticket", "pr", "owner", "workstation")
            ):
                continue
            decision = self.decide(sender, row, org=org, members=members)
            items.append({**self.public_session(row), "can_message": decision.allowed})
        return {"items": items, "organization_allows_all": org}

    def session(self, viewer: Actor, session_id: str) -> dict:
        """One live session as the directory shows it."""
        self.expire_stale()
        row = self._get_session(_address(session_id))
        if row is None or row["status"] != "live":
            raise NotFound(f"no live agent session {session_id}")
        decision = self.decide(viewer, row)
        return {
            **self.public_session(row),
            "can_message": decision.allowed,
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
    ) -> Decision:
        if org if org is not None else self.org_allows_all():
            return Decision(True, "organization")
        team = members if members is not None else self.members()
        person = person_of(sender, team)
        owner = recipient["owner"]
        if not owner:
            if sender.sub == recipient["sub"] and sender.kind == recipient["actor_kind"]:
                return Decision(True, "same_agent")
            return Decision(False, "denied")
        if person and person == owner:
            return Decision(True, "owner")
        if not person:
            return Decision(False, "denied")
        if person in self._grants(owner):
            return Decision(True, "grant")
        saved = self._saved_allow_team(owner)
        # The default applies only to an owner with a dashboard account, who can
        # turn it off; a standalone token's owner without one gets no team access.
        allow_team = saved if saved is not None else (DEFAULT_ALLOW_TEAM and owner in team)
        if not allow_team:
            return Decision(False, "denied")
        if person in team:
            return Decision(True, "team")
        return Decision(False, "denied")

    def person(self, actor: Actor) -> str:
        """The caller's person, resolved against this instance's dashboard accounts."""
        return person_of(actor, self.members())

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
        with self.db.transaction():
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
        with self.db.transaction():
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
        if sender.session:
            return sender.session
        if requested in (None, ""):
            return ""
        address = _address(requested, "from_session")
        row = self._get_session(address)
        if row is None or row["sub"] != sender.sub or row["owner"] != self.person(sender):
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
        from_session = self._sender_session(sender, args.get("from_session"))
        now = self.clock()
        sender_owner = self.person(sender)
        try:
            row = self._queue(sender, sender_owner, to, mode, body, client_id, from_session, now)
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
            "WHERE sender_kind = ? AND sender_sub = ? AND client_message_id = ?",
            (sender.kind, sender.sub, client_id),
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
        from_session: str,
        now: float,
    ) -> dict:
        with self.db.transaction():
            if client_id:
                existing = self._sent(sender, client_id, to, body, mode)
                if existing is not None:
                    return {"_existing": True, "message": existing}
            recipient = self._get_session(to)
            if recipient is None or recipient["status"] != "live" or recipient["expires_at"] <= now:
                raise NotFound(f"no live agent session {to}")
            if not self.decide(sender, recipient).allowed:
                raise Forbidden("the recipient's owner has not granted you communication access")
            message_id = f"m-{uuid.uuid4().hex}"
            row = {
                "id": message_id,
                "client_message_id": client_id or message_id,
                "recipient_session": to,
                "recipient_owner": recipient["owner"],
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

    def deliverable(self, session_id: str, *, exclude: Iterable[str] = ()) -> list[dict]:
        """Queued messages for a session, oldest first, marked as delivered once more.

        Every message stays queued until the router acknowledges it, so a
        reconnect delivers it again under the same id.
        """
        skip = set(exclude)
        now = self.clock()
        rows = self.db.execute(
            f"SELECT {_M} FROM registry_agent_messages WHERE recipient_session = ? "
            "AND status = 'queued' AND expires_at > ? ORDER BY created_at, id",
            (session_id, now),
        )
        out = [self._message_row(r) for r in rows if r[0] not in skip]
        for message in out:
            self.db.execute(
                "UPDATE registry_agent_messages SET attempts = attempts + 1, "
                "last_delivered_at = ? WHERE id = ? AND status = 'queued'",
                (now, message["id"]),
            )
            message["attempts"] = int(message["attempts"]) + 1
            message["last_delivered_at"] = now
        return [self.public_message(m) for m in out]

    def receive(self, actor: Actor, args: dict) -> dict:
        """Polling fallback for the stream: every unacknowledged message, again."""
        self.expire_stale()
        row = self.bound(actor, args.get("session_id"), args.get("lease"))
        return {"session_id": row["id"], "items": self.deliverable(row["id"])}

    def ack(self, actor: Actor, args: dict) -> dict:
        """The recipient's router accepted or rejected a message. Idempotent.

        The first outcome wins; a repeated acknowledgement returns the stored one.
        """
        row = self.bound(actor, args.get("session_id"), args.get("lease"))
        message_id = _text(args, "message_id")
        outcome = _text(args, "outcome") or "accepted"
        if outcome not in OUTCOMES:
            raise RegistryError(f"outcome must be one of {', '.join(OUTCOMES)}")
        reason = _text(args, "reason", 1000)
        now = self.clock()
        with self.db.transaction():
            message = self._get_message(message_id)
            if message is None or message["recipient_session"] != row["id"]:
                raise NotFound(f"no message {message_id} for this session")
            if message["status"] == "queued":
                if message["expires_at"] <= now:
                    self.db.execute(
                        "UPDATE registry_agent_messages SET status = 'expired', "
                        "status_reason = 'not acknowledged before it expired' WHERE id = ?",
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
            if (
                message is not None
                and message["sender_sub"] == actor.sub
                and message["sender_kind"] == actor.kind
            ):
                items.append(self.public_message(message))
        return {"items": items}

    def sent_to(self, sender: Actor, session_id: str, *, limit: int = 50) -> list[dict]:
        """This sender's latest messages to one session, newest first."""
        self.expire_stale()
        rows = self.db.execute(
            f"SELECT {_M} FROM registry_agent_messages WHERE recipient_session = ? "
            "AND sender_sub = ? AND sender_kind = ? ORDER BY created_at DESC, id LIMIT ?",
            (_address(session_id), sender.sub, sender.kind, limit),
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
    "workstation": {"type": "string", "description": "The machine the session runs on."},
    "ticket": _STR,
    "pr": _STR,
    "client": {"type": "string", "description": "Where it runs, such as a CLI."},
    "parent_session": {"type": "string", "description": "The session that spawned this one."},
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
        "Open the receive stream at /mcp/agent-stream to get messages while idle.",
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


def call_tool(name: str, args: dict, actor: Actor) -> dict:
    net = get_network()
    if name == "register_agent_session":
        return net.register(actor, args)
    if name == "renew_agent_session":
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
