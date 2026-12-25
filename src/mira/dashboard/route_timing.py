"""One structured stdout line per HTTP request, timing its route.

Each line is a single JSON object that a log collector (for example Cloud
Logging, which reads it as ``jsonPayload``) can turn into a duration metric:

    {"event": "route_timing", "route": "/api/registry/work/{work_id}",
     "method": "GET", "status_class": "2xx", "outcome": "ok", "duration_ms": 12.4}

``ROUTE_TIMING_FIELDS`` is the contract a log-based metric filters on. Change
it only together with whatever reads it.

``route`` is the matched route template, never the raw path, query or ids.
Static assets and the health check are not logged. Timing never changes a
response: any failure to build or write the line is swallowed.

While Datadog tracing is on (``mira.tracing.datadog``), the line also carries
``dd.trace_id`` and ``dd.span_id`` of the request's trace, after the six
contract fields, and the response carries the trace id in ``X-Trace-Id``. The
trace is named by the same route template. With tracing off the line and the
response are unchanged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from typing import Any

from starlette.requests import ClientDisconnect
from starlette.routing import Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mira.db import naming
from mira.tracing import datadog

logger = logging.getLogger(__name__)

EVENT = "route_timing"
ROUTE_TIMING_FIELDS = ("event", "route", "method", "status_class", "outcome", "duration_ms")

SPA_SHELL = "spa_shell"
UNMATCHED = "unmatched"
_SPA_TEMPLATE = "/{full_path:path}"
_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})

_write_failed = False
_TRACE_HEADER = datadog.TRACE_HEADER.lower().encode("ascii")


def _skipped(path: str) -> bool:
    return path == "/health" or path == "/assets" or path.startswith("/assets/")


_MAX_NESTING = 8


def _template(route: Any) -> str | None:
    template = getattr(route, "path", None)
    return template if isinstance(template, str) and template else None


def _child_routes(route: Any) -> Any:
    """The routes inside a container route that has no path of its own.

    Starlette's ``Mount("")`` lists them in ``routes``. Newer FastAPI wraps
    each ``include_router`` in a pathless route that keeps them on its
    ``original_router``.
    """
    routes = getattr(route, "routes", None)
    if routes is None:
        routes = getattr(getattr(route, "original_router", None), "routes", None)
    return routes or ()


def _match_in(routes: Any, scope: Scope, depth: int) -> tuple[Match, Any]:
    """The best match in ``routes``: the first FULL, else the first PARTIAL.

    A match on a pathless container counts only through a route inside it.
    """
    partial = None
    for route in routes:
        match, _ = route.matches(scope)
        if match is Match.NONE:
            continue
        if _template(route) is None:
            if depth >= _MAX_NESTING:
                continue
            match, route = _match_in(_child_routes(route), scope, depth + 1)
            if route is None:
                continue
        if match is Match.FULL:
            return match, route
        if match is Match.PARTIAL and partial is None:
            partial = route
    return (Match.PARTIAL, partial) if partial is not None else (Match.NONE, None)


def _match_route(scope: Scope) -> Any:
    """The app route this request matches, for a request answered before routing.

    Auth or CORS middleware can answer (401, preflight) before the router sets
    ``scope["route"]``; matching here keeps those requests on their template.
    """
    routes = getattr(getattr(scope.get("app"), "router", None), "routes", None) or ()
    return _match_in(routes, scope, 0)[1]


def route_template(scope: Scope) -> str:
    """The matched route's template, ``spa_shell`` for the SPA catch-all, else ``unmatched``."""
    route = scope.get("route")
    if route is None:
        try:
            route = _match_route(scope)
        except Exception:
            route = None
    template = _template(route)
    if template is None:
        return UNMATCHED
    if template == _SPA_TEMPLATE:
        return SPA_SHELL
    return template


def _outcome(status: int | None, error: BaseException | None, disconnected: bool) -> str:
    if isinstance(error, (asyncio.CancelledError, ClientDisconnect)):
        return "disconnected"
    if error is not None:
        return "exception"
    if disconnected:
        return "disconnected"
    if status is None or status >= 500:
        return "server_error"
    if status >= 400:
        return "client_error"
    return "ok"


def _status_class(status: int | None) -> str:
    if status is None or not 100 <= status <= 599:
        return "5xx"
    return f"{status // 100}xx"


def _emit(record: dict[str, Any]) -> None:
    global _write_failed
    try:
        sys.stdout.write(json.dumps(record, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    except Exception:
        if not _write_failed:
            _write_failed = True
            logger.debug("route timing line not written", exc_info=True)


def _with_trace_header(message: Message, trace_id: str) -> Message:
    """A copy of a response-start message with the trace id header added."""
    try:
        headers = [*message.get("headers", ()), (_TRACE_HEADER, trace_id.encode("ascii"))]
        return {**message, "headers": headers}
    except Exception:
        return message


def job_label(scope: Scope) -> str:
    """``METHOD /route/{template}`` of a request: never the path it asked for."""
    method = str(scope.get("method", "")).upper()
    if scope["type"] == "websocket":
        method = "WS"
    elif method not in _METHODS:
        method = "OTHER"
    return f"{method} {route_template(scope)}"


class JobMiddleware:
    """Pure ASGI middleware: label a request's database work with its route."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        with naming.job(lambda: job_label(scope)):
            await self.app(scope, receive, send)


class RouteTimingMiddleware:
    """Pure ASGI middleware: time each HTTP request and write one ``route_timing`` line."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or _skipped(scope.get("path", "")):
            await self.app(scope, receive, send)
            return

        start = time.perf_counter()
        status: int | None = None
        finished = False
        disconnected = False
        # Read once, while the request's span is the active one.
        request_span = datadog.active_span()
        trace_ids = datadog.correlation(request_span) if request_span is not None else {}

        async def timed_receive() -> Message:
            nonlocal disconnected
            message = await receive()
            if message.get("type") == "http.disconnect" and not finished:
                disconnected = True
            return message

        def name_trace() -> str:
            route = route_template(scope)
            method = str(scope.get("method", "")).upper()
            datadog.set_route(request_span, method if method in _METHODS else "OTHER", route)
            return route

        async def timed_send(message: Message) -> None:
            nonlocal status, finished
            kind = message.get("type")
            if kind == "http.response.start":
                status = message.get("status")
                if trace_ids:
                    message = _with_trace_header(message, trace_ids["dd.trace_id"])
                    # Now, not after the response: the tracer may close the
                    # request span as soon as the body has been sent.
                    name_trace()
            elif kind == "http.response.body" and not message.get("more_body", False):
                finished = True
            await send(message)

        error: BaseException | None = None
        try:
            await self.app(scope, timed_receive, timed_send)
        except BaseException as exc:
            error = exc
            raise
        finally:
            try:
                method = str(scope.get("method", "")).upper()
                method = method if method in _METHODS else "OTHER"
                outcome = _outcome(status, error, disconnected)
                route = route_template(scope)
                record: dict[str, Any] = {
                    "event": EVENT,
                    "route": route,
                    "method": method,
                    # An unhandled exception is a server error whatever was sent.
                    "status_class": _status_class(None if outcome == "exception" else status),
                    "outcome": outcome,
                    "duration_ms": round((time.perf_counter() - start) * 1000, 1),
                }
                if trace_ids:
                    record.update(trace_ids)
                    if status is None:
                        name_trace()
                _emit(record)
            except Exception:
                logger.debug("route timing skipped", exc_info=True)
