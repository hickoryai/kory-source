"""The dashboard's page shell is revalidated on every load; nothing else changes."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.testclient import TestClient

from mira.platforms.github.auth import GitHubAppAuth
from mira.platforms.server import create_app
from mira.registry.shell_cache import ShellRevalidationMiddleware

INDEX = (
    '<html><head><script>window.__BASE_PATH__ = ""; window.__withBase = (p) => p</script>'
    '<script type="module" src="/assets/index-{release}.js"></script></head></html>'
)


@pytest.fixture(params=["", "/source"], ids=["root", "prefix"])
def base(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def dist(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(INDEX.replace("{release}", "old"))
    (dist / "assets" / "index-old.js").write_text("console.log(1)")
    (dist / "assets" / "app.css").write_text("body{}")
    (dist / "kory-green.png").write_bytes(b"png")
    return dist


@pytest.fixture
def client(dist: Path, base: str, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("MIRA_UI_DIST", str(dist))
    monkeypatch.setenv("BASE_PATH", base)
    app = create_app(app_auth=GitHubAppAuth(app_id="1", private_key="k"), webhook_secret="s")
    return TestClient(app, follow_redirects=False)


@pytest.mark.parametrize(
    "path", ["/", "/activity", "/decisions/dec_1", "/learnings", "/index.html"]
)
def test_shell_is_revalidated(client: TestClient, base: str, path: str) -> None:
    res = client.get(base + path)
    assert res.status_code == 200
    assert "/assets/index-old.js" in res.text
    assert res.headers.get_list("cache-control") == ["no-cache"]


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("/assets/index-old.js", 200),
        ("/assets/app.css", 200),
        ("/assets/gone.js", 404),
        ("/kory-green.png", 200),
        ("/docs", 200),
        ("/openapi.json", 200),
        ("/health", 200),
        ("/api/stats", 401),
        ("/webhook", 404),
    ],
)
def test_other_answers_get_no_header(client: TestClient, base: str, path: str, status: int) -> None:
    res = client.get(base + path)
    assert res.status_code == status
    assert "cache-control" not in res.headers


def test_api_keeps_its_own_cache_policy(client: TestClient, base: str) -> None:
    res = client.get(f"{base}/api/auth/config")
    assert res.status_code == 200
    assert res.headers["cache-control"] == "no-store"


def test_conditional_shell_request_gets_the_new_release(
    client: TestClient, dist: Path, base: str
) -> None:
    first = client.get(f"{base}/")
    validators = {
        ask: first.headers[given]
        for ask, given in (("If-None-Match", "etag"), ("If-Modified-Since", "last-modified"))
        if given in first.headers
    }
    # The prefixed shell is rewritten per request and carries no validators.
    assert bool(validators) is (base == "")

    index = dist / "index.html"
    index.write_text(INDEX.replace("{release}", "new"))
    later = index.stat().st_mtime + 60
    os.utime(index, (later, later))

    res = client.get(f"{base}/", headers=validators)
    assert res.status_code == 200
    assert "/assets/index-new.js" in res.text
    assert res.headers["cache-control"] == "no-cache"


def test_redirects_errors_and_other_html_pages_are_left_alone() -> None:
    app = FastAPI()

    @app.get("/report")
    def report() -> HTMLResponse:
        return HTMLResponse("<p>report</p>")

    @app.get("/{full_path:path}")
    def spa(full_path: str) -> HTMLResponse:
        if full_path == "moved":
            return RedirectResponse("/login", headers={"content-type": "text/html"})  # type: ignore[return-value]
        return HTMLResponse("<p>page</p>", status_code=404 if full_path == "gone" else 200)

    app.add_middleware(ShellRevalidationMiddleware)
    client = TestClient(app, follow_redirects=False)

    assert client.get("/work").headers["cache-control"] == "no-cache"
    for path, status in (("/report", 200), ("/moved", 307), ("/gone", 404)):
        res = client.get(path)
        assert res.status_code == status
        assert "cache-control" not in res.headers
