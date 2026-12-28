"""Proof of use and measured values sent to the Roadmap.

Two tools on ``/mcp`` and two ``POST`` routes over the same functions, for agents
and for feeds that run with an agent API key. Each call is stored whole or not at
all. A call names its ``batch``, so a retry changes nothing even after a later
call corrected what the first one stored.

Who may send is one rule, in ``check_sender``. See ``docs/roadmap.md``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
from collections.abc import Callable
from datetime import date, datetime
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from mira.registry import github_access
from mira.registry import roadmap_read as rr
from mira.registry.agent_keys import repo_allowed
from mira.registry.auth import AuthError, ReceiveOnlyToken, verify_header
from mira.registry.busy import RegistryBusy
from mira.registry.model import Actor, Forbidden, NotFound, RegistryError
from mira.registry.roadmap_import import _UNSTORABLE, LOCK_KEY, LOCK_WAIT_SECONDS

logger = logging.getLogger(__name__)

PROOF_PATH = "/api/registry/roadmap-proof"
VALUES_PATH = "/api/registry/roadmap-values"
MAX_RECORDS = 500
MAX_TEXT = 200
MAX_USES = 1_000_000_000
MAX_CLOCK_SKEW_SECONDS = 300

router = APIRouter()


def check_sender(claims: dict | None, repo: object) -> None:
    """Who may send proof and values: a token whose ``repos`` covers ``repo``.

    The release report's rule. No agent session and no person of the roadmap is
    needed. Change the rule here; both write paths call this.
    """
    if not claims or "repos" not in claims:
        raise Forbidden("This token is not scoped to any repository")
    if not isinstance(repo, str) or not repo_allowed(claims["repos"], repo):
        raise Forbidden("This token may not send for that repository; pass repo as owner/name")


# ── the records ──────────────────────────────────────────────────────


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RegistryError(f"{where} is required")
    value = value.strip()
    if len(value) > MAX_TEXT or _UNSTORABLE.search(value) or rr.HIDDEN in value:
        raise RegistryError(f"{where} must be plain text of at most {MAX_TEXT} characters")
    return value


def _records(args: dict, fields: tuple[str, ...]) -> list[dict]:
    records = args.get("records")
    if not isinstance(records, list) or not 0 < len(records) <= MAX_RECORDS:
        raise RegistryError(f"records must be a list of 1 to {MAX_RECORDS}")
    for i, row in enumerate(records):
        if not isinstance(row, dict) or set(row) != set(fields):
            raise RegistryError(f"records[{i}] takes exactly {', '.join(fields)}")
    return records


def _week(value: Any, where: str, today: date) -> str:
    text = _text(value, where)
    try:
        day = date.fromisoformat(text)
    except ValueError:
        day = None
    if day is None or day.isoformat() != text or day.weekday():
        raise RegistryError(f"{where} must be the week's Monday as YYYY-MM-DD")
    if day > today:
        raise RegistryError(f"{where} is a week that has not started")
    return text


def _count(value: Any, where: str) -> int:
    if type(value) is not int or not 0 <= value <= MAX_USES:
        raise RegistryError(f"{where} must be a whole number of uses, 0 or more")
    return value


def _value(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise RegistryError(f"{where} must be a number")
    if not (abs(value) < 1e15 and math.isfinite(value)):
        raise RegistryError(f"{where} must be a number")
    return float(value)


def _time(value: Any, where: str, now: float) -> float:
    try:
        moment = datetime.fromisoformat(_text(value, where).replace("Z", "+00:00"))
        if moment.tzinfo is None:
            raise ValueError
        stamp = moment.timestamp()
    except (ValueError, OverflowError):
        raise RegistryError(f"{where} must be an ISO-8601 time with its offset") from None
    if not 0 < stamp <= now + MAX_CLOCK_SKEW_SECONDS:
        raise RegistryError(f"{where} must be a time that has passed")
    return stamp


class _Feed:
    """One call in progress: the roadmap, the sender and what changed."""

    def __init__(self, view: rr.View, actor: Actor, now: float, via: str) -> None:
        self.view, self.db, self.now, self.via, self.actor = view, view.db, now, via, actor
        self.tally = {"stored": 0, "unchanged": 0, "ignored": 0}
        # subject row id -> (what the changed records held, what they hold)
        self.changes: dict[str, tuple[dict, dict]] = {}

    def changed(self, subject: str, name: str, old: Any, new: Any) -> None:
        before, after = self.changes.setdefault(subject, ({}, {}))
        # Only what was stored before the call, not a value set earlier in it.
        if old is not None and name not in after:
            before[name] = old
        after[name] = new
        self.tally["stored"] += 1

    def log(self, action: str) -> None:
        """One history row for each item or initiative the call changed."""
        owner = self.actor.owner.strip()
        person = next((p for p in self.view.people if p.casefold() == owner.casefold()), owner)
        for subject, (before, after) in self.changes.items():
            self.db.execute(
                "INSERT INTO roadmap_events (id, roadmap_id, subject_id, action, person, agent, "
                "session_id, via, reason, decision_id, before_json, after_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '', ?, ?, ?)",
                [
                    f"rde_{uuid4().hex[:12]}",
                    self.view.id,
                    subject,
                    action,
                    person or self.actor.sub,
                    self.actor.sub,
                    self.actor.session,
                    self.via,
                    json.dumps(before, sort_keys=True),
                    json.dumps(after, sort_keys=True),
                    self.now,
                ],
            )


def _proof(f: _Feed, args: dict) -> None:
    listed = {b.casefold(): b for b in f.view.brands}
    seen: set[str] = set()
    for i, row in enumerate(_records(args, ("item", "brand", "week", "count", "source"))):
        at = f"records[{i}]"
        item = _text(row["item"], f"{at}.item")
        if item not in f.view.rm.items:
            raise NotFound(f"{at}: no item {item!r}")
        brand = _text(row["brand"], f"{at}.brand")
        if listed:
            if brand.casefold() not in listed:
                raise RegistryError(f"{at}.brand is not one of the roadmap's brands")
            brand = listed[brand.casefold()]
        week = _week(row["week"], f"{at}.week", f.view.today)
        uses = _count(row["count"], f"{at}.count")
        source = _text(row["source"], f"{at}.source")
        item_id = f.view.item_ids[item]
        key = json.dumps([item_id, brand.casefold(), week, source])
        row_id = f"rdp_{hashlib.sha256(key.encode()).hexdigest()[:32]}"
        if row_id in seen:
            raise RegistryError(f"{at} repeats an item, brand, week and source of this batch")
        seen.add(row_id)
        found = f.db.execute("SELECT uses FROM roadmap_proofs WHERE id = ?", [row_id])
        if found and found[0][0] == uses:
            f.tally["unchanged"] += 1
            continue
        sent = [uses, f.now, f.actor.sub, f.actor.owner]
        if found:
            f.db.execute(
                "UPDATE roadmap_proofs SET uses = ?, seen_at = ?, sender = ?, sender_owner = ? "
                "WHERE id = ?",
                [*sent, row_id],
            )
        else:
            f.db.execute(
                "INSERT INTO roadmap_proofs (uses, seen_at, sender, sender_owner, id, item_id, "
                "used_by, week_on, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [*sent, row_id, item_id, brand, week, source],
            )
        f.changed(
            item_id,
            f"{json.dumps(brand, ensure_ascii=False)}, week of {week}, "
            f"{json.dumps(source, ensure_ascii=False)}",
            found[0][0] if found else None,
            uses,
        )
    f.log("proof of use")


def _values(f: _Feed, args: dict) -> None:
    rm = f.view.rm
    seen: set[tuple[str, float]] = set()
    for i, row in enumerate(_records(args, ("initiative", "value", "at", "source"))):
        at = f"records[{i}]"
        key = _text(row["initiative"], f"{at}.initiative")
        if key not in f.view.initiative_ids:
            raise NotFound(f"{at}: no initiative {key!r}")
        if rm.children.get(key) or rm.initiatives[key].measure is None:
            raise RegistryError(f"{at}: initiative {key!r} has no measure")
        number = _value(row["value"], f"{at}.value")
        stamp = _time(row["at"], f"{at}.at", f.now)
        source = _text(row["source"], f"{at}.source")
        day = datetime.fromtimestamp(stamp, f.view.zone).date().isoformat()
        initiative_id = f.view.initiative_ids[key]
        if (initiative_id, stamp) in seen:
            raise RegistryError(f"{at} repeats an initiative and time of this batch")
        seen.add((initiative_id, stamp))
        found = f.db.execute(
            "SELECT id, measured_value, source, measured_at FROM roadmap_measure_values "
            "WHERE initiative_id = ? AND measured_on = ?",
            [initiative_id, day],
        )
        if found:
            row_id, old, old_source, old_stamp = found[0]
            if stamp < old_stamp:
                f.tally["ignored"] += 1
                continue
            if stamp == old_stamp:
                if (number, source) != (old, old_source):
                    raise RegistryError(f"{at}.at already holds another value or source")
                f.tally["unchanged"] += 1
                continue
        sent = [number, source, stamp, f.now, f.actor.sub, f.actor.owner]
        if found:
            f.db.execute(
                "UPDATE roadmap_measure_values SET measured_value = ?, source = ?, "
                "measured_at = ?, recorded_at = ?, sender = ?, sender_owner = ?, origin = 'api' "
                "WHERE id = ?",
                [*sent, found[0][0]],
            )
        else:
            f.db.execute(
                "INSERT INTO roadmap_measure_values (measured_value, source, measured_at, "
                "recorded_at, sender, sender_owner, id, initiative_id, measured_on, origin) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'api')",
                [*sent, f"rdv_{uuid4().hex[:12]}", initiative_id, day],
            )
        f.changed(initiative_id, day, found[0][1] if found else None, number)
    f.log("measure value")


_ACTIONS: dict[str, Callable[[_Feed, dict], None]] = {
    "record_roadmap_proof": _proof,
    "record_roadmap_value": _values,
}


def _receipt(name: str, args: dict, actor: Actor) -> tuple[str, str, int]:
    """The batch's id for this sender and action, what it holds, and how many records."""
    records = args.get("records")
    batch = _text(args.get("batch"), "batch")
    receipt = json.dumps([actor.sub, actor.owner, name, batch])
    held = json.dumps([str(args.get("roadmap") or ""), records], sort_keys=True)
    return (
        f"rdb_{hashlib.sha256(receipt.encode()).hexdigest()[:32]}",
        hashlib.sha256(held.encode()).hexdigest(),
        len(records) if isinstance(records, list) else 0,
    )


