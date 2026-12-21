"""Optional URL prefix (``BASE_PATH``) for running behind a path-based proxy.

Set ``BASE_PATH=/source`` to serve the dashboard, API and webhooks under
``/source``. Unset (or ``/``) leaves every URL as it is. The prefix is removed
before routing, so route definitions and auth rules never see it.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import FileResponse

_SEGMENT = re.compile(r"^[A-Za-z0-9._~-]+$")
# Served at the root even when a prefix is set, so container health checks need no prefix.
UNPREFIXED_PATHS = frozenset({"/health"})
DOCS_PATHS = frozenset({"/docs", "/redoc", "/docs/oauth2-redirect", "/openapi.json"})


def normalize_base_path(raw: str | None) -> str:
    """Return ``""`` or a ``/a/b`` prefix; raise ``ValueError`` on anything else."""
    value = (raw or "").strip()
    if value in ("", "/"):
        return ""
    segments = value.strip("/").split("/")
    if not all(_SEGMENT.match(s) and s not in (".", "..") for s in segments):
        raise ValueError(f"Invalid BASE_PATH {raw!r}: use plain path segments such as /source")
    return "/" + "/".join(segments)


def base_path_from_env() -> str:
    return normalize_base_path(os.environ.get("BASE_PATH"))


def _has_prefix(path: bytes, base: bytes) -> bool:
    return path.startswith(base) and path[len(base) : len(base) + 1] in (b"", b"/", b"?", b"#")


def prefix_location(value: bytes, base: bytes, host: bytes | None) -> bytes:
    """Add ``base`` to a redirect target on this site; leave other sites alone.

    A root-relative ``/x`` becomes ``base/x``. An absolute ``http(s)://host/x`` gets
    the prefix only when ``host`` is the request's own ``Host``, which covers
    FastAPI's trailing-slash redirects. Targets that already carry the prefix stay.
    """
    if value.startswith(b"/") and not value.startswith(b"//"):
        return value if _has_prefix(value, base) else base + value
    match = re.match(rb"^(https?://)([^/?#]+)(.*)$", value, re.IGNORECASE)
    if not match or host is None or match.group(2).lower() != host.lower():
        return value
    rest = match.group(3)
    if rest[:1] not in (b"/", b""):
        rest = b"/" + rest
    if _has_prefix(rest, base):
        return value
    return match.group(1) + match.group(2) + base + (rest or b"")


class BasePathMiddleware:
    """Strip ``base`` from request paths and add it to redirect ``Location`` headers."""

    def __init__(self, app: Any, base: str) -> None:
        self.app = app
        self.base = base

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        path: str = scope["path"]
        if path in UNPREFIXED_PATHS:
            await self.app(scope, receive, send)
            return
        if path != self.base and not path.startswith(self.base + "/"):
            if scope["type"] == "http":
                await send(
                    {
                        "type": "http.response.start",
                        "status": 404,
                        "headers": [(b"content-type", b"text/plain; charset=utf-8")],
                    }
                )
                await send({"type": "http.response.body", "body": b"Not Found"})
            else:
                await send({"type": "websocket.close", "code": 1008})
            return
        size = len(self.base)
        scope = dict(scope)
        scope["path"] = path[size:] or "/"
        if scope["path"] in DOCS_PATHS:
            # FastAPI's docs pages and schema build their URLs from root_path. Set it
            # only here: Starlette mounts expect root_path inside the path, and
            # routing and auth see the stripped path.
            scope["root_path"] = scope.get("root_path", "") + self.base
        raw = scope.get("raw_path")
        if raw and raw.startswith(self.base.encode()):
            scope["raw_path"] = raw[size:] or b"/"

        base = self.base.encode()
        host = next((v for k, v in scope.get("headers", []) if k.lower() == b"host"), None)

        async def send_prefixed(message: Any) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (
                        name,
                        prefix_location(value, base, host)
                        if name.lower() == b"location"
                        else value,
                    )
                    for name, value in message.get("headers", [])
                ]
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_prefixed)


def install_base_path(app: FastAPI, ui_dist: Path | None, base: str) -> None:
    """Strip ``base`` from requests and, with a UI build, serve its shell and stylesheets.

    Call before the dashboard's own static mount and SPA catch-all, so these
    routes answer first. Without a UI build the API, MCP and webhooks still move
    under the prefix.
    """
    if not any(m.cls is BasePathMiddleware for m in app.user_middleware):
        app.add_middleware(BasePathMiddleware, base=base)
    if ui_dist is None:
        return
    ui_root = ui_dist.resolve()
    index_html = ui_root / "index.html"
    assets_root = ui_root / "assets"

    def shell() -> Response:
        html = index_html.read_text(encoding="utf-8")
        html = html.replace('window.__BASE_PATH__ = ""', f'window.__BASE_PATH__ = "{base}"')
        html = re.sub(r'\b(href|src)="/(?!/)', rf'\1="{base}/', html)
        return Response(html, media_type="text/html")

    @app.get("/assets/{name}.css")
    async def prefixed_css(name: str) -> Response:
        # Stylesheets name fonts by absolute URL; point them at the prefix.
        file_path = (assets_root / f"{name}.css").resolve()
        if not file_path.is_relative_to(assets_root) or not file_path.is_file():
            raise HTTPException(status_code=404)
        text = file_path.read_text(encoding="utf-8").replace("url(/assets/", f"url({base}/assets/")
        return Response(text, media_type="text/css")

    @app.get("/{full_path:path}")
    async def prefixed_spa(full_path: str) -> Response:
        if full_path.startswith("api/") or full_path in {"webhook", "health"}:
            raise HTTPException(status_code=404)
        file_path = (ui_root / full_path).resolve()
        if file_path.is_relative_to(ui_root) and file_path.is_file() and file_path != index_html:
            return FileResponse(file_path)
        if full_path.startswith("assets/"):
            # A missing chunk must fail as a 404, not load the HTML shell as script.
            raise HTTPException(status_code=404)
        return shell()
