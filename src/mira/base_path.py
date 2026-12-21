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
        raw = scope.get("raw_path")
        if raw and raw.startswith(self.base.encode()):
            scope["raw_path"] = raw[size:] or b"/"

        async def send_prefixed(message: Any) -> None:
            if message["type"] == "http.response.start":
                headers = []
                for name, value in message.get("headers", []):
                    if (
                        name.lower() == b"location"
                        and value.startswith(b"/")
                        and not value.startswith(b"//")
                    ):
                        value = self.base.encode() + value
                    headers.append((name, value))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_prefixed)


def install_base_path(app: FastAPI, ui_dist: Path, base: str) -> None:
    """Serve the dashboard shell and stylesheets for ``base`` and strip it from requests.

    Call before the dashboard's own static mount and SPA catch-all, so these
    routes answer first.
    """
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
        return shell()

    app.add_middleware(BasePathMiddleware, base=base)
