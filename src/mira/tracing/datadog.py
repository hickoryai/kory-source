"""Opt-in Datadog APM tracing and Database Monitoring (DBM) propagation.

Tracing is off unless ``MIRA_DATADOG_TRACING`` is set to a true value at run
time. While it is off this module never imports ``ddtrace`` and every helper
here is a no-op, so the default behaviour of the server, the workers and the
jobs is unchanged.

When it is on, ``setup()`` instruments a fixed list of libraries (FastAPI,
httpx, requests, psycopg 3 and thread pools) and sets DBM SQL-comment
propagation to ``full`` unless ``DD_DBM_PROPAGATION_MODE`` already names a
mode. The service name, environment, version and Agent address come from the
standard ``DD_*`` variables; nothing here names an organization, a host or a
credential.

Everything exported passes through one allow-list (``sanitize_span``):

- resource names are a route template, a fixed span name, or SQL text with
  its literals replaced;
- tags outside ``ALLOWED_TAGS`` / ``ALLOWED_METRICS`` are dropped, which
  removes query strings, headers, client addresses, the database user, and
  exception messages and stack traces;
- an outbound ``http.url`` keeps only ``scheme://host``.

A trace the filter cannot sanitise is dropped, not exported.

The router's LLM trace export (``mira.tracing.otlp``) is separate and
unchanged. ``ddtrace``'s OpenTelemetry bridge is kept off so the two never
share a provider.
"""

from __future__ import annotations

import functools
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Coroutine, Mapping
from typing import Any, TypeVar
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

ENV_FLAG = "MIRA_DATADOG_TRACING"
# Response header carrying the trace id of the request that produced it.
TRACE_HEADER = "X-Trace-Id"
_TRUE = frozenset({"1", "true", "yes", "on"})

# Fixed span names. A name outside this set is replaced by ``OTHER``.
OTHER = "mira.other"
SPAN_NAMES = frozenset(
    {
        "mira.background",
        "mira.cli.command",
        "mira.db.advisory_lock",
        "mira.db.connect",
        "mira.db.connection_wait",
        "mira.db.lock_wait",
        "mira.db.reader_checkout",
        "mira.db.reconnect",
        "mira.import.run",
        "mira.import.stage",
        "mira.jev.call",
        "mira.mcp.admission_wait",
        "mira.mcp.attribution",
        "mira.mcp.executor_wait",
        "mira.mcp.serialize",
        "mira.mcp.tool",
        "mira.registry.job_stage",
        "mira.registry.jobs",
        "mira.registry.question_stage",
        "mira.review.context",
        "mira.review.queue_wait",
        "mira.review.run",
        "mira.review_api.job",
        "mira.review_api.queue_wait",
        "mira.seat.work",
        "mira.security.vuln_poll",
        "mira.security.vuln_poll_stage",
        OTHER,
    }
)

# Tags this module may set. Values are checked by ``_safe_value``.
CUSTOM_TAGS = frozenset(
    {
        "mira.backend",
        "mira.component",
        "mira.job",
        "mira.kind",
        "mira.outcome",
        "mira.pooled",
        "mira.queue_wait_ms",
        "mira.reused",
        "mira.role",
        "mira.route",
        "mira.stage",
        "mira.wait_ms",
    }
)

# String tags that may leave the process. ``http.url`` is rewritten first.
ALLOWED_TAGS = (
    frozenset(
        {
            "component",
            "db.name",
            "db.system",
            "env",
            "error.type",
            "http.method",
            "http.route",
            "http.status_code",
            "http.url",
            "language",
            "out.host",
            "peer.service",
            "runtime-id",
            "server.address",
            "span.kind",
            "sql.executemany",
            "version",
        }
    )
    | CUSTOM_TAGS
)
ALLOWED_METRICS = (
    frozenset(
        {
            "db.row_count",
            "http.status_code",
            "network.destination.port",
            "process_id",
        }
    )
    | CUSTOM_TAGS
)
# Tracer bookkeeping (sampling, propagation, DBM link marker) is kept, except
# the namespaces of products that attach request content.
_INTERNAL_PREFIX = "_"
_INTERNAL_DENIED = ("_dd.appsec", "_dd.iast", "_dd.llmobs")