def call_tool(
    reg: Any, name: str, args: dict, actor: Actor, claims: dict | None, via: str = "agent"
) -> dict:
    """Store one batch and say how many records changed. Raises ``RegistryError``."""
    check_sender(claims, args.get("repo"))
    key = str(args.get("roadmap") or "")
    receipt, held, count = _receipt(name, args, actor)
    # The loader's lock: a load and a write never cross, nor do two writes.
    with reg.db.transaction_holding(
        "SELECT pg_advisory_xact_lock(?)", (LOCK_KEY,), seconds=LOCK_WAIT_SECONDS
    ):
        stored = reg.db.execute("SELECT payload FROM roadmap_feed_receipts WHERE id = ?", [receipt])
        if stored:
            if stored[0][0] != held:
                raise RegistryError("batch was already used for other records; send a new one")
            return {"stored": 0, "unchanged": count, "ignored": 0}
        now = reg.clock()
        feed = _Feed(rr.View(reg.db, key, now), actor, now, via)
        _ACTIONS[name](feed, args)
        reg.db.execute(
            "INSERT INTO roadmap_feed_receipts (id, payload, created_at) VALUES (?, ?, ?)",
            [receipt, held, now],
        )
    return feed.tally


# ── the tools ────────────────────────────────────────────────────────

