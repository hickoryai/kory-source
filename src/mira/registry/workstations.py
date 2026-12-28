"""Workstation directory, presence and remote start requests.

A workstation is a machine that runs agent sessions. It registers itself once,
keeps one outbound stream open (``workstation_stream.py``) and checks in on a
fixed cadence, so the Agents page can list it even while it runs no session.
Its owner, or a dashboard administrator, can ask it to start a session.

Identity and rights never come from a request body or a display name:

- A workstation's owner is the person its registering token's issuer vouches
  for, by the rule ``agent_network`` uses for a session. A token that names no
  person cannot register one.
- Registration returns a per-workstation secret once. Only its SHA-256 is
  stored. Re-registering and connecting need the id, the secret and a token for
  the same person, so a restart reuses the row and a forged id gets nothing.
- A caller may save a ``registration_key`` before its first registration. If the
  reply is lost, the same person's retry with that key gets the same workstation
  and secret, until the workstation first connects, is recovered, or
  ``REGISTRATION_KEY_SECONDS`` pass. After that the key only names the
  workstation. A display name never finds one.
- The secret only registers and connects its workstation. It never sends a
  message, acts for a session or reads the directory.
- A start request is accepted only from a signed-in dashboard person who is
  the workstation's owner or an administrator. That is checked when the request
  is submitted and again when the workstation claims it. Message grants, team
  access and the organization override give no right to start a session.

Presence uses this server's clock only. ``last_seen_at`` is stamped when a
check-in arrives; a workstation not heard from for ``INACTIVE_AFTER_SECONDS``
(three missed check-ins) is inactive. It stays listed.

A start request is bound to the one connection that was live when it was
submitted, names one repository the workstation advertised, and carries one
message. Unclaimed, it expires when that connection ends or after
``START_CLAIM_SECONDS``. A repeated ``request_id`` from the same requester
returns the first request. The message is cleared when the request finishes
and is never logged; ``registry_workstation_audit`` keeps who asked, whose
workstation, the repository, the outcome and the session.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from mira.registry import workstation_pool
from mira.registry.model import Actor, Forbidden, RegistryError

if TYPE_CHECKING:
    from mira.registry.agent_network import AgentNetwork

logger = logging.getLogger(__name__)

CHECKIN_INTERVAL_SECONDS = 20.0
MISSED_CHECKINS = 3
INACTIVE_AFTER_SECONDS = CHECKIN_INTERVAL_SECONDS * MISSED_CHECKINS
# An unclaimed start request expires after this long, or when its connection ends.
START_CLAIM_SECONDS = 60.0
# A claimed request with no outcome by then is shown as not confirmed. Source
# never sends it again; a late outcome is still recorded.
UNCONFIRMED_AFTER_SECONDS = 15 * 60.0
ASSOCIATION_TTL_SECONDS = 15 * 60.0
ASSOCIATION_PREFIX = "wsa1"
WORKSTATION_PREFIX = "w-"
REQUEST_PREFIX = "r-"
MAX_NAME = 120
MAX_REPOSITORIES = 200
MAX_REASON = 500
MAX_WORKSTATIONS_PER_OWNER = 200
MAX_OPEN_REQUESTS_PER_WORKSTATION = 20
# How long a registration key can return the secret of a workstation that has
# never connected.
REGISTRATION_KEY_SECONDS = 24 * 3600.0
RETENTION_SECONDS = 7 * 24 * 3600.0
PRUNE_INTERVAL_SECONDS = 600.0

OPEN_STATUSES = ("pending", "claimed")
OUTCOMES = ("started", "partial", "failed")
# pending -> claimed -> started | partial | failed; pending -> expired | failed
# (refused at claim); claimed -> unconfirmed -> started | partial | failed.
STATUSES = ("pending", "claimed", "started", "partial", "failed", "expired", "unconfirmed")

_REPOSITORY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,199}$")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
_REGISTRATION_KEY = re.compile(r"[A-Za-z0-9_-]{43,128}")
_CODE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")

_W_COLUMNS = (
    "id",
    "name",
    "owner_claim",
    "owner_key",
    "owner",
    "secret_sha256",
    "association_key",
    "client",
    "connection_id",
    "connected_at",
    "last_seen_at",
    "repositories_json",
    "capacity_free",
    "capacity_total",
    "created_at",
    "registered_at",
)
_R_COLUMNS = (
    "id",
    "client_request_id",
    "requester",
    "requester_key",
    "workstation_id",
    "connection_id",
    "repository",
    "message",
    "content_sha256",
    "status",
    "code",
    "reason",
    "session_id",
    "created_at",
    "claimed_at",
    "finished_at",
    "expires_at",
)
_W = ", ".join(_W_COLUMNS)
_R = ", ".join(_R_COLUMNS)


class StartRefused(RegistryError):
    """A start request Source did not accept, with a stable ``code`` for clients."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = status


class ConnectionReplaced(Forbidden):
    """This connection is no longer the workstation's current one."""


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _registration_key(value: Any) -> str:
    """The caller's registration key, or ``""`` when it sent none."""
    if value is None:
        return ""
    if not isinstance(value, str) or not _REGISTRATION_KEY.fullmatch(value):
        raise RegistryError(
            "registration_key must be 43-128 characters of letters, digits, '_' or '-'"
        )
    return value