_SAFE_VALUE = re.compile(r"[A-Za-z0-9_.:/{}\-]{1,96}")
_SAFE_ROUTE = re.compile(r"[A-Za-z0-9_.:/{}\-~]{1,200}")
_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
# Match only at the current position. In particular, an unrecognised opening
# delimiter must never let its contents be matched as ordinary SQL.
_SQL_TOKEN = re.compile(
    r"""
    (?P<line_comment>--[^\r\n]*)
    |(?P<block_comment>/\*)
    |(?P<dollar>\$(?:[A-Za-z_\x80-\U0010ffff][A-Za-z_0-9\x80-\U0010ffff]*)?\$)
    |(?P<literal>
        [Ee]'(?:[^'\\]|''|\\.)*+'
        |[Uu]&'(?:[^']|'')*+'
        |[BbXxNn]?'(?:[^'\\]|'')*+'
        |[Uu]&"(?:[^"]|"")*+"
        |-?(?:0[xX](?:_?[0-9A-Fa-f])+
             |0[oO](?:_?[0-7])+
             |0[bB](?:_?[01])+
             |(?:[0-9](?:_?[0-9])*(?:\.(?!\.)(?:[0-9](?:_?[0-9])*)?)?
                |\.[0-9](?:_?[0-9])*)(?:[eE][+-]?[0-9](?:_?[0-9])*)?)
        (?![A-Za-z_0-9$\x80-\U0010ffff])
    )
    |"(?:[^"]|"")*+"
    |[A-Za-z_\x80-\U0010ffff][A-Za-z_0-9$\x80-\U0010ffff]*
    |\$[0-9]+
    |[ \t\n\r\f\v]+
    |[(),;.:\[\]+*/<>=~!@\#%^&|?\-]
    """,
    re.DOTALL | re.VERBOSE,
)
_SQL_BLOCK_DELIMITER = re.compile(r"/\*|\*/")
_SQL_MAX = 4000

_F = TypeVar("_F", bound=Callable[..., Any])
_T = TypeVar("_T")

_tracer: Any = None
# The trace processors installed by ``setup()``, sanitiser first.
_processors: list[Any] = []
_setup_lock = threading.Lock()
_setup_failed = False

# Where queued work came from, kept in this process only: key -> trace context.
_ORIGINS_MAX = 2048
_origins: OrderedDict[str, Any] = OrderedDict()
_origins_lock = threading.Lock()


def requested() -> bool:
    """True when the environment asks for Datadog tracing."""
    return os.environ.get(ENV_FLAG, "").strip().lower() in _TRUE


def enabled() -> bool:
    """True once ``setup()`` has started the tracer in this process."""
    return _tracer is not None


def setup(component: str = "") -> bool:
    """Start tracing when requested. Safe to call more than once.

    Call it before the application imports that open database connections or
    build the FastAPI app, so those are instrumented. A failure to start is
    logged and the process continues untraced.
    """
    global _tracer, _setup_failed
    if _tracer is not None:
        return True
    if not requested() or _setup_failed:
        return False
    with _setup_lock:
        if _tracer is not None:
            return True
        try:
            _tracer = _configure()
        except Exception as exc:
            _setup_failed = True
            logger.warning(
                "%s is set but Datadog tracing could not start (%s); continuing untraced",
                ENV_FLAG,
                type(exc).__name__,
            )
            return False
    install_log_correlation()
    logger.info("Datadog tracing enabled for %s", _safe_value(component) or "this process")
    return True


def _configure() -> Any:
    # Read by ddtrace at import. An operator's explicit mode wins.
    os.environ.setdefault("DD_DBM_PROPAGATION_MODE", "full")
    os.environ.setdefault("DD_TRACE_HTTP_CLIENT_TAG_QUERY_STRING", "false")
    # The LLM trace export owns OpenTelemetry in this process.
    os.environ["DD_TRACE_OTEL_ENABLED"] = "false"

    import ddtrace
    from ddtrace.trace import TraceFilter, tracer

    ddtrace.patch(
        fastapi=True,
        httpx=True,
        requests=True,
        psycopg=True,
        futures=True,
        raise_errors=False,
    )
    # Trace context is accepted from callers but never sent to the code host,
    # the issue tracker or a model provider.
    for name in ("httpx", "requests"):
        integration = getattr(ddtrace.config, name, None)
        if integration is not None:
            integration["distributed_tracing"] = False
    with_query = getattr(ddtrace.config, "fastapi", None)
    if with_query is not None:
        with_query["trace_query_string"] = False

    class _Sanitizer(TraceFilter):  # type: ignore[misc]
        def process_trace(self, trace: list[Any]) -> list[Any] | None:
            try:
                for item in trace:
                    sanitize_span(item)
            except Exception:
                logger.debug("trace dropped: it could not be sanitised", exc_info=True)
                return None
            return trace

    _processors.append(_Sanitizer())
    tracer.configure(trace_processors=list(_processors))
    return tracer


