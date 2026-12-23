"""Make browsers check for a new dashboard page before they reuse a saved one.

The page shell names the hashed scripts of one release. Sent without
``Cache-Control``, a browser may reuse a saved shell for a share of its age and
open the previous release's dashboard in a new tab. ``no-cache`` still lets the
browser keep the shell, but it has to ask the server on every page load.

Only the shell is marked: a 200 HTML answer from the dashboard's catch-all page
route. Assets, API answers, docs, redirects and errors keep their own headers.
"""

from __future__ import annotations

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mira.dashboard.route_timing import SPA_SHELL, route_template


class ShellRevalidationMiddleware:
    """Pure ASGI middleware, so event streams pass through unbuffered."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_marked(message: Message) -> None:
            if message["type"] == "http.response.start" and message["status"] == 200:
                headers = MutableHeaders(raw=list(message.get("headers", ())))
                if (
                    headers.get("content-type", "").startswith("text/html")
                    and route_template(scope) == SPA_SHELL
                ):
                    headers["Cache-Control"] = "no-cache"
                    message = {**message, "headers": headers.raw}
            await send(message)

        await self.app(scope, receive, send_marked)
