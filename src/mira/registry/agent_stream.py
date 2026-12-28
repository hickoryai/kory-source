"""``/mcp/agent-stream``: the authenticated receive stream for an agent session.

The CLI opens this WebSocket from its own side, so Kory Source can push
messages and interrupts to a session that is idle. The handshake carries:

- ``Authorization: Bearer <registry JWT>`` (the token ``/mcp`` takes, or a
  receive-only token whose ``aud`` is ``auth.STREAM_AUDIENCE``, which works
  here and nowhere else);
- ``X-Kory-Agent-Session``: the session address;
- ``X-Kory-Agent-Lease``: the lease from ``register_agent_session``.

A handshake without a valid token is refused before it is accepted. After it
is accepted, the server sends JSON frames:

- ``{"type": "ready", "session_id", "epoch", "expires_at"}`` once;
- ``{"type": "message", "message": {...}}`` for each unacknowledged message.
  On every new connection all of them are sent again under the same ids, so
  the router must deduplicate by id;
- ``{"type": "heartbeat", "expires_at"}`` when the stream renews the session;
- ``{"type": "ack_result", "message": {...}}`` or ``{"type": "error", ...}``
  in answer to a client frame.

The client sends ``{"type": "ack", "message_id", "outcome": "accepted" |
"rejected", "reason"}`` once its router has taken (or refused) a message, and
may send ``{"type": "ping"}``. Over a receive-only token, an ``ack`` settles
only a message this connection has sent. ``ack_agent_message`` over ``/mcp`` does the
same.

The server closes with 4401 when the token expires (reconnect with a fresh
token), 4409 when a newer registration replaced this lease (this connection is
obsolete), and 4410 when the session ended (register the same address again).
An open stream renews the session, so it stays live while connected.

A caller whose token says it needs GitHub write access (``github_access.py``)
and does not have it gets one ``error`` frame that says why, then 4403, or 1013
when GitHub could not be checked. For that caller 4401 also means the access
is due to be checked again.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from mira import poll_threads
from mira.registry import github_access
from mira.registry.agent_network import (
    RENEW_INTERVAL_SECONDS,
    AgentNetwork,
    SessionEnded,
    SessionFenced,
    get_network,
)
from mira.registry.auth import AuthError, is_receive_only, verify_agent_stream_header
from mira.registry.busy import RegistryBusy
from mira.registry.model import Actor, RegistryError

logger = logging.getLogger(__name__)

router = APIRouter()

STREAM_PATH = "/mcp/agent-stream"
SESSION_HEADER = "x-kory-agent-session"
LEASE_HEADER = "x-kory-agent-lease"
# How often the stream re-checks its lease and the inbox. A send on this
# instance wakes it at once; one on another instance is seen within this time.
POLL_SECONDS = 1.0
HEARTBEAT_SECONDS = RENEW_INTERVAL_SECONDS / 2

CLOSE_TOKEN_EXPIRED = 4401
CLOSE_FORBIDDEN = 4403
CLOSE_REPLACED = 4409
CLOSE_ENDED = 4410
CLOSE_BUSY = 1013  # the standard "try again later"
# Client frames are read into a bounded queue. Answering them never waits for
# the database poll, which runs on its own schedule (a send notification, the
# poll interval or the heartbeat), so pings cannot drive database writes.
# Delivery pauses between messages for waiting client frames, a due heartbeat
# and token expiry. At most FRAME_QUEUE client frames wait to be handled; past
# that the reader stops reading (backpressure) until the loop catches up. Any
# socket write that cannot complete within SEND_TIMEOUT_SECONDS ends the
# stream, so a peer that stops reading cannot hold it (or a waiting reader) open.
FRAME_QUEUE = 32
FRAME_BATCH = 8
SEND_TIMEOUT_SECONDS = 10.0
# A receive-only stream remembers what it delivered so it acknowledges only
# that: every delivered message still queued, plus this many settled ones so a
# repeated ack still gets the stored outcome. Trimmed at each poll.
SETTLED_KEPT = 1000
_DISCONNECTED = object()
_NOT_JSON = object()


class _TokenExpired(Exception):
    """The token expired before or during a write."""


class _Deliveries:
    """What a receive-only stream delivered, so it acknowledges only that.

    ``outstanding`` holds delivered messages not yet known to be settled; a poll
    drops those no longer queued. ``settled`` keeps the ``SETTLED_KEPT`` most
    recently settled ones, in the order this stream learned of it, so a
    repeated ack gets the stored outcome.
    """

    def __init__(self) -> None:
        self.outstanding: set[str] = set()
        self.settled: dict[str, None] = {}

    def __contains__(self, message_id: object) -> bool:
        return isinstance(message_id, str) and (
            message_id in self.outstanding or message_id in self.settled
        )

    def delivered(self, message_id: str) -> None:
        self.outstanding.add(message_id)

    def settle(self, message_id: str) -> None:
        self.outstanding.discard(message_id)
        if message_id in self.settled:
            # A repeated ack keeps its original place, so it cannot evict
            # deliveries settled after it.
            return
        self.settled[message_id] = None
        while len(self.settled) > SETTLED_KEPT:
            del self.settled[next(iter(self.settled))]

    def reconcile(self, queued: set[str]) -> None:
        for message_id in sorted(self.outstanding - queued):
            self.settle(message_id)


def _frame_id(value: Any) -> str | None:
    """A client-sent id safe to echo: a string, or ``None`` for anything else."""
    return value if isinstance(value, str) else None


def _close_for(exc: Exception) -> tuple[int, str]:
    if isinstance(exc, RegistryBusy):
        return CLOSE_BUSY, "busy"
    if isinstance(exc, SessionFenced):
        return CLOSE_REPLACED, "replaced"
    if isinstance(exc, SessionEnded):
        return CLOSE_ENDED, "ended"
    return CLOSE_FORBIDDEN, "forbidden"


async def _handle_frame(
    net: AgentNetwork,
    send: Callable[[dict], Awaitable[None]],
    actor: Actor,
    session_id: str,
    lease: str,
    raw: Any,
    delivered: _Deliveries | None = None,
) -> dict | None:
    """Answer one client frame. Returns the message an ``ack`` settled, if any.

    With ``delivered`` (a receive-only token), an ``ack`` settles only a message
    this connection has sent.
    """
    if not isinstance(raw, dict):
        await send({"type": "error", "error": "frames are JSON objects"})
        return None
    kind = raw.get("type")
    if kind == "ping":
        await send({"type": "pong"})
        return None
    if kind != "ack":
        await send({"type": "error", "error": f"unknown frame type {kind!r}"})
        return None
    message_id = raw.get("message_id")
    if delivered is not None and message_id not in delivered:
        await send(
            {
                "type": "error",
                "message_id": _frame_id(message_id),
                "error": "a receive-only token acknowledges only messages this stream delivered",
            }
        )
        return None
    args = {
        "session_id": session_id,
        "lease": lease,
        "message_id": raw.get("message_id"),
        "outcome": raw.get("outcome"),
        "reason": raw.get("reason"),
    }
    try:
        message = await poll_threads.stream_frame(net.ack, actor, args)
    except (SessionFenced, SessionEnded):
        raise
    except (RegistryError, RegistryBusy) as exc:
        await send({"type": "error", "message_id": _frame_id(message_id), "error": str(exc)})
        return None
    if delivered is not None and message.get("status") != "queued":
        delivered.settle(message["id"])
    await send({"type": "ack_result", "message": message})
    return message


@router.websocket(STREAM_PATH)
async def agent_stream(ws: WebSocket) -> None:
    try:
        actor, claims = verify_agent_stream_header(ws.headers.get("authorization", ""))
    except AuthError:
        await ws.close(code=1008)  # refused before accept: the handshake gets 403
        return
    if "repos" in claims:
        # A repository-scoped credential is for its repositories, not the organization.
        await ws.close(code=1008)
        return
    try:
        actor = await github_access.admit(actor, history=False)
    except github_access.GitHubAccessRefused as exc:
        # Accepted only to say why: a refused handshake carries no text.
        retry = isinstance(exc, github_access.GitHubAccessUnchecked)
        code, reason = (CLOSE_BUSY, "busy") if retry else (CLOSE_FORBIDDEN, "forbidden")
        await ws.accept()
        with contextlib.suppress(Exception):
            async with asyncio.timeout(SEND_TIMEOUT_SECONDS):
                await ws.send_json({"type": "error", "error": str(exc), "code": reason})
                await ws.close(code=code, reason=reason)
        return
    # A receive-only token acknowledges only what this connection delivered.
    stream_delivered = _Deliveries() if is_receive_only(claims) else None
    session_id = ws.headers.get(SESSION_HEADER, "").strip()
    lease = ws.headers.get(LEASE_HEADER, "").strip()
    net = await asyncio.to_thread(lambda: get_network().for_streams())
    token_exp = github_access.stream_deadline(actor, float(claims.get("exp") or 0))

    async def send(frame: dict) -> None:
        """One write, bounded by the write timeout and by the token's expiry."""
        limit = SEND_TIMEOUT_SECONDS
        token_left = token_exp - time.time() if token_exp else float("inf")
        if token_left <= 0:
            raise _TokenExpired
        try:
            await asyncio.wait_for(ws.send_json(frame), timeout=min(limit, token_left))
        except TimeoutError:
            if token_left < limit:
                raise _TokenExpired from None
            raise WebSocketDisconnect(code=1006) from None

    async def close_with(code: int, reason: str) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(ws.close(code=code, reason=reason), timeout=SEND_TIMEOUT_SECONDS)

    await ws.accept()
    try:
        row = await poll_threads.stream_frame(net.bound, actor, session_id, lease)
    except (RegistryError, RegistryBusy) as exc:
        code, reason = _close_for(exc)
        try:
            await send({"type": "error", "error": str(exc), "code": reason})
        except _TokenExpired:
            code, reason = CLOSE_TOKEN_EXPIRED, "token expired"
        except WebSocketDisconnect:
            return
        await close_with(code, reason)
        return

    notifier = net.notifier
    entry = notifier.subscribe(row["id"])
    inbox = entry[1]  # set when a message is queued for this session on this instance
    wake = asyncio.Event()  # set when a client frame arrives or the reader stops
    sent: set[str] = set()
    frames: asyncio.Queue[Any] = asyncio.Queue(maxsize=FRAME_QUEUE)
    stopped: object | None = None

    async def read_frames() -> None:
        """Queue client frames in arrival order and wake the loop for each.

        Waits while the queue is full; the loop drains it or ends the stream.
        Records why it stopped (disconnect, a non-text or non-JSON frame, or
        any other failure), so the loop always learns of it.
        """
        nonlocal stopped
        end: object = _DISCONNECTED
        try:
            while True:
                message = await ws.receive()
                if message["type"] == "websocket.disconnect":
                    break
                text = message.get("text")
                if text is None:
                    end = _NOT_JSON  # a binary frame
                    break
                try:
                    frame = json.loads(text)
                except ValueError:
                    end = _NOT_JSON
                    break
                await frames.put(frame)
                wake.set()
        except WebSocketDisconnect:
            pass
        except Exception:  # noqa: BLE001 - surfaced to the loop as a disconnect
            logger.debug("agent stream reader stopped", exc_info=True)
        stopped = end
        wake.set()

    async def wait_for_work(timeout: float, *, polling: bool = True) -> None:
        waits = [asyncio.ensure_future(wake.wait())]
        if polling:  # else the inbox may stay set until the next poll clears it
            waits.append(asyncio.ensure_future(inbox.wait()))
        try:
            await asyncio.wait(waits, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiting in waits:
                waiting.cancel()

    reader = asyncio.create_task(read_frames())
    close: tuple[int, str] | None = None
    try:
        await send(
            {
                "type": "ready",
                "session_id": row["id"],
                "epoch": int(row["epoch"]),
                "expires_at": row["expires_at"],
            }
        )
        last_beat = time.monotonic()
        next_poll = 0.0  # deliver what is already queued at once
        # A poll that found the database busy: none until then, whatever is due.
        blocked_until = 0.0
        # Messages selected by the last poll and not sent yet. Delivery pauses
        # for client frames and resumes from here instead of selecting again,
        # after checking the lease is still current (one read, no write lock).
        pending: list[dict] = []
        queued: set[str] = set()
        while True:
            if token_exp and time.time() >= token_exp:
                raise _TokenExpired
            wake.clear()
            try:
                for _ in range(FRAME_BATCH):
                    if frames.empty():
                        break
                    settled = await _handle_frame(
                        net, send, actor, row["id"], lease, frames.get_nowait(), stream_delivered
                    )
                    if settled is not None and settled.get("status") != "queued":
                        queued.discard(settled["id"])
                        pending = [m for m in pending if m["id"] != settled["id"]]
                if frames.empty() and stopped is _NOT_JSON:
                    close = (1003, "frames are JSON objects")
                    break
                if frames.empty() and stopped is _DISCONNECTED:
                    break
                now = time.monotonic()
                beat = now - last_beat >= HEARTBEAT_SECONDS
                backlog = any(message_id not in sent for message_id in queued)
                if now < blocked_until:
                    pass  # client frames are still answered
                elif beat or inbox.is_set() or now >= next_poll or (backlog and not pending):
                    inbox.clear()
                    # Fencing: the lease is checked in the same locked transaction
                    # that renews and selects messages, so an obsolete lease gets nothing.
                    step = await poll_threads.stream_poll(
                        net.stream_poll, actor, row["id"], lease, renew=beat, exclude=sent
                    )
                    next_poll = time.monotonic() + POLL_SECONDS
                    if beat:
                        last_beat = time.monotonic()
                        await send({"type": "heartbeat", "expires_at": step["expires_at"]})
                    # Forget messages no longer queued (acknowledged anywhere, or expired).
                    queued = set(step["queued"])
                    sent &= queued
                    if stream_delivered is not None:
                        stream_delivered.reconcile(queued)
                    pending = list(step["messages"])
                elif pending:
                    # Resuming a batch selected earlier: the lease and the session
                    # must still be current, or this connection stops here.
                    await poll_threads.stream_poll(net.stream_recheck, actor, row["id"], lease)
                delivered = 0
                while pending and now >= blocked_until:
                    # Between messages, stop for a client frame (an ack for one
                    # just sent) or a due heartbeat, after at least one message
                    # so frames cannot starve delivery.
                    if delivered and (
                        not frames.empty()
                        or stopped is not None
                        or time.monotonic() - last_beat >= HEARTBEAT_SECONDS
                    ):
                        break
                    message = pending.pop(0)
                    await send({"type": "message", "message": message})
                    sent.add(message["id"])
                    if stream_delivered is not None:
                        stream_delivered.delivered(message["id"])
                    delivered += 1
            except RegistryBusy:
                # Nothing was read or delivered. Renewal, inbox and messages stay due.
                blocked_until = time.monotonic() + POLL_SECONDS
            except RegistryError as exc:  # fenced, ended, or no longer this caller's
                close = _close_for(exc)
                break
            backlog = any(message_id not in sent for message_id in queued)
            blocked = time.monotonic() < blocked_until
            if not frames.empty() or ((pending or backlog) and not blocked):
                await asyncio.sleep(0)  # more work waits; let the reader run, then go on
                continue
            if blocked:
                due = blocked_until - time.monotonic()
            else:
                due = min(next_poll, last_beat + HEARTBEAT_SECONDS) - time.monotonic()
            if due > 0:
                await wait_for_work(due, polling=not blocked)
    except _TokenExpired:
        close = (CLOSE_TOKEN_EXPIRED, "token expired")
    except WebSocketDisconnect:
        pass
    finally:
        notifier.unsubscribe(row["id"], entry)
        reader.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await reader
    if close is not None:
        await close_with(*close)