def _safe_value(value: Any) -> str:
    text = value if isinstance(value, str) else ""
    return text if _SAFE_VALUE.fullmatch(text) else ""


def scrub_sql(sql: str) -> str:
    """Return redacted PostgreSQL text, or an empty string for uncertain input.

    Backslashes in bare strings depend on the connection's
    standard_conforming_strings setting. Export a generic query resource for
    those statements, incomplete tokens and unsupported syntax.
    """
    parts = []
    pos = 0
    while pos < len(sql):
        match = _SQL_TOKEN.match(sql, pos)
        if match is None:
            return ""
        pos = match.end()
        token = match.group(0)
        if match.lastgroup == "block_comment":
            depth = 1
            for delimiter in _SQL_BLOCK_DELIMITER.finditer(sql, pos):
                depth += 1 if delimiter.group(0) == "/*" else -1
                if depth == 0:
                    pos = delimiter.end()
                    break
            else:
                return ""
            token = " "
        elif match.lastgroup == "line_comment":
            token = " "
        elif match.lastgroup == "dollar":
            end = sql.find(token, pos)
            if end == -1:
                return ""
            pos = end + len(token)
            token = "?"
        elif match.lastgroup == "literal":
            token = "?"
        parts.append(token)
    return "".join(parts)[:_SQL_MAX]


def _origin_only(url: str) -> str:
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or not host:
        return ""
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}"


def _internal(key: str) -> bool:
    return key.startswith(_INTERNAL_PREFIX) and not key.startswith(_INTERNAL_DENIED)


def sanitize_span(span: Any) -> None:
    """Reduce one finished span to bounded, non-sensitive fields, in place."""
    tags = span.get_tags()
    kind = tags.get("span.kind", "")
    span_type = span.span_type or ""
    name = span.name or ""

    if span_type == "sql":
        resource = span.resource if isinstance(span.resource, str) else ""
        span.resource = scrub_sql(resource) or name
    elif span_type == "web":
        method = str(tags.get("http.method", "")).upper()
        method = method if method in _METHODS else "OTHER"
        route = tags.get("mira.route") or tags.get("http.route") or ""
        route = route if _SAFE_ROUTE.fullmatch(route) else "unmatched"
        span.resource = f"{method} {route}"
        span.set_tag("http.route", route)
        tags["http.route"] = route
    elif name in SPAN_NAMES:
        resource = span.resource if isinstance(span.resource, str) else ""
        span.resource = resource if _SAFE_ROUTE.fullmatch(resource) else name
    else:
        # A library span: its name is fixed, its resource may not be.
        span.resource = name

    for key, value in tags.items():
        if _internal(key):
            continue
        if key not in ALLOWED_TAGS:
            span.remove_tag(key)
        elif key == "http.url":
            origin = _origin_only(value) if kind == "client" else ""
            if origin:
                span.set_tag(key, origin)
            else:
                span.remove_tag(key)
        elif key in CUSTOM_TAGS and key != "mira.route" and not _safe_value(value):
            span.remove_tag(key)
    for key in span.get_metrics():
        if not _internal(key) and key not in ALLOWED_METRICS:
            span.remove_metric(key)

    # Exception events and structured payloads carry free text.
    if span._has_events():
        for event in span._get_events():
            event.attributes.clear()
        if any(event.attributes for event in span._get_events()):
            raise ValueError("span events could not be cleared")
    if span._has_meta_structs():
        for key in list(span._get_meta_structs()):
            span._remove_struct_tag(key)


class _Noop:
    """The span scope used while tracing is off."""

    __slots__ = ()

    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> None:
        return None


_NOOP = _Noop()


