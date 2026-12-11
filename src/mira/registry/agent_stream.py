"""``/mcp/agent-stream``: the authenticated receive stream for an agent session.

The CLI opens this WebSocket from its own side, so Kory Source can push
messages and interrupts to a session that is idle. The handshake carries:

- ``Authorization: Bearer <registry JWT>`` (the same token ``/mcp`` takes);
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
may send ``{"type": "ping"}``. ``ack_agent_message`` over ``/mcp`` does the
same.

The server closes with 4401 when the token expires (reconnect with a fresh
token), 4409 when a newer registration replaced this lease (this connection is
obsolete), and 4410 when the session ended (register the same address again).
An open stream renews the session, so it stays live while connected.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from mira.registry.agent_network import (
    RENEW_INTERVAL_SECONDS,
    SessionEnded,
    SessionFenced,
    get_network,
)
from mira.registry.auth import AuthError, verify_header
from mira.registry.model import Actor, Forbidden, RegistryError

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
# Client frames are read into a bounded queue: a client that sends faster than
# its frames are answered waits (backpressure), and at most FRAME_BATCH frames
# are handled before the token, the lease and delivery are checked again.
FRAME_QUEUE = 32
FRAME_BATCH = 8
_DISCONNECTED = object()
_NOT_JSON = object()


def _close_for(exc: Exception) -> tuple[int, str]:
    if isinstance(exc, SessionFenced):
        return CLOSE_REPLACED, "replaced"
    if isinstance(exc, SessionEnded):
        return CLOSE_ENDED, "ended"
    return CLOSE_FORBIDDEN, "forbidden"


async def _handle_frame(ws: WebSocket, actor: Actor, session_id: str, lease: str, raw: Any) -> None:
    if not isinstance(raw, dict):
        await ws.send_json({"type": "error", "error": "frames are JSON objects"})
        return
    kind = raw.get("type")
    if kind == "ping":
        await ws.send_json({"type": "pong"})
        return
    if kind != "ack":
        await ws.send_json({"type": "error", "error": f"unknown frame type {kind!r}"})
        return
    args = {
        "session_id": session_id,
        "lease": lease,
        "message_id": raw.get("message_id"),
        "outcome": raw.get("outcome"),
        "reason": raw.get("reason"),
    }
    try:
        message = await asyncio.to_thread(get_network().ack, actor, args)
    except (SessionFenced, SessionEnded):
        raise
    except RegistryError as exc:
        await ws.send_json(
            {"type": "error", "message_id": raw.get("message_id"), "error": str(exc)}
        )
        return
    await ws.send_json({"type": "ack_result", "message": message})


@router.websocket(STREAM_PATH)
async def agent_stream(ws: WebSocket) -> None:
    try:
        actor, claims = verify_header(ws.headers.get("authorization", ""))
    except AuthError:
        await ws.close(code=1008)  # refused before accept: the handshake gets 403
        return
    if "repos" in claims:
        # A repository-scoped credential is for its repositories, not the organization.
        await ws.close(code=1008)
        return
    session_id = ws.headers.get(SESSION_HEADER, "").strip()
    lease = ws.headers.get(LEASE_HEADER, "").strip()
    net = get_network()
    await ws.accept()
    try:
        row = await asyncio.to_thread(net.bound, actor, session_id, lease)
    except RegistryError as exc:
        code, reason = _close_for(exc)
        await ws.send_json({"type": "error", "error": str(exc), "code": reason})
        await ws.close(code=code)
        return

    token_exp = float(claims.get("exp") or 0)
    notifier = net.notifier
    entry = notifier.subscribe(row["id"])
    event = entry[1]
    sent: set[str] = set()
    frames: asyncio.Queue[Any] = asyncio.Queue(maxsize=FRAME_QUEUE)

    async def read_frames() -> None:
        """Queue client frames in arrival order and wake the loop for each.

        Ends with a sentinel on disconnect, a non-text or non-JSON frame, or
        any other failure, so the loop always learns the reader stopped.
        """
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
                event.set()
        except WebSocketDisconnect:
            pass
        except Exception:  # noqa: BLE001 - surfaced to the loop as a disconnect
            logger.debug("agent stream reader stopped", exc_info=True)
        await frames.put(end)
        event.set()

    reader = asyncio.create_task(read_frames())
    close: tuple[int, str] | None = None
    try:
        await ws.send_json(
            {
                "type": "ready",
                "session_id": row["id"],
                "epoch": int(row["epoch"]),
                "expires_at": row["expires_at"],
            }
        )
        last_beat = time.monotonic()
        while True:
            if token_exp and time.time() >= token_exp:
                close = (CLOSE_TOKEN_EXPIRED, "token expired")
                break
            event.clear()
            try:
                for _ in range(FRAME_BATCH):
                    if frames.empty():
                        break
                    frame = frames.get_nowait()
                    if frame is _NOT_JSON:
                        close = (1003, "frames are JSON objects")
                        raise WebSocketDisconnect
                    if frame is _DISCONNECTED:
                        raise WebSocketDisconnect
                    await _handle_frame(ws, actor, row["id"], lease, frame)
                beat = time.monotonic() - last_beat >= HEARTBEAT_SECONDS
                # Fencing: the lease is checked in the same locked transaction that
                # renews and selects messages, so an obsolete lease gets nothing.
                step = await asyncio.to_thread(
                    net.stream_poll, actor, row["id"], lease, renew=beat, exclude=sent
                )
                if beat:
                    last_beat = time.monotonic()
                    await ws.send_json({"type": "heartbeat", "expires_at": step["expires_at"]})
                # Forget messages that are no longer queued (acknowledged anywhere, or expired).
                sent &= set(step["queued"])
                for message in step["messages"]:
                    await ws.send_json({"type": "message", "message": message})
                    sent.add(message["id"])
                if not frames.empty():
                    event.set()  # more client frames wait; handle them before sleeping
            except (SessionFenced, SessionEnded, Forbidden) as exc:
                close = _close_for(exc)
                break
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(event.wait(), timeout=POLL_SECONDS)
    except WebSocketDisconnect:
        pass
    finally:
        notifier.unsubscribe(row["id"], entry)
        reader.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await reader
    if close is not None:
        with contextlib.suppress(Exception):
            await ws.close(code=close[0], reason=close[1])