def _keyed_secret(key: str, salt: str) -> str:
    """The secret of a workstation registered with ``key``. Same shape as a random one."""
    digest = hmac.new(key.encode("utf-8"), salt.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _echoes_prompt(message: str, reason: str) -> bool:
    """Compare consecutive whole words across case and separator changes."""
    if not message or not reason:
        return False

    def tokens(text: str) -> list[str]:
        return re.findall(r"[^\W_]+", text.casefold())

    prompt = tokens(message)
    if not prompt:
        # Workstations may use underscores or zero-width spaces between symbols.
        def fold_symbols(text: str) -> str:
            return re.sub(r"[\s_\u200b]+", " ", text.casefold()).strip()

        folded = fold_symbols(message)
        if folded:
            return folded in fold_symbols(reason)
        # A separator can itself be the entire message.
        literal = " ".join(message.split())
        return bool(literal) and literal in " ".join(reason.split())
    words = tokens(reason)
    width = len(prompt)
    return any(words[i : i + width] == prompt for i in range(len(words) - width + 1))


def _dashboard_admins() -> set[str]:
    """Usernames of this instance's dashboard administrators."""
    try:
        from mira.dashboard.api import _app_db
    except Exception:  # pragma: no cover - dashboard not importable
        return set()
    if _app_db is None:
        return set()
    return {u.username for u in _app_db.list_users() if u.is_admin}


def _string(value: Any, name: str, limit: int, *, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise RegistryError(f"{name} must be a string")
    value = value.strip()
    if len(value) > limit:
        raise RegistryError(f"{name} is longer than {limit} characters")
    if required and not value:
        raise RegistryError(f"{name} is required")
    return value


def parse_repositories(value: Any) -> list[dict]:
    """The repositories a workstation advertises, validated and bounded.

    Each is ``{"key", "label"?, "available"?, "reason"?}``. ``key`` is what a
    start request names; it is an opaque identifier the workstation maps to a
    checkout itself, never a path or a command.
    """
    if not isinstance(value, list) or len(value) > MAX_REPOSITORIES:
        raise RegistryError(f"repositories must be a list of at most {MAX_REPOSITORIES} entries")
    out: list[dict] = []
    seen: set[str] = set()
    for entry in value:
        if not isinstance(entry, dict):
            raise RegistryError("each repository is an object with a key")
        key = entry.get("key")
        if not isinstance(key, str) or not _REPOSITORY.match(key):
            raise RegistryError(
                "a repository key is 1-200 characters of letters, digits, "
                "'.', '_', '/', ':', '@' or '-'"
            )
        if key in seen:
            raise RegistryError(f"repository {key} is advertised twice")
        seen.add(key)
        available = entry.get("available", True)
        if not isinstance(available, bool):
            raise RegistryError("repository available must be true or false")
        out.append(
            {
                "key": key,
                "label": _string(entry.get("label"), "repository label", 200) or key,
                "available": available,
                "reason": _string(entry.get("reason"), "repository reason", 300),
            }
        )
    return out


def parse_capacity(value: Any) -> tuple[int, int]:
    """``(free, total)`` session slots, or ``(-1, -1)`` when the workstation gave none."""
    if value is None:
        return -1, -1
    if not isinstance(value, dict):
        raise RegistryError("capacity is an object with free and total")
    numbers = []
    for name in ("free", "total"):
        number = value.get(name)
        if isinstance(number, bool) or not isinstance(number, int) or not 0 <= number <= 100_000:
            raise RegistryError(f"capacity {name} must be a whole number from 0 to 100000")
        numbers.append(number)
    return numbers[0], numbers[1]


class Workstations:
    """The workstation service. Shares the agent network's database and write lock."""

    def __init__(
        self, net: AgentNetwork, *, admins: Callable[[], set[str]] = _dashboard_admins
    ) -> None:
        self.net = net
        self.db = net.db
        self.admins = admins
        self._pruned_at = 0.0

    def clock(self) -> float:
        return self.net.clock()

    # ── rows ──────────────────────────────────────────────────────────

    @staticmethod
    def _w(row: tuple) -> dict:
        return dict(zip(_W_COLUMNS, row, strict=True))

    @staticmethod
    def _r(row: tuple) -> dict:
        return dict(zip(_R_COLUMNS, row, strict=True))

    def _get(self, workstation_id: str) -> dict | None:
        rows = self.db.execute(
            f"SELECT {_W} FROM registry_workstations WHERE id = ?", (workstation_id,)
        )
        return self._w(rows[0]) if rows else None

    def _get_request(self, request_id: str) -> dict | None:
        rows = self.db.execute(
            f"SELECT {_R} FROM registry_workstation_starts WHERE id = ?", (request_id,)
        )
        return self._r(rows[0]) if rows else None

    def _owner(self, row: dict, members: set[str] | None = None) -> str:
        """The owner resolved against today's accounts, as a session's owner is."""
        from mira.registry.agent_network import resolve_person

        return resolve_person(
            row["owner_claim"], members if members is not None else self.net.members()
        )

    def accepts_owner(self, workstation_id: str, owner: str, members: set[str]) -> bool:
        """Whether ``owner``, this workstation's owner, may take tickets on it.

        A dashboard account may. So may a verified machine's own account, which
        recovery recorded on the binding (``workstation_recovery.py``), unless the
        name is a person's.
        """
        return owner in members or bool(
            owner
            and not self.is_persons_name(owner, members)
            and self.db.execute(
                "SELECT 1 FROM registry_workstation_recovery_bindings "
                "WHERE workstation_id = ? AND machine_owner = 1",
                (workstation_id,),
            )
        )

    def is_machine_account(self, owner: str) -> bool:
        """Whether ``owner``, exactly as signed, is a recovered machine's own account.

        Recovery saved that fact with the machine's workstation (``machine_owner``)
        after it checked the machine's signed identity.
        """
        return bool(
            owner
            and self.db.execute(
                "SELECT 1 FROM registry_workstation_recovery_bindings b "
                "JOIN registry_workstations w ON w.id = b.workstation_id "
                "WHERE w.owner_key = ? AND w.owner_claim = ? AND b.machine_owner = 1",
                (_sha(owner), owner),
            )
            and not self.is_persons_name(owner, self.net.members())
        )

    def record_removed_account(self, username: str) -> None:
        """Remember a removed dashboard account, so it never passes as a machine's own.

        Kept if the account comes back: an account is accepted as one, whatever
        is recorded here.
        """
        with self.net._locked():
            self.db.execute(
                "INSERT INTO registry_removed_accounts (person, removed_at) VALUES (?, ?) "
                "ON CONFLICT (person) DO UPDATE SET removed_at = excluded.removed_at",
                (username.strip().casefold(), self.clock()),
            )

    def is_persons_name(self, owner: str, members: set[str]) -> bool:
        """Whether ``owner``, in any case, names a dashboard account, now or before.

        Such a name is never a machine's own account. A name that matches two
        accounts by case resolves to neither, so it is not itself in ``members``.
        """
        folded = owner.strip().casefold()
        return any(m.casefold() == folded for m in members) or self.was_removed(owner)

    def was_removed(self, owner: str) -> bool:
        """Whether a dashboard account with this name, in any case, was ever removed."""
        return bool(
            self.db.execute(
                "SELECT 1 FROM registry_removed_accounts WHERE person = ?",
                (owner.strip().casefold(),),
            )
        )

    def _online(self, row: dict, now: float) -> bool:
        return now - float(row["last_seen_at"]) < INACTIVE_AFTER_SECONDS

    def _connected(self, row: dict, now: float) -> bool:
        return bool(row["connection_id"]) and self._online(row, now)

    def public_request(self, row: dict) -> dict:
        """A start request as its requester sees it. Never the message."""
        return {
            "id": row["id"],
            "request_id": row["client_request_id"],
            "workstation_id": row["workstation_id"],
            "repository": row["repository"],
            "requested_by": row["requester"],
            "status": row["status"],
            "code": row["code"],
            "reason": row["reason"],
            "session_id": row["session_id"],
            "created_at": row["created_at"],
            "claimed_at": row["claimed_at"],
            "finished_at": row["finished_at"],
            "expires_at": row["expires_at"],
        }

    def bind_launch(self, request_id: str, session_id: str) -> None:
        """Pin the first successful registration under the session write lock."""
        self.db.execute(
            "UPDATE registry_workstation_starts SET session_id = ? "
            "WHERE id = ? AND session_id = '' AND status IN ('claimed', 'unconfirmed')",
            (session_id, request_id),
        )

    def rebind_launch(self, old_session: str, new_session: str) -> None:
        """A listed-only session moved to a real address: its start request follows it."""
        self.db.execute(
            "UPDATE registry_workstation_starts SET session_id = ? WHERE session_id = ?",
            (new_session, old_session),
        )
        self.db.execute(
            "UPDATE registry_ticket_assignments SET session_id = ? WHERE session_id = ?",
            (new_session, old_session),
        )

    # ── audit ─────────────────────────────────────────────────────────

    def _audit(
        self,
        event: str,
        *,
        request: dict | None = None,
        workstation: dict | None = None,
        requester: str = "",
        repository: str = "",
        outcome: str = "",
        code: str = "",
        session_id: str = "",
    ) -> None:
        """Record one audit event. The message is never passed here."""
        request = request or {}
        workstation = workstation or {}
        record = {
            # Sortable: events written at the same clock reading keep their order.
            "id": f"a-{time.time_ns():020d}-{uuid.uuid4().hex[:12]}",
            "at": self.clock(),
            "event": event,
            "request_id": request.get("id", ""),
            "requester": requester or request.get("requester", ""),
            "owner": self._owner(workstation) if workstation else "",
            "workstation_id": workstation.get("id", "") or request.get("workstation_id", ""),
            "workstation_name": workstation.get("name", ""),
            "repository": repository or request.get("repository", ""),
            "outcome": outcome,
            "code": code,
            "session_id": session_id,
        }
        self.db.execute(
            f"INSERT INTO registry_workstation_audit ({', '.join(record)}) "
            f"VALUES ({', '.join('?' * len(record))})",
            tuple(record.values()),
        )
        logger.info(
            "workstation start audit: event=%s request=%s requester=%s owner=%s "
            "workstation=%s repository=%s outcome=%s code=%s session=%s",
            *(record[k] for k in ("event", "request_id", "requester", "owner")),
            *(record[k] for k in ("workstation_id", "repository", "outcome", "code")),
            record["session_id"],
        )

    def audit_log(self, *, limit: int = 100) -> list[dict]:
        """The latest audit events, newest first."""
        columns = (
            "id",
            "at",
            "event",
            "request_id",
            "requester",
            "owner",
            "workstation_id",
            "workstation_name",
            "repository",
            "outcome",
            "code",
            "session_id",
        )
        rows = self.db.execute(
            f"SELECT {', '.join(columns)} FROM registry_workstation_audit "
            "ORDER BY at DESC, id DESC LIMIT ?",
            (limit,),
        )
        return [dict(zip(columns, r, strict=True)) for r in rows]

    # ── registration and presence ─────────────────────────────────────

    def _held(self, actor: Actor, workstation_id: Any, secret: Any) -> dict:
        """The workstation, if this caller holds its secret and is its owner's token.

        An unknown id and a wrong secret get the same words.
        """
        refused = Forbidden("unknown workstation or wrong secret")
        if not isinstance(workstation_id, str) or not isinstance(secret, str) or not secret:
            raise refused
        row = self._get(workstation_id.strip())
        if row is None or not hmac.compare_digest(row["secret_sha256"], _sha(secret)):
            raise refused
        person = self.net.person(actor)
        if not person or person != self._owner(row):
            raise Forbidden("this workstation is registered to another person")
        return row

    def register(self, actor: Actor, args: dict) -> dict:
        """Register a workstation, or re-register one after a restart.

        Without ``workstation_id`` a new workstation is created and its secret
        is returned, once. With ``workstation_id`` and ``secret`` the same row
        is reused and no secret is returned.

        A new workstation may come with a ``registration_key``. A repeat of that
        call finds the workstation it made and changes nothing (``_resume``).
        """
        name = _string(args.get("name"), "name", MAX_NAME, required=True)
        client = _string(args.get("client"), "client", 300) or actor.client
        person = self.net.person(actor)
        if not person:
            raise Forbidden("a workstation needs a token that identifies a person")
        claim = actor.owner or actor.sub
        returning = args.get("workstation_id") not in (None, "")
        key = "" if returning else _registration_key(args.get("registration_key"))
        key_sha256 = _sha(json.dumps([claim, key])) if key else ""
        secret = ""
        with self.net._locked():
            now = self.clock()
            if returning:
                row = self._held(actor, args.get("workstation_id"), args.get("secret"))
                self.db.execute(
                    "UPDATE registry_workstations SET name = ?, client = ?, owner = ?, "
                    "registered_at = ? WHERE id = ?",
                    (name, client, person, now, row["id"]),
                )
                workstation_id = row["id"]
            else:
                if key:
                    resumed = self._resume(key, key_sha256, person, now)
                    if resumed is not None:
                        return resumed
                held = self.db.execute(
                    "SELECT COUNT(*) FROM registry_workstations "
                    "WHERE owner_key = ? AND owner_claim = ?",
                    (_sha(claim), claim),
                )[0][0]
                if int(held) >= MAX_WORKSTATIONS_PER_OWNER:
                    raise RegistryError(
                        "this person has too many workstations; re-register one with its "
                        "workstation_id and secret"
                    )
                workstation_id = f"{WORKSTATION_PREFIX}{uuid.uuid4().hex}"
                salt = secrets.token_urlsafe(32)
                secret = _keyed_secret(key, salt) if key else secrets.token_urlsafe(32)
                record = {
                    "id": workstation_id,
                    "name": name,
                    "owner_claim": claim,
                    "owner_key": _sha(claim),
                    "owner": person,
                    "secret_sha256": _sha(secret),
                    "association_key": secrets.token_urlsafe(32),
                    "client": client,
                    "connection_id": "",
                    "connected_at": 0.0,
                    "last_seen_at": 0.0,
                    "repositories_json": "[]",
                    "capacity_free": -1,
                    "capacity_total": -1,
                    "created_at": now,
                    "registered_at": now,
                }
                self.db.execute(
                    f"INSERT INTO registry_workstations ({_W}) "
                    f"VALUES ({', '.join('?' * len(_W_COLUMNS))})",
                    tuple(record[c] for c in _W_COLUMNS),
                )
                if key:
                    self.db.execute(
                        "INSERT INTO registry_workstation_registration_keys "
                        "(key_sha256, owner_key, workstation_id, salt, created_at, closed_at) "
                        "VALUES (?, ?, ?, ?, ?, 0)",
                        (key_sha256, _sha(claim), workstation_id, salt, now),
                    )
        result = self.registration_response(workstation_id, name, person, secret)
        if key:
            result["registration"] = "created"
        return result

    def _resume(self, key: str, key_sha256: str, person: str, now: float) -> dict | None:
        """The workstation this owner already registered with ``key``, or None. Writes nothing."""
        found = self.db.execute(
            "SELECT workstation_id, salt, created_at, closed_at "
            "FROM registry_workstation_registration_keys WHERE key_sha256 = ?",
            (key_sha256,),
        )
        if not found:
            return None
        workstation_id, salt, created_at, closed_at = found[0]
        row = self._get(workstation_id)
        if row is None:
            raise RegistryError("the workstation registered with this key no longer exists")
        secret = ""
        if not float(closed_at) and now - float(created_at) < REGISTRATION_KEY_SECONDS:
            candidate = _keyed_secret(key, salt)
            if hmac.compare_digest(row["secret_sha256"], _sha(candidate)):
                secret = candidate
        result = self.registration_response(workstation_id, row["name"], person, secret)
        result["registration"] = "resumed" if secret else "closed"
        return result

    def _close_registration_key(self, workstation_id: str) -> None:
        """Under the lock: from now on the key names the workstation but gives no secret."""
        self.db.execute(
            "UPDATE registry_workstation_registration_keys SET closed_at = ? "
            "WHERE workstation_id = ? AND closed_at = 0",
            (self.clock(), workstation_id),
        )

    @staticmethod
    def registration_response(workstation_id: str, name: str, person: str, secret: str) -> dict:
        result = {
            "workstation_id": workstation_id,
            "name": name,
            "owner": person,
            "checkin_interval_seconds": CHECKIN_INTERVAL_SECONDS,
            "inactive_after_seconds": INACTIVE_AFTER_SECONDS,
            "stream_path": "/mcp/workstation-stream",
        }
        if secret:
            result["secret"] = secret
        return result

    def rotate_credentials(self, row: dict) -> str:
        """Rotate under the network write lock after recovery authorization."""
        secret = secrets.token_urlsafe(32)
        self._drop_connection(row)
        self._close_registration_key(row["id"])
        self.db.execute(
            "UPDATE registry_workstations SET secret_sha256 = ?, association_key = ?, "
            "connection_id = '', "
            "connected_at = 0, last_seen_at = 0, repositories_json = '[]', "
            "capacity_free = -1, capacity_total = -1 WHERE id = ?",
            (_sha(secret), secrets.token_urlsafe(32), row["id"]),
        )
        return secret

    def connect(self, actor: Actor, workstation_id: Any, secret: Any) -> dict:
        """Open the workstation's one live connection, replacing any older one."""
        connection_id = f"c-{uuid.uuid4().hex}"
        with self.net._locked():
            row = self._held(actor, workstation_id, secret)
            now = self.clock()
            if row["connection_id"]:
                self._drop_connection(row, row["connection_id"])
            self._close_registration_key(row["id"])
            # What the last connection advertised is forgotten: the new one
            # checks in at once, and a start is refused until it has.
            self.db.execute(
                "UPDATE registry_workstations SET connection_id = ?, connected_at = ?, "
                "last_seen_at = ?, repositories_json = '[]', capacity_free = -1, "
                "capacity_total = -1 WHERE id = ?",
                (connection_id, now, now, row["id"]),
            )
            row = {**row, "connection_id": connection_id, "last_seen_at": now}
            awaiting = [
                str(r[0])
                for r in self.db.execute(
                    "SELECT id FROM registry_workstation_starts WHERE workstation_id = ? "
                    "AND status IN ('claimed', 'unconfirmed') ORDER BY created_at, id",
                    (row["id"],),
                )
            ]
        # A stream holding the older connection must notice at once.
        self.net.notifier.notify(notify_key(row["id"]))
        return {
            "workstation_id": row["id"],
            "connection_id": connection_id,
            "association": self.association(row, now),
            "awaiting_outcome": awaiting,
        }

    def _drop_connection(self, row: dict, connection_id: str | None = None) -> None:
        """Under the lock: expire unclaimed requests for a revoked connection or box."""
        clause = "" if connection_id is None else " AND connection_id = ?"
        params = (row["id"],) if connection_id is None else (row["id"], connection_id)
        for raw in self.db.execute(
            f"SELECT {_R} FROM registry_workstation_starts WHERE workstation_id = ? "
            f"AND status = 'pending'{clause}",
            params,
        ):
            self._finish(self._r(raw), "expired", code="disconnected", workstation=row)

    def disconnect(self, workstation_id: str, connection_id: str) -> None:
        """The stream ended. Unclaimed requests bound to it expire now."""
        with self.net._locked():
            row = self._get(workstation_id)
            if row is None:
                return
            self._drop_connection(row, connection_id)
            if row["connection_id"] == connection_id:
                self.db.execute(
                    "UPDATE registry_workstations SET connection_id = '' "
                    "WHERE id = ? AND connection_id = ?",
                    (workstation_id, connection_id),
                )

    def _current(self, workstation_id: str, connection_id: str) -> dict:
        row = self._get(workstation_id)
        if row is None or not connection_id or row["connection_id"] != connection_id:
            raise ConnectionReplaced("this workstation connection was replaced by a newer one")
        return row

    def checkin(self, workstation_id: str, connection_id: str, frame: dict) -> dict:
        """One check-in. Stamps this server's clock; replaces what the frame carries.

        A ``headroom`` report that does not validate is refused in the reply,
        and the last good one is kept. The check-in still counts.
        """
        changes: dict[str, Any] = {}
        if "repositories" in frame:
            changes["repositories_json"] = json.dumps(
                parse_repositories(frame["repositories"]), separators=(",", ":")
            )
        if "capacity" in frame:
            changes["capacity_free"], changes["capacity_total"] = parse_capacity(frame["capacity"])
        report: dict | None = None
        reply: dict[str, Any] = {}
        if "headroom" in frame:
            try:
                report = workstation_pool.parse_report(frame["headroom"])
                reply["headroom"] = {"accepted": True}
            except workstation_pool.ReportRefused as exc:
                reply["headroom"] = {"accepted": False, "error": str(exc)}
        with self.net._locked():
            row = self._current(workstation_id, connection_id)
            now = self.clock()
            changes["last_seen_at"] = now
            self.db.execute(
                f"UPDATE registry_workstations SET {', '.join(f'{c} = ?' for c in changes)} "
                "WHERE id = ? AND connection_id = ?",
                (*changes.values(), workstation_id, connection_id),
            )
            if report is not None:
                workstation_pool.store_report(self, workstation_id, report, now)
        return {
            **reply,
            "association": self.association(row, now),
            "checkin_interval_seconds": CHECKIN_INTERVAL_SECONDS,
            "inactive_after_seconds": INACTIVE_AFTER_SECONDS,
        }

    def stream_poll(self, workstation_id: str, connection_id: str, exclude: set[str]) -> dict:
        """One stream step: is the connection current, and what is waiting for it.

        A request is offered without its message, which the
        workstation gets when its claim is accepted.
        """
        with self.net.polling():
            self.expire_stale()
            row = self._current(workstation_id, connection_id)
            now = self.clock()
            offers = []
            for raw in self.db.execute(
                f"SELECT {_R} FROM registry_workstation_starts WHERE workstation_id = ? "
                "AND connection_id = ? AND status = 'pending' AND expires_at > ? "
                "ORDER BY created_at, id",
                (workstation_id, connection_id, now),
            ):
                request = self._r(raw)
                if request["id"] not in exclude:
                    offers.append(
                        {
                            "id": request["id"],
                            "repository": request["repository"],
                            "requested_by": request["requester"],
                            "expires_at": request["expires_at"],
                        }
                    )
            return {"offers": offers, "online": self._online(row, now)}

    # ── association ───────────────────────────────────────────────────

    def association(self, row: dict, now: float) -> dict:
        """A short-lived token a session presents to be listed under this workstation."""
        expires = int(now + ASSOCIATION_TTL_SECONDS)
        return {
            "token": f"{ASSOCIATION_PREFIX}.{row['id']}.{expires}.{self._signature(row, expires)}",
            "expires_at": expires,
        }

    @staticmethod
    def _signature(row: dict, expires: int) -> str:
        return hmac.new(
            row["association_key"].encode("utf-8"),
            f"{row['id']}.{expires}".encode(),
            hashlib.sha256,
        ).hexdigest()

    def verified_workstation(self, token: Any, *, current_id: str = "") -> str:
        """The workstation an association token was issued for, or ``""``.

        An expired, malformed or forged token names no workstation. A session
        that presents one still registers, as an unverified session.
        During renewal a cached token for a recovered workstation can retain
        an existing link to that same workstation while the agent refreshes it.
        """
        if not isinstance(token, str):
            return ""
        parts = token.strip().split(".")
        if len(parts) != 4 or parts[0] != ASSOCIATION_PREFIX or not parts[2].isdigit():
            return ""
        expires = int(parts[2])
        row = self._get(parts[1])
        if row is None:
            return ""
        if expires > self.clock() and hmac.compare_digest(self._signature(row, expires), parts[3]):
            return row["id"]
        if current_id == row["id"] and self.db.execute(
            "SELECT 1 FROM registry_workstation_recovery_bindings WHERE workstation_id = ?",
            (current_id,),
        ):
            return current_id
        return ""

    def verified_launch(self, request_id: Any, workstation_id: str, session_id: str) -> str:
        """The start request a session says launched it, if that workstation claimed it."""
        if not workstation_id or not isinstance(request_id, str) or not request_id.strip():
            return ""
        request = self._get_request(request_id.strip())
        if (
            request is None
            or request["workstation_id"] != workstation_id
            or request["session_id"] not in ("", session_id)
            or request["status"] not in ("claimed", "unconfirmed", "started", "partial")
        ):
            return ""
        return request["id"]

    # ── directory ─────────────────────────────────────────────────────

    def machine_links(self, members: set[str]) -> dict[str, tuple[str, str]]:
        """Each recovered machine's workstation id and owner, keyed by the machine's digest.

        Recovery wrote the binding after checking the machine's signed identity
        and its owner (``workstation_recovery.py``). A machine that never
        completed recovery is not here.
        """
        return {
            machine: (workstation_id, self._owner({"owner_claim": claim}, members))
            for machine, workstation_id, claim in self.db.execute(
                "SELECT b.machine_sha256, w.id, w.owner_claim "
                "FROM registry_workstation_recovery_bindings b "
                "JOIN registry_workstations w ON w.id = b.workstation_id"
            )
        }

    def directory(self, viewer: str, *, is_admin: bool) -> list[dict]:
        """Every registered workstation, with whether ``viewer`` may start a session on it.

        ``viewer`` is a signed-in dashboard username. What a workstation
        advertises (repositories, capacity) is shown only to someone who may
        start a session on it. ``can_manage`` says who may open its accounts
        and reserve (``workstation_pool.py``); neither is in this list.
        """
        self.expire_stale()
        dedicated = workstation_pool.dedicated_workstations()
        members = self.net.members()
        now = self.clock()
        items = []
        for raw in self.db.execute(f"SELECT {_W} FROM registry_workstations ORDER BY name, id"):
            row = self._w(raw)
            owner = self._owner(row, members)
            may = bool(is_admin or (viewer and viewer == owner))
            connected = self._connected(row, now)
            free, total = int(row["capacity_free"]), int(row["capacity_total"])
            items.append(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "owner": owner,
                    "client": row["client"],
                    "status": "online" if self._online(row, now) else "inactive",
                    "connected": connected,
                    "last_seen_at": row["last_seen_at"],
                    "registered_at": row["registered_at"],
                    "can_start": may and connected,
                    "start_blocked": "" if may and connected else "offline" if may else "not_owner",
                    "repositories": json.loads(row["repositories_json"]) if may else [],
                    "capacity": {"free": free, "total": total} if may and free >= 0 else None,
                    "can_manage": may,
                    "dedicated": row["id"] in dedicated,
                }
            )
        return items

    # ── start requests ────────────────────────────────────────────────

    def _finish(
        self,
        request: dict,
        status: str,
        *,
        code: str = "",
        reason: str = "",
        session_id: str = "",
        workstation: dict | None = None,
        event: str = "",
    ) -> None:
        """Under the lock: settle a request, clear its message and audit it."""
        session_id = request["session_id"] or session_id
        now = self.clock()
        self.db.execute(
            "UPDATE registry_workstation_starts SET status = ?, code = ?, reason = ?, "
            "session_id = ?, finished_at = ?, message = '' WHERE id = ? AND status = ?",
            (status, code, reason, session_id, now, request["id"], request["status"]),
        )
        self._audit(
            event or status,
            request=request,
            workstation=workstation or self._get(request["workstation_id"]),
            outcome=status,
            code=code,
            session_id=session_id,
        )

    def expire_stale(self) -> None:
        """Expire unclaimed requests past their deadline or connection, and mark
        long-unanswered claims as not confirmed. Takes the write lock only when
        something is due."""
        now = self.clock()
        due = self.db.execute(
            "SELECT 1 FROM registry_workstation_starts WHERE status = 'pending' "
            "OR (status = 'claimed' AND claimed_at <= ?) LIMIT 1",
            (now - UNCONFIRMED_AFTER_SECONDS,),
        )
        prune = now - self._pruned_at >= PRUNE_INTERVAL_SECONDS
        if not due and not prune:
            return
        with self.net._locked():
            now = self.clock()
            for raw in self.db.execute(
                f"SELECT {_R} FROM registry_workstation_starts WHERE status = 'pending'"
            ):
                request = self._r(raw)
                row = self._get(request["workstation_id"])
                if (
                    row is None
                    or row["connection_id"] != request["connection_id"]
                    or not self._online(row, now)
                ):
                    self._finish(request, "expired", code="disconnected", workstation=row)
                elif request["expires_at"] <= now:
                    self._finish(request, "expired", code="not_claimed", workstation=row)
            for raw in self.db.execute(
                f"SELECT {_R} FROM registry_workstation_starts WHERE status = 'claimed' "
                "AND claimed_at <= ?",
                (now - UNCONFIRMED_AFTER_SECONDS,),
            ):
                self._finish(self._r(raw), "unconfirmed", code="not_confirmed")
            if prune:
                self._pruned_at = now
                self.db.execute(
                    "DELETE FROM registry_workstation_starts WHERE status NOT IN "
                    "('pending', 'claimed') AND created_at < ?",
                    (now - RETENTION_SECONDS,),
                )

    def submit(
        self,
        requester: str,
        *,
        is_admin: bool,
        workstation_id: str,
        repository: Any,
        message: Any,
        request_id: Any,
    ) -> dict:
        """Ask a workstation to start a session. Idempotent on ``request_id``.

        ``requester`` is the signed-in dashboard username and ``is_admin`` that
        account's administrator flag, both from the dashboard session.
        """
        from mira.registry.agent_network import MAX_BODY

        requester = (requester or "").strip()
        if not requester:
            raise StartRefused("forbidden", "sign in to start a session", 403)
        if not isinstance(request_id, str) or not _REQUEST_ID.match(request_id):
            raise StartRefused(
                "invalid_request",
                "request_id must be 1-200 characters of letters, digits, '.', '_', ':' or '-'",
            )
        if not isinstance(repository, str) or not _REPOSITORY.match(repository):
            raise StartRefused("invalid_request", "choose a repository")
        if not isinstance(message, str) or not message.strip():
            raise StartRefused("invalid_request", "a message is required")
        if len(message) > MAX_BODY:
            raise StartRefused(
                "invalid_request", f"the message is longer than {MAX_BODY} characters"
            )
        content = _sha(json.dumps([workstation_id, repository, message], separators=(",", ":")))
        self.expire_stale()
        refused: StartRefused | None = None
        row: dict | None = None
        try:
            with self.net._locked():
                now = self.clock()
                existing = self._requested(requester, request_id, content)
                if existing is not None:
                    return self.public_request(existing)
                row = self._get(workstation_id)
                refused = self._refusal(row, requester, is_admin, repository, now)
                if refused is None:
                    assert row is not None
                    request = {
                        "id": f"{REQUEST_PREFIX}{uuid.uuid4().hex}",
                        "client_request_id": request_id,
                        "requester": requester,
                        "requester_key": _sha(requester),
                        "workstation_id": row["id"],
                        "connection_id": row["connection_id"],
                        "repository": repository,
                        "message": message,
                        "content_sha256": content,
                        "status": "pending",
                        "code": "",
                        "reason": "",
                        "session_id": "",
                        "created_at": now,
                        "claimed_at": 0.0,
                        "finished_at": 0.0,
                        "expires_at": now + START_CLAIM_SECONDS,
                    }
                    self.db.execute(
                        f"INSERT INTO registry_workstation_starts ({_R}) "
                        f"VALUES ({', '.join('?' * len(_R_COLUMNS))})",
                        tuple(request[c] for c in _R_COLUMNS),
                    )
                    self._audit("submitted", request=request, workstation=row)
        except Exception as exc:
            from mira.registry.db import is_unique_violation

            # A concurrent repeat with the same request_id inserted first.
            if not is_unique_violation(exc):
                raise
            existing = self._requested(requester, request_id, content)
            if existing is None:
                raise
            return self.public_request(existing)
        if refused is not None:
            with self.net._locked():
                self._audit(
                    "refused",
                    workstation=row,
                    requester=requester,
                    repository=repository,
                    outcome="refused",
                    code=refused.code,
                )
            raise refused
        self.net.notifier.notify(notify_key(request["workstation_id"]))
        return self.public_request(request)

    def dismiss_missing(
        self, requester: str, *, is_admin: bool, workstation_id: str, request_id: str
    ) -> dict:
        """Resolve a lost submission under the same write lock as submit.

        An accepted start always wins. Otherwise reserve the caller's key as
        expired so a delayed POST cannot enqueue work after the UI unlocks.
        """
        requester = requester.strip()
        if not requester or not _REQUEST_ID.fullmatch(request_id):
            raise StartRefused("invalid_request", "invalid requester or request_id")
        with self.net._locked():
            existing = self._requested(requester, request_id)
            if existing is not None:
                if existing["workstation_id"] != workstation_id:
                    raise StartRefused(
                        "request_id_reused", "key belongs to another workstation", 409
                    )
                return self.public_request(existing)
            row = self._get(workstation_id)
            if row is None or not self._may_start(row, requester, is_admin, self.net.members()):
                raise StartRefused("forbidden", "cannot dismiss starts here", 403)
            now = self.clock()
            rid = f"{REQUEST_PREFIX}{uuid.uuid4().hex}"
            self.db.execute(
                "INSERT INTO registry_workstation_starts "
                "(id, client_request_id, requester, requester_key, workstation_id, "
                "connection_id, repository, message, content_sha256, status, code, "
                "created_at, finished_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, '', '', '', '', 'expired', 'dismissed', ?, ?, ?)",
                (rid, request_id, requester, _sha(requester), workstation_id, now, now, now),
            )
            expired = self._get_request(rid)
            assert expired is not None
            self._audit(
                "expired", request=expired, workstation=row, outcome="expired", code="dismissed"
            )
            return self.public_request(expired)

    def _requested(
        self, requester: str, request_id: str, content: str | None = None
    ) -> dict | None:
        rows = self.db.execute(
            f"SELECT {_R} FROM registry_workstation_starts "
            "WHERE requester_key = ? AND requester = ? AND client_request_id = ?",
            (_sha(requester), requester, request_id),
        )
        if not rows:
            return None
        existing = self._r(rows[0])
        if existing["status"] == "expired" and existing["code"] == "dismissed":
            return existing
        if content is not None and existing["content_sha256"] != content:
            raise StartRefused(
                "request_id_reused", "request_id was already used for another request", 409
            )
        return existing

    def _may_start(self, row: dict, requester: str, is_admin: bool, members: set[str]) -> bool:
        return bool(is_admin or (requester and requester == self._owner(row, members)))

    def _refusal(
        self, row: dict | None, requester: str, is_admin: bool, repository: str, now: float
    ) -> StartRefused | None:
        """Why a submission is refused, or ``None``. Rights are checked first."""
        if row is None:
            return StartRefused("workstation_not_found", "no such workstation", 404)
        if not self._may_start(row, requester, is_admin, self.net.members()):
            return StartRefused(
                "forbidden",
                "only the workstation's owner and administrators can start a session on it",
                403,
            )
        if not self._connected(row, now):
            return StartRefused("workstation_offline", "the workstation is not connected", 409)
        advertised = {r["key"]: r for r in json.loads(row["repositories_json"])}
        chosen = advertised.get(repository)
        if chosen is None:
            return StartRefused(
                "repository_unknown", "the workstation does not offer that repository", 400
            )
        if not chosen["available"]:
            return StartRefused(
                "repository_unavailable",
                chosen["reason"] or "that repository is not available on the workstation",
                409,
            )
        if int(row["capacity_free"]) == 0:
            return StartRefused(
                "capacity_exhausted", "the workstation has no free session slot", 409
            )
        open_requests = self.db.execute(
            "SELECT COUNT(*) FROM registry_workstation_starts WHERE workstation_id = ? "
            "AND status IN ('pending', 'claimed')",
            (row["id"],),
        )[0][0]
        if int(open_requests) >= MAX_OPEN_REQUESTS_PER_WORKSTATION:
            return StartRefused(
                "too_many_requests", "the workstation has too many starts in progress", 429
            )
        return None

    def request(self, viewer: str, *, is_admin: bool, request_id: str) -> dict:
        """One start request, for its requester or an administrator."""
        from mira.registry.model import NotFound

        self.expire_stale()
        # A lost POST reply leaves only the caller's idempotency key. Even
        # administrators look up client keys in their own namespace.
        if request_id.startswith("client:"):
            row = self._requested(viewer, request_id.removeprefix("client:"))
        else:
            row = self._get_request(request_id)
        if row is None or not (is_admin or (viewer and viewer == row["requester"])):
            raise NotFound(f"no start request {request_id}")
        return self.public_request(row)

    def claim(self, workstation_id: str, connection_id: str, request_id: Any) -> dict:
        """The workstation takes a request. Rights are checked again here.

        Returns ``{"ok": True, "request": {...with the message}}`` or
        ``{"ok": False, "code", "error"}``. Repeating a claim on the same
        connection returns the request again.
        """

        def refuse(code: str, error: str) -> dict:
            echoed = request_id if isinstance(request_id, str) else None
            return {"ok": False, "request_id": echoed, "code": code, "error": error}

        if not isinstance(request_id, str):
            return refuse("unknown_request", "request_id must be a string")
        # Dashboard I/O must not stall all network writes. Re-read the
        # connection and request under the lock after taking this snapshot.
        try:
            admins = self.admins()
        except Exception:
            raise RegistryError("cannot check administrator access; retry the claim") from None
        with self.net._locked():
            row = self._current(workstation_id, connection_id)
            now = self.clock()
            request = self._get_request(request_id)
            if request is None or request["workstation_id"] != workstation_id:
                return refuse("unknown_request", "no such start request for this workstation")
            again = request["status"] == "claimed" and request["connection_id"] == connection_id
            if request["status"] != "pending" and not again:
                return refuse(request["status"], "this start request is no longer waiting")
            if not again:
                if request["connection_id"] != connection_id:
                    self._finish(request, "expired", code="disconnected", workstation=row)
                    return refuse("expired", "this start request was bound to an older connection")
                if request["expires_at"] <= now:
                    self._finish(request, "expired", code="not_claimed", workstation=row)
                    return refuse("expired", "this start request expired")
                requester = request["requester"]
                members = self.net.members()
                is_admin = requester in admins
                if not (
                    (is_admin or requester in members)
                    and self._may_start(row, requester, is_admin, members)
                ):
                    self._finish(
                        request, "failed", code="forbidden", workstation=row, event="claim_refused"
                    )
                    return refuse("forbidden", "the requester may no longer start a session here")
                self.db.execute(
                    "UPDATE registry_workstation_starts SET status = 'claimed', claimed_at = ? "
                    "WHERE id = ? AND status = 'pending'",
                    (now, request["id"]),
                )
                self._audit("claimed", request=request, workstation=row)
        return {
            "ok": True,
            "request_id": request["id"],
            "request": {
                "id": request["id"],
                "repository": request["repository"],
                "message": request["message"],
                "requested_by": request["requester"],
            },
        }

    def outcome(self, workstation_id: str, connection_id: str, frame: dict) -> dict:
        """The workstation reports what happened to a request it claimed.

        The first outcome is kept; a repeat returns the stored one. It is
        accepted on any of the workstation's connections, so an outcome lost
        with one connection can be reported again on the next.
        """
        from mira.registry.agent_network import _address

        request_id = frame.get("request_id")
        outcome = frame.get("outcome")
        if not isinstance(request_id, str):
            raise RegistryError("request_id must be a string")
        if outcome not in OUTCOMES:
            raise RegistryError(f"outcome must be one of {', '.join(OUTCOMES)}")
        session_id = "" if outcome == "failed" else _address(frame.get("session_id"))
        code = frame.get("code") or ""
        if not isinstance(code, str) or (code and not _CODE.match(code)):
            raise RegistryError("code is a short lowercase identifier")
        code = code or {"failed": "launch_failed", "partial": "message_failed"}.get(outcome, "")
        reason = _string(frame.get("reason"), "reason", MAX_REASON)
        with self.net._locked():
            self._current(workstation_id, connection_id)
            request = self._get_request(request_id)
            if request is None or request["workstation_id"] != workstation_id:
                raise RegistryError("no such start request for this workstation")
            if request["status"] in ("claimed", "unconfirmed"):
                if request["session_id"] and session_id != request["session_id"]:
                    raise RegistryError("outcome does not match the registered session")
                # A common word can match a legitimate failure reason. Keep the
                # structured outcome even when the text overlaps the prompt
                # or the prompt has already been erased and cannot be checked.
                if not request["message"] or _echoes_prompt(request["message"], reason):
                    reason = ""
                self._finish(request, outcome, code=code, reason=reason, session_id=session_id)
            elif request["status"] not in OUTCOMES:
                raise RegistryError("this start request was not claimed")
            stored = self._get_request(request_id)
        assert stored is not None
        return {
            "request_id": stored["id"],
            "status": stored["status"],
            "session_id": stored["session_id"],
        }


def notify_key(workstation_id: str) -> str:
    """The notifier key that wakes a workstation's stream. No session address has a space."""
    return f"workstation {workstation_id}"


# ── MCP tools ─────────────────────────────────────────────────────────

_STR = {"type": "string"}
TOOLS = [
    {
        "name": "register_workstation",
        "description": (
            "Register this machine as a workstation so it is listed on the Agents page even "
            "with no session running. The owner comes from your token. The first call returns "
            "a secret once: store it, and pass workstation_id and secret after a restart to "
            "keep the same workstation. If the first reply may get lost, save a random "
            "registration_key first and send it on every call without an id: a retry returns the "
            "same workstation. Then open /mcp/workstation-stream and check in."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "The name people see."},
                "workstation_id": _STR,
                "secret": _STR,
                "registration_key": {
                    "type": "string",
                    "description": (
                        "Optional: 43-128 random characters of A-Z a-z 0-9 _ -, saved before the "
                        "first call and kept private like the secret."
                    ),
                },
                "client": {"type": "string", "description": "The program registering it."},
            },
            "required": ["name"],
        },
    }
]
TOOL_NAMES = frozenset(t["name"] for t in TOOLS)


def call_tool(name: str, args: dict, actor: Actor) -> dict:
    from mira.registry.agent_network import get_network

    if name == "register_workstation":
        return get_network().workstations.register(actor, args)
    raise RegistryError(f"unknown tool {name}")