class _Scope:
    __slots__ = (
        "_detached",
        "_ended_at",
        "_link",
        "_name",
        "_previous",
        "_resource",
        "_span",
        "_tags",
    )

    def __init__(
        self,
        name: str,
        resource: str | None,
        tags: Mapping[str, Any] | None,
        link: Any,
        detached: bool,
        ended_at: float | None = None,
    ) -> None:
        self._name = name if name in SPAN_NAMES else OTHER
        self._resource = resource
        self._tags = tags
        self._link = link
        self._detached = detached
        self._ended_at = ended_at
        self._previous: Any = None
        self._span: Any = None

    def __enter__(self) -> Any:
        tracer = _tracer
        if tracer is None:
            return None
        try:
            if self._detached:
                self._previous = tracer.context_provider.active()
                tracer.context_provider.activate(None)
            span = tracer.trace(self._name, resource=_safe_resource(self._resource, self._name))
            set_tags(span, self._tags)
            if self._link is not None:
                span.link_span(self._link)
            self._span = span
        except Exception:
            logger.debug("span %s not started", self._name, exc_info=True)
            self._span = None
        return self._span

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        span, self._span = self._span, None
        tracer = _tracer
        try:
            if span is not None:
                if exc_type is not None and isinstance(exc, Exception):
                    span.error = 1
                    span.set_tag("error.type", exc_type.__name__)
                if self._ended_at is None:
                    span.finish()
                else:
                    span.finish(finish_time=self._ended_at)
            if self._detached and tracer is not None:
                tracer.context_provider.activate(self._previous)
        except Exception:
            logger.debug("span %s not finished", self._name, exc_info=True)
        return


def _safe_resource(resource: str | None, name: str) -> str:
    return resource if resource and _SAFE_ROUTE.fullmatch(resource) else name


def span(
    name: str,
    *,
    resource: str | None = None,
    tags: Mapping[str, Any] | None = None,
    link: Any = None,
    detached: bool = False,
) -> Any:
    """A context manager for one span named from ``SPAN_NAMES``.

    ``detached`` starts a new trace instead of a child of the active span;
    ``link`` (from ``capture()``) records what caused it. Yields the span, or
    None while tracing is off. Never raises from tracing itself.
    """
    if _tracer is None:
        return _NOOP
    return _Scope(name, resource, tags, link, detached)


def set_tags(target: Any, tags: Mapping[str, Any] | None) -> None:
    """Set allow-listed tags on ``target``. Unknown keys and free text are skipped."""
    if target is None or not tags:
        return
    for key, value in tags.items():
        if key not in CUSTOM_TAGS:
            continue
        if isinstance(value, bool):
            target.set_tag(key, "true" if value else "false")
        elif isinstance(value, (int, float)):
            target.set_metric(key, value)
        elif _safe_value(value):
            target.set_tag(key, value)


def tag_current(tags: Mapping[str, Any]) -> None:
    """Set allow-listed tags on the active span, if any."""
    tracer = _tracer
    if tracer is None:
        return
    try:
        set_tags(tracer.current_span(), tags)
    except Exception:
        logger.debug("tags not set", exc_info=True)


def capture() -> Any:
    """The active trace context, to pass as ``link`` to a later span."""
    tracer = _tracer
    if tracer is None:
        return None
    try:
        context = tracer.current_trace_context()
    except Exception:
        return None
    if context is None or not context.trace_id or not context.span_id:
        return None
    return context


def remember_origin(key: str) -> None:
    """Record the active trace as the cause of queued work ``key``.

    Held in this process only: work claimed after a restart, or by another
    process, has no link.
    """
    context = capture()
    if context is None:
        return
    with _origins_lock:
        _origins[key] = context
        _origins.move_to_end(key)
        while len(_origins) > _ORIGINS_MAX:
            _origins.popitem(last=False)


def take_origin(key: str) -> Any:
    """The context recorded for ``key`` by ``remember_origin``, once."""
    if _tracer is None:
        return None
    with _origins_lock:
        return _origins.pop(key, None)


def record_wait(
    name: str,
    started_at: float,
    *,
    tags: Mapping[str, Any] | None = None,
    ended_at: float | None = None,
) -> float | None:
    """Record a wait that began at epoch ``started_at`` and ends at ``ended_at`` or now.

    Returns the wait in milliseconds, or None when it is not recorded (tracing
    off, a start in the future, or more than a day ago).
    """
    tracer = _tracer
    if tracer is None:
        return None
    ended_at = time.time() if ended_at is None else ended_at
    waited = ended_at - started_at
    if not 0 <= waited <= 86400:
        return None
    try:
        with _Scope(name, None, tags, None, False, ended_at) as wait_span:
            if wait_span is not None:
                wait_span.start = started_at
    except Exception:
        logger.debug("wait %s not recorded", name, exc_info=True)
        return None
    return round(waited * 1000, 1)


