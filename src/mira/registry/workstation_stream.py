"""``/mcp/workstation-stream``: a workstation's presence and start-request stream.

The workstation opens this WebSocket from its own side and keeps it open
whether or not it runs a session. The handshake carries:

- ``Authorization: Bearer <registry JWT>``: an ordinary token for the
  workstation's owner. A receive-only token, a repository-scoped credential
  and a token for another person are refused;
- ``X-Kory-Workstation``: the id from ``register_workstation``;
- ``X-Kory-Workstation-Secret``: the secret that call returned.

A handshake without a valid token is refused before it is accepted. After it
is accepted, the server sends JSON frames:

- ``{"type": "ready", "workstation_id", "connection_id",
  "checkin_interval_seconds", "inactive_after_seconds", "association",
  "awaiting_outcome"}`` once. ``awaiting_outcome`` lists start requests this
  workstation claimed and has not reported on;
- ``{"type": "start_request", "request": {"id", "repository", "requested_by",
  "expires_at"}}`` for each request waiting on this connection. The message is
  not in it;
- ``{"type": "claim_result", "request_id", "ok": true, "request": {"id",
  "repository", "message", "requested_by"}}``, or ``"ok": false`` with
  ``code`` and ``error``;
- ``{"type": "checkin_result", "association", ...}``, ``{"type":
  "outcome_result", "request_id", "status", "session_id"}``, ``{"type":
  "pong"}`` and ``{"type": "error", "error", "request_id"?}`` in answer to a
  client frame.

The client sends ``{"type": "checkin", "repositories"?, "capacity"?,
"headroom"?}`` at once and then every ``checkin_interval_seconds``
(``headroom`` is in ``docs/worker-pool-headroom.md``); ``{"type": "claim",
"request_id"}`` before it starts a session; ``{"type": "outcome",
"request_id", "outcome": "started" | "partial" | "failed", "session_id"?,
"code"?, "reason"?}`` afterwards; and may send ``{"type": "ping"}``.

The server closes with 4401 when the token expires (reconnect with a fresh
token), 4403 when the token or secret cannot act for this workstation, 4408
when no check-in arrived for ``inactive_after_seconds``, and 4409 when a newer
connection for the same workstation replaced this one. When a connection ends,
every request it had not claimed expires.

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

from anyio import CancelScope
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from mira import poll_threads
from mira.registry import github_access
from mira.registry.agent_network import get_network
from mira.registry.auth import AuthError, verify_workstation_header
from mira.registry.busy import RegistryBusy
from mira.registry.model import RegistryError
from mira.registry.workstations import (
    CHECKIN_INTERVAL_SECONDS,
    INACTIVE_AFTER_SECONDS,
    ConnectionReplaced,
    Workstations,
    notify_key,
)

logger = logging.getLogger(__name__)

router = APIRouter()

STREAM_PATH = "/mcp/workstation-stream"
WORKSTATION_HEADER = "x-kory-workstation"
SECRET_HEADER = "x-kory-workstation-secret"
# How often the stream re-checks its connection and looks for start requests.
# A request submitted on this instance wakes it at once.
POLL_SECONDS = 1.0
FRAME_QUEUE = 32
SEND_TIMEOUT_SECONDS = 10.0
MAX_FRAME_BYTES = 256 * 1024

CLOSE_TOKEN_EXPIRED = 4401
CLOSE_FORBIDDEN = 4403
CLOSE_CHECKIN_TIMEOUT = 4408
CLOSE_REPLACED = 4409
CLOSE_BUSY = 1013  # the standard "try again later"

_DISCONNECTED = object()
_NOT_JSON = object()


class _TokenExpired(Exception):
    """The token expired before or during a write."""


def _echo(value: Any) -> str | None:
    return value if isinstance(value, str) else None


@router.websocket(STREAM_PATH)
async def workstation_stream(ws: WebSocket) -> None:
    workstation_id = ws.headers.get(WORKSTATION_HEADER, "").strip()
    try:
        actor, claims = verify_workstation_header(
            ws.headers.get("authorization", ""), workstation_id
        )
    except AuthError:
        await ws.close(code=1008)  # refused before accept: the handshake gets 403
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
    secret = ws.headers.get(SECRET_HEADER, "").strip()
    service = await asyncio.to_thread(lambda: get_network().for_streams().workstations)
    token_exp = github_access.stream_deadline(actor, float(claims.get("exp") or 0))

    async def send(frame: dict) -> None:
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
    # Cancelling an asyncio waiter cannot stop a thread that is already
    # committing the connection. Keep its result for the matching disconnect.
    connecting = asyncio.create_task(
        poll_threads.stream_frame(service.connect, actor, workstation_id, secret)
    )
    try:
        try:
            with CancelScope(shield=True):
                opened = await asyncio.shield(connecting)
        except (RegistryError, RegistryBusy) as exc:
            code, reason = CLOSE_FORBIDDEN, "forbidden"
            if isinstance(exc, RegistryBusy):
                code, reason = CLOSE_BUSY, "busy"
            try:
                await send({"type": "error", "error": str(exc), "code": reason})
            except _TokenExpired:
                code, reason = CLOSE_TOKEN_EXPIRED, "token expired"
            except WebSocketDisconnect:
                return
            await close_with(code, reason)
            return
        close = await _serve(ws, service, opened, token_exp, send)
    finally:
        with CancelScope(shield=True), contextlib.suppress(RegistryError, RegistryBusy):
            opened = await connecting
            try:
                await poll_threads.stream_frame(
                    service.disconnect, opened["workstation_id"], opened["connection_id"]
                )
            except Exception:
                # Preserve the close code (or cancellation) even if cleanup fails.
                logger.warning("Workstation disconnect failed; awaiting presence expiry")
    if close is not None:
        await close_with(*close)


async def _serve(
    ws: WebSocket,
    service: Workstations,
    opened: dict,
    token_exp: float,
    send: Callable[[dict], Awaitable[None]],
) -> tuple[int, str] | None:
    workstation_id = opened["workstation_id"]
    connection_id = opened["connection_id"]
    notifier = service.net.notifier
    entry = notifier.subscribe(notify_key(workstation_id))
    woken = entry[1]  # set when a request is submitted, or a newer connection opens
    wake = asyncio.Event()  # set when a client frame arrives or the reader stops
    frames: asyncio.Queue[Any] = asyncio.Queue(maxsize=FRAME_QUEUE)
    stopped: object | None = None

    async def read_frames() -> None:
        nonlocal stopped
        end: object = _DISCONNECTED
        try:
            while True:
                message = await ws.receive()
                if message["type"] == "websocket.disconnect":
                    break
                text = message.get("text")
                if text is None or len(text) > MAX_FRAME_BYTES:
                    end = _NOT_JSON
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
            logger.debug("workstation stream reader stopped", exc_info=True)
        stopped = end
        wake.set()

    async def handle(raw: Any) -> bool:
        """Answer one client frame. Returns whether it was a check-in."""
        if not isinstance(raw, dict):
            await send({"type": "error", "error": "frames are JSON objects"})
            return False
        kind = raw.get("type")
        if kind == "ping":
            await send({"type": "pong"})
            return False
        request_id = _echo(raw.get("request_id"))
        try:
            if kind == "checkin":
                result = await poll_threads.stream_frame(
                    service.checkin, workstation_id, connection_id, raw
                )
                await send({"type": "checkin_result", **result})
                return True
            if kind == "claim":
                result = await poll_threads.stream_frame(
                    service.claim, workstation_id, connection_id, raw.get("request_id")
                )
                await send({"type": "claim_result", **result})
                return False
            if kind == "outcome":
                result = await poll_threads.stream_frame(
                    service.outcome, workstation_id, connection_id, raw
                )
                await send({"type": "outcome_result", **result})
                return False
        except ConnectionReplaced:
            raise
        except (RegistryError, RegistryBusy) as exc:
            await send({"type": "error", "request_id": request_id, "error": str(exc)})
            return False
        await send({"type": "error", "error": f"unknown frame type {kind!r}"})
        return False

    async def wait_for_work(timeout: float, *, polling: bool = True) -> None:
        waits = [asyncio.ensure_future(wake.wait())]
        if polling:  # else ``woken`` may stay set until the next poll clears it
            waits.append(asyncio.ensure_future(woken.wait()))
        try:
            await asyncio.wait(waits, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiting in waits:
                waiting.cancel()

    reader = asyncio.create_task(read_frames())
    close: tuple[int, str] | None = None
    offered: set[str] = set()
    try:
        await send(
            {
                "type": "ready",
                "workstation_id": workstation_id,
                "connection_id": connection_id,
                "checkin_interval_seconds": CHECKIN_INTERVAL_SECONDS,
                "inactive_after_seconds": INACTIVE_AFTER_SECONDS,
                "association": opened["association"],
                "awaiting_outcome": opened["awaiting_outcome"],
            }
        )
        next_poll = 0.0
        blocked_until = 0.0  # a poll found the database busy: none until then
        while True:
            if token_exp and time.time() >= token_exp:
                raise _TokenExpired
            wake.clear()
            try:
                while not frames.empty():
                    await handle(frames.get_nowait())
                if stopped is _NOT_JSON:
                    close = (1003, "frames are JSON objects")
                    break
                if stopped is _DISCONNECTED:
                    break
                now = time.monotonic()
                if now >= blocked_until and (woken.is_set() or now >= next_poll):
                    woken.clear()
                    step = await poll_threads.stream_poll(
                        service.stream_poll, workstation_id, connection_id, offered
                    )
                    next_poll = time.monotonic() + POLL_SECONDS
                    if not step["online"]:
                        # Presence is judged on the server's clock, as the page shows it.
                        close = (CLOSE_CHECKIN_TIMEOUT, "no check-in")
                        break
                    for offer in step["offers"]:
                        await send({"type": "start_request", "request": offer})
                        offered.add(offer["id"])
            except RegistryBusy:
                # Nothing was read or offered. The same poll is due again shortly.
                blocked_until = time.monotonic() + POLL_SECONDS
            except ConnectionReplaced:
                close = (CLOSE_REPLACED, "replaced")
                break
            if not frames.empty() or stopped is not None:
                await asyncio.sleep(0)
                continue
            now = time.monotonic()
            due = max(next_poll, blocked_until) - now
            if due > 0:
                await wait_for_work(due, polling=now >= blocked_until)
    except _TokenExpired:
        close = (CLOSE_TOKEN_EXPIRED, "token expired")
    except WebSocketDisconnect:
        pass
    finally:
        notifier.unsubscribe(notify_key(workstation_id), entry)
        reader.cancel()
        with CancelScope(shield=True), contextlib.suppress(asyncio.CancelledError, Exception):
            await reader
    return close
