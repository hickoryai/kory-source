"""HAI-15669: one ``route_timing`` stdout line per request, for a log-based metric.

The field set is a contract with the log-based metric that reads it, so the
exact keys and types are pinned here. Every record, ticket and repository here
is synthetic.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from mira.dashboard import route_timing
from mira.dashboard.route_timing import ROUTE_TIMING_FIELDS, RouteTimingMiddleware
from mira.registry import Actor, set_registry
from mira.registry.db import RegistryDB
from mira.registry.service import Registry

PERSON = Actor("human", "pat@example.com")


def lines(capsys) -> list[dict]:
    out = capsys.readouterr().out
    return [
        json.loads(line)
        for line in out.splitlines()
        if line.startswith("{") and '"event":"route_timing"' in line
    ]


@pytest.fixture
def reg(tmp_path):
    registry = Registry(RegistryDB(path=str(tmp_path / "r.db")), judge=None, clock=lambda: 1e9)
    set_registry(registry)
    yield registry
    set_registry(None)


@pytest.fixture
def registry_client(reg):
    from mira.registry import install

    app = FastAPI()

    @app.middleware("http")
    async def user(request: Request, call_next):
        request.state.user = type("U", (), {"username": "pat", "is_admin": True})()
        return await call_next(request)

    install(app)
    app.add_middleware(RouteTimingMiddleware)
    return TestClient(app)


@pytest.fixture
def small_client():
    app = FastAPI()

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    @app.get("/api/thing/{thing_id}")
    def thing(thing_id: str) -> dict:
        if thing_id == "missing":
            raise HTTPException(status_code=404)
        if thing_id == "broken":
            raise HTTPException(status_code=500)
        if thing_id == "boom":
            raise RuntimeError("boom")
        return {"id": thing_id}

    @app.get("/assets/{name}")
    def asset(name: str) -> dict:
        return {"name": name}

    @app.get("/{full_path:path}")
    def spa_fallback(full_path: str) -> dict:
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404)
        return {"shell": True}

    app.add_middleware(RouteTimingMiddleware)
    return TestClient(app, raise_server_exceptions=False)


def test_field_set_is_the_log_metric_contract(small_client, capsys):
    small_client.get("/api/thing/abc-123")
    (line,) = lines(capsys)
    assert tuple(line) == ROUTE_TIMING_FIELDS
    assert set(line) == {"event", "route", "method", "status_class", "outcome", "duration_ms"}
    assert line["event"] == "route_timing"
    assert all(isinstance(line[k], str) for k in ROUTE_TIMING_FIELDS if k != "duration_ms")
    assert isinstance(line["duration_ms"], (int, float)) and line["duration_ms"] >= 0
    assert (line["route"], line["method"]) == ("/api/thing/{thing_id}", "GET")
    assert line["status_class"] == "2xx" and line["outcome"] == "ok"


def test_work_list_search_and_ticket_read_log_their_templates(reg, registry_client, capsys):
    obj = asyncio.run(
        reg.put_work({"title": "Sync widgets", "scope": "org", "ticket": "TST-4242"}, PERSON)
    )
    assert registry_client.get("/api/registry/work").status_code == 200
    assert registry_client.get("/api/registry/work", params={"q": "widgets"}).status_code == 200
    assert registry_client.get("/api/registry/work/tst-4242").status_code == 200

    got = lines(capsys)
    assert [(g["route"], g["method"], g["outcome"]) for g in got] == [
        ("/api/registry/work", "GET", "ok"),
        ("/api/registry/work", "GET", "ok"),
        ("/api/registry/work/{work_id}", "GET", "ok"),
    ]
    raw = json.dumps(got)
    for leaked in ("widgets", "tst-4242", "TST-4242", obj["id"], "?"):
        assert leaked not in raw


@pytest.mark.parametrize(
    ("path", "status_class", "outcome"),
    [
        ("/api/thing/missing", "4xx", "client_error"),
        ("/api/thing/broken", "5xx", "server_error"),
        ("/api/thing/boom", "5xx", "exception"),
    ],
)
def test_errors_are_tagged(small_client, capsys, path, status_class, outcome):
    small_client.get(path)
    (line,) = lines(capsys)
    assert (line["route"], line["status_class"], line["outcome"]) == (
        "/api/thing/{thing_id}",
        status_class,
        outcome,
    )


def test_exception_still_propagates(capsys):
    app = FastAPI()

    @app.get("/api/boom")
    def boom() -> dict:
        raise RuntimeError("boom")

    app.add_middleware(RouteTimingMiddleware)
    with pytest.raises(RuntimeError, match="boom"):
        TestClient(app).get("/api/boom")
    (line,) = lines(capsys)
    assert line["outcome"] == "exception"


def test_spa_shell_and_unmatched(capsys):
    app = FastAPI()

    @app.get("/{full_path:path}")
    def spa_fallback(full_path: str) -> dict:
        return {"shell": True}

    app.add_middleware(RouteTimingMiddleware)
    TestClient(app).get("/work/TST-1")

    bare = FastAPI()
    bare.add_middleware(RouteTimingMiddleware)
    TestClient(bare).get("/nowhere/7")

    got = lines(capsys)
    assert [(g["route"], g["outcome"]) for g in got] == [
        ("spa_shell", "ok"),
        ("unmatched", "client_error"),
    ]


def test_request_refused_before_routing_keeps_its_template(capsys):
    from starlette.responses import JSONResponse

    app = FastAPI()

    @app.get("/api/registry/work/{work_id}")
    def work_view(work_id: str) -> dict:
        return {"id": work_id}

    @app.middleware("http")
    async def refuse(request: Request, call_next):
        return JSONResponse({"detail": "sign in"}, status_code=401)

    app.add_middleware(RouteTimingMiddleware)
    TestClient(app).get("/api/registry/work/TST-9")
    TestClient(app).post("/api/registry/work/TST-9")
    TestClient(app).get("/elsewhere")
    got = lines(capsys)
    assert [(g["route"], g["status_class"]) for g in got] == [
        ("/api/registry/work/{work_id}", "4xx"),
        ("/api/registry/work/{work_id}", "4xx"),
        ("unmatched", "4xx"),
    ]


def test_assets_and_health_are_not_logged(small_client, capsys):
    assert small_client.get("/health").status_code == 200
    assert small_client.get("/assets/index-abc.js").status_code == 200
    assert lines(capsys) == []


def test_unusual_methods_collapse(small_client, capsys):
    small_client.request("PROPFIND", "/api/thing/abc")
    (line,) = lines(capsys)
    assert line["method"] == "OTHER"


def test_disconnect_is_tagged():
    written: list[dict] = []

    async def app(scope, receive, send):
        await receive()
        message = await receive()
        assert message["type"] == "http.disconnect"
        raise asyncio.CancelledError

    messages = iter(
        [
            {"type": "http.request", "body": b"", "more_body": False},
            {"type": "http.disconnect"},
        ]
    )

    async def receive():
        return next(messages)

    async def send(message):
        raise AssertionError("nothing is sent")

    async def run():
        orig = route_timing._emit
        route_timing._emit = written.append
        try:
            with pytest.raises(asyncio.CancelledError):
                await RouteTimingMiddleware(app)(
                    {"type": "http", "method": "GET", "path": "/api/x"}, receive, send
                )
        finally:
            route_timing._emit = orig

    asyncio.run(run())
    assert [(w["route"], w["status_class"], w["outcome"]) for w in written] == [
        ("unmatched", "5xx", "disconnected")
    ]


def test_broken_stdout_leaves_the_response_unchanged(small_client, monkeypatch):
    class Broken:
        def write(self, _):
            raise OSError("stdout closed")

        def flush(self):
            raise OSError("stdout closed")

    monkeypatch.setattr(route_timing.sys, "stdout", Broken())
    resp = small_client.get("/api/thing/abc")
    assert resp.status_code == 200 and resp.json() == {"id": "abc"}


def test_dashboard_wires_timing_outermost():
    from mira.dashboard.api import app

    assert app.user_middleware[0].cls is RouteTimingMiddleware


@pytest.mark.parametrize("ui_build", [False, True], ids=["api_only", "with_ui_build"])
def test_production_app_refused_at_sign_in_keeps_its_template(
    tmp_path, monkeypatch, capsys, ui_build
):
    """HAI-15684: the production app logs a sign-in refusal on its route's template.

    Newer FastAPI wraps each ``include_router`` in a container route with no
    path. The pre-routing match must look inside it, not log ``unmatched``.
    """
    from mira.platforms import server

    if ui_build:
        dist = tmp_path / "dist"
        (dist / "assets").mkdir(parents=True)
        (dist / "index.html").write_text("<!doctype html>")
        monkeypatch.setenv("MIRA_UI_DIST", str(dist))
    else:
        # Every UI build candidate resolves to a folder that does not exist.
        missing = tmp_path / "a" / "b" / "c" / "d" / "missing"
        monkeypatch.delenv("MIRA_UI_DIST", raising=False)
        monkeypatch.setattr(server, "Path", lambda *_: missing)
    app = server.create_app()
    client = TestClient(app)
    capsys.readouterr()

    assert client.get("/api/registry/work").status_code == 401
    assert client.get("/api/registry/work/TST-9").status_code == 401
    client.get("/api/not-a-route")
    got = lines(capsys)
    assert [(g["route"], g["status_class"]) for g in got] == [
        ("/api/registry/work", "4xx"),
        ("/api/registry/work/{work_id}", "4xx"),
        ("spa_shell" if ui_build else "unmatched", "4xx"),
    ]


def test_refused_request_inside_a_pathless_container_keeps_its_template(capsys):
    """A route nested in a container with no path of its own keeps the leaf template."""
    from starlette.responses import JSONResponse
    from starlette.routing import Mount, Route

    async def work_view(request):
        return JSONResponse({})

    app = FastAPI()
    app.router.routes.append(
        Mount("", routes=[Mount("", routes=[Route("/api/registry/work/{work_id}", work_view)])])
    )

    @app.middleware("http")
    async def refuse(request: Request, call_next):
        return JSONResponse({"detail": "sign in"}, status_code=401)

    app.add_middleware(RouteTimingMiddleware)
    client = TestClient(app)
    client.get("/api/registry/work/TST-9")
    client.get("/api/elsewhere")
    assert [g["route"] for g in lines(capsys)] == ["/api/registry/work/{work_id}", "unmatched"]