def detached(
    name: str,
    awaitable: Coroutine[Any, Any, _T],
    *,
    resource: str | None = None,
    tags: Mapping[str, Any] | None = None,
) -> Coroutine[Any, Any, _T]:
    """Run ``awaitable`` as its own trace, linked to the trace active now.

    For work that outlives the request that started it. Returns ``awaitable``
    unchanged while tracing is off.
    """
    if _tracer is None:
        return awaitable
    link = capture()

    async def run() -> _T:
        with span(name, resource=resource, tags=tags, link=link, detached=True):
            return await awaitable

    return run()


def command(name: str) -> Callable[[_F], _F]:
    """Decorate a command entry point: start tracing when requested, run the
    command as one ``mira.cli.command`` trace named ``name``, then flush."""

    def decorate(fn: _F) -> _F:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if not setup(name):
                return fn(*args, **kwargs)
            try:
                with span("mira.cli.command", resource=name, detached=True):
                    return fn(*args, **kwargs)
            finally:
                flush()

        return wrapper  # type: ignore[return-value]

    return decorate


def active_span() -> Any:
    """The span active now, or None. Pass it to ``set_route`` or ``correlation``."""
    tracer = _tracer
    if tracer is None:
        return None
    try:
        return tracer.current_span()
    except Exception:
        return None


def set_route(request_span: Any, method: str, template: str) -> None:
    """Name a request span by its route template."""
    if request_span is None:
        return
    try:
        if _SAFE_ROUTE.fullmatch(template):
            request_span.set_tag("mira.route", template)
            request_span.resource = f"{method} {template}"
    except Exception:
        logger.debug("route not set", exc_info=True)


def correlation(active: Any = None) -> dict[str, str]:
    """``dd.trace_id`` and ``dd.span_id`` of ``active`` or the active span, else ``{}``."""
    tracer = _tracer
    if tracer is None:
        return {}
    try:
        context = tracer.get_log_correlation_context(active)
    except Exception:
        return {}
    trace_id = context.get("dd.trace_id") or context.get("trace_id") or ""
    span_id = context.get("dd.span_id") or context.get("span_id") or ""
    if trace_id in ("", "0") or span_id in ("", "0"):
        return {}
    return {"dd.trace_id": str(trace_id), "dd.span_id": str(span_id)}


_log_factory_installed = False


def install_log_correlation() -> None:
    """Append the active trace and span ids to log messages written in a trace.

    Uses the log record factory, so it applies whatever handlers and formats a
    command configures later. Lines written outside a trace are unchanged.
    ``setup()`` calls it; calling it again does nothing.
    """
    global _log_factory_installed
    if _tracer is None or _log_factory_installed:
        return
    _log_factory_installed = True
    previous = logging.getLogRecordFactory()

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        try:
            ids = correlation()
            if ids:
                record.msg = (
                    f"{record.msg} [dd.trace_id={ids['dd.trace_id']} "
                    f"dd.span_id={ids['dd.span_id']}]"
                )
        except Exception:  # noqa: S110 - a log line must never fail on tracing
            pass
        return record

    logging.setLogRecordFactory(factory)


def connection_wait(cursor: Any) -> None:
    """Record the time a statement waits for its shared psycopg connection.

    One psycopg connection serves one statement at a time. Without this the
    time a thread waits for another thread's statement is counted inside its
    own query span. The lock is released again at once (it is not reentrant),
    so the span is the wait observed just before the statement, not a hold.
    """
    if _tracer is None:
        return
    lock = getattr(getattr(cursor, "connection", None), "lock", None)
    acquire = getattr(lock, "acquire", None)
    release = getattr(lock, "release", None)
    if acquire is None or release is None:
        return
    try:
        if acquire(blocking=False):
            release()
            return
        with span("mira.db.connection_wait"):
            acquire()
            release()
    except Exception:
        logger.debug("connection wait not recorded", exc_info=True)


def flush() -> None:
    """Hand finished traces to the writer now. Never raises."""
    tracer = _tracer
    if tracer is None:
        return
    try:
        tracer.flush()
    except Exception:
        logger.debug("trace flush failed", exc_info=True)