_STR = {"type": "string"}


def _tool(name: str, description: str, record: dict) -> dict:
    records = {
        "type": "array",
        "maxItems": MAX_RECORDS,
        "items": {"type": "object", "properties": record, "required": list(record)},
    }
    return {
        "name": name,
        "description": description
        + " Needs a token scoped to repositories; pass one of them as repo. The batch is "
        "stored whole or not at all. Name each new batch; a retry with the same name "
        "changes nothing.",
        "inputSchema": {
            "type": "object",
            "properties": {"roadmap": _STR, "repo": _STR, "batch": _STR, "records": records},
            "required": ["roadmap", "repo", "batch", "records"],
        },
    }


TOOLS = [
    _tool(
        "record_roadmap_proof",
        "Send proof that staff use roadmap items: the uses of one brand in one week (week is "
        "its Monday). A new count replaces the old one; 0 takes it back.",
        {
            "item": _STR,
            "brand": _STR,
            "week": {"type": "string", "description": "YYYY-MM-DD, a Monday"},
            "count": {"type": "integer"},
            "source": _STR,
        },
    ),
    _tool(
        "record_roadmap_value",
        "Send measured values of initiatives' measures. One value per day is kept, the one "
        "measured latest.",
        {
            "initiative": _STR,
            "value": {"type": "number"},
            "at": {"type": "string", "description": "ISO-8601 time with its offset"},
            "source": _STR,
        },
    ),
]
TOOL_NAMES = frozenset(t["name"] for t in TOOLS)


# ── the routes ───────────────────────────────────────────────────────


def _error(status: int, message: str) -> JSONResponse:
    headers = {"WWW-Authenticate": 'Bearer realm="kory-source"'} if status == 401 else None
    return JSONResponse(status_code=status, content={"error": message}, headers=headers)


async def _post(request: Request, name: str) -> JSONResponse:
    from mira.registry import get_registry
    from mira.review_api.tokens import transport_allowed

    if not transport_allowed(request):
        return _error(403, "Registry tokens require HTTPS")
    try:
        actor, claims = verify_header(request.headers.get("authorization", ""))
    except ReceiveOnlyToken as exc:
        return _error(403, str(exc))
    except AuthError as exc:
        return _error(401, str(exc))
    try:
        actor = await github_access.admit(actor, history=False)
    except github_access.GitHubAccessUnchecked as exc:
        return _error(503, str(exc))
    except github_access.GitHubAccessRefused as exc:
        return _error(403, str(exc))
    try:
        body = await request.json()
    except ValueError:
        return _error(400, "the body must be JSON")
    if not isinstance(body, dict):
        return _error(400, "the body must be a JSON object")
    reg = get_registry()
    if reg is None:
        return _error(503, "The registry is not available")
    try:
        result = await asyncio.to_thread(call_tool, reg, name, body, actor, claims, "api")
    except Forbidden as exc:
        return _error(403, str(exc))
    except NotFound as exc:
        return _error(404, str(exc))
    except RegistryBusy as exc:
        return _error(503, str(exc))
    except RegistryError as exc:
        return _error(400, str(exc))
    logger.info("%s by %s: %s", name, actor.sub, result)
    return JSONResponse(result)


@router.post(PROOF_PATH, tags=["registry"])
async def post_proof(request: Request) -> JSONResponse:
    return await _post(request, "record_roadmap_proof")


@router.post(VALUES_PATH, tags=["registry"])
async def post_values(request: Request) -> JSONResponse:
    return await _post(request, "record_roadmap_value")
