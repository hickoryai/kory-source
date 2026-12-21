"""BASE_PATH: serve the dashboard under a URL prefix; unset changes nothing."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mira.base_path import normalize_base_path
from mira.dashboard.db import AppDatabase
from mira.platforms.github.auth import GitHubAppAuth
from mira.platforms.server import create_app

INDEX = (
    '<html><head><script>window.__BASE_PATH__ = ""; window.__withBase = (p) => p</script>'
    '<link rel="icon" href="/kory-green.png">'
    '<script type="module" src="/assets/index-abc.js"></script></head></html>'
)
CSS = "@font-face{src:url(/assets/inter.woff2)}"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ""),
        ("", ""),
        ("/", ""),
        ("source", "/source"),
        ("/source/", "/source"),
        ("/a/b", "/a/b"),
    ],
)
def test_normalize(raw: str | None, expected: str) -> None:
    assert normalize_base_path(raw) == expected


@pytest.mark.parametrize("raw", ["/a/../b", "/a//b", "/a b", "/..", "http://x"])
def test_normalize_rejects(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_base_path(raw)


def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base: str | None) -> TestClient:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(INDEX)
    (dist / "assets" / "index-abc.js").write_text("console.log(1)")
    (dist / "assets" / "app.css").write_text(CSS)
    (dist / "kory-green.png").write_bytes(b"png")
    monkeypatch.setenv("MIRA_UI_DIST", str(dist))
    if base is None:
        monkeypatch.delenv("BASE_PATH", raising=False)
    else:
        monkeypatch.setenv("BASE_PATH", base)
    app = create_app(app_auth=GitHubAppAuth(app_id="1", private_key="k"), webhook_secret="s")
    return TestClient(app, follow_redirects=False)


def test_unset_is_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    c = _client(tmp_path, monkeypatch, None)
    assert c.get("/").text == INDEX
    assert c.get("/work/1").text == INDEX
    assert c.get("/assets/app.css").text == CSS
    assert c.get("/api/auth/config").json()["provider"] == "password"
    assert c.get("/source/").text == INDEX  # SPA fallback, as before


def test_prefixed_shell_assets_and_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    c = _client(tmp_path, monkeypatch, "/source")
    for path in ("/source", "/source/", "/source/work/1"):
        html = c.get(path).text
        assert 'window.__BASE_PATH__ = "/source"' in html
        assert 'href="/source/kory-green.png"' in html
        assert 'src="/source/assets/index-abc.js"' in html
    assert c.get("/source/assets/index-abc.js").text == "console.log(1)"
    assert "url(/source/assets/inter.woff2)" in c.get("/source/assets/app.css").text
    assert c.get("/source/kory-green.png").content == b"png"
    assert c.get("/source/api/auth/config").json()["provider"] == "password"
    assert c.get("/source/api/nope").status_code == 401  # reaches auth, not the SPA shell


def test_unprefixed_is_not_found_but_health_is_served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = _client(tmp_path, monkeypatch, "/source")
    assert c.get("/").status_code == 404
    assert c.get("/api/auth/config").status_code == 404
    assert c.get("/assets/index-abc.js").status_code == 404
    assert c.get("/sourcery").status_code == 404
    assert c.get("/health").status_code != 404


def _login_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base: str | None):
    db = AppDatabase(url=str(tmp_path / "app.db"), admin_password="throwaway-test-password")
    monkeypatch.setattr("mira.dashboard.api._app_db", db)
    return _client(tmp_path, monkeypatch, base)


def _cookie_paths(response) -> list[str]:  # noqa: ANN001
    return [
        part.strip()[len("Path=") :]
        for header in response.headers.get_list("set-cookie")
        for part in header.split(";")
        if part.strip().startswith("Path=")
    ]


@pytest.mark.parametrize(
    ("base", "prefix", "path"), [("/source", "/source", "/source"), (None, "", "/")]
)
def test_session_cookie_path_and_logout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base: str | None, prefix: str, path: str
) -> None:
    c = _login_client(tmp_path, monkeypatch, base)
    creds = {"username": "admin", "password": "throwaway-test-password"}
    login = c.post(f"{prefix}/api/auth/login", json=creds)
    assert login.status_code == 200
    assert _cookie_paths(login) == [path]
    assert c.get(f"{prefix}/api/auth/me").status_code == 200

    logout = c.post(f"{prefix}/api/auth/logout")
    assert logout.status_code == 200
    cleared = logout.headers.get_list("set-cookie")
    assert cleared and all("mira_session=" in h for h in cleared)
    assert _cookie_paths(logout) == [path]


def test_mcp_and_webhook_routes_follow_the_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = _client(tmp_path, monkeypatch, "/source")
    # MCP: reachable (its own auth answers, not a 404) only under the prefix.
    assert c.get("/source/mcp").status_code == 405
    assert c.get("/mcp").status_code == 404
    assert c.post("/source/mcp", json={}).status_code not in (404, 405)
    assert c.post("/mcp", json={}).status_code == 404
    # Webhooks: signature check answers under the prefix only.
    for route in ("/github/webhook", "/webhook"):
        assert c.post(f"/source{route}", content=b"{}").status_code == 401
        assert c.post(route, content=b"{}").status_code == 404


def test_docs_point_at_the_prefixed_openapi(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = _client(tmp_path, monkeypatch, "/source")
    assert "'/source/openapi.json'" in c.get("/source/docs").text
    schema = c.get("/source/openapi.json").json()
    assert schema["info"]["title"] == "Kory Source"
    assert schema["servers"][0]["url"] == "/source"
    assert c.get("/openapi.json").status_code == 404


def test_missing_asset_is_not_found_not_the_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = _client(tmp_path, monkeypatch, "/source")
    assert c.get("/source/assets/missing-123.js").status_code == 404
    assert c.get("/source/assets/missing.css").status_code == 404


def test_redirects_gain_the_prefix_once() -> None:
    import asyncio

    from mira.base_path import BasePathMiddleware

    async def app(scope, receive, send):  # noqa: ANN001
        target = {
            "/a": b"/login",
            "/b": b"/source/login",
            "/c": b"https://x.test/y",
            "/d": b"/source#section",
            "/e": b"/login#section",
            "/f": b"http://app.test/work/",
            "/g": b"http://APP.test/source/work",
            "/h": b"https://other.test/work",
            "/i": b"http://app.test",
            "/j": b"http://app.test?next=1",
        }[scope["path"]]
        await send(
            {"type": "http.response.start", "status": 307, "headers": [(b"location", target)]}
        )
        await send({"type": "http.response.body", "body": b""})

    async def location(path: str) -> bytes:
        sent: list = []

        async def send(message):  # noqa: ANN001
            sent.append(message)

        mw = BasePathMiddleware(app, "/source")
        scope = {"type": "http", "path": f"/source{path}", "headers": [(b"host", b"app.test")]}
        await mw(scope, None, send)
        return dict(sent[0]["headers"])[b"location"]

    assert asyncio.run(location("/a")) == b"/source/login"
    assert asyncio.run(location("/b")) == b"/source/login"
    assert asyncio.run(location("/c")) == b"https://x.test/y"
    assert asyncio.run(location("/d")) == b"/source#section"
    assert asyncio.run(location("/e")) == b"/source/login#section"
    assert asyncio.run(location("/f")) == b"http://app.test/source/work/"
    assert asyncio.run(location("/g")) == b"http://APP.test/source/work"
    assert asyncio.run(location("/h")) == b"https://other.test/work"
    assert asyncio.run(location("/i")) == b"http://app.test/source"
    assert asyncio.run(location("/j")) == b"http://app.test/source/?next=1"


def test_trailing_slash_redirect_stays_under_the_prefix() -> None:
    from fastapi import FastAPI

    from mira.base_path import BasePathMiddleware

    app = FastAPI()

    @app.get("/items")
    async def items() -> dict:
        return {}

    app.add_middleware(BasePathMiddleware, base="/source")
    c = TestClient(app, follow_redirects=False)
    r = c.get("/source/items/")
    assert r.status_code == 307
    assert r.headers["location"] == "http://testserver/source/items"
    assert c.get(r.headers["location"]).status_code == 200


def test_prefix_applies_without_a_ui_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MIRA_UI_DIST", str(tmp_path / "absent"))
    monkeypatch.setattr("mira.platforms.server.Path.is_dir", lambda self: False)
    monkeypatch.setenv("BASE_PATH", "/source")
    app = create_app(app_auth=GitHubAppAuth(app_id="1", private_key="k"), webhook_secret="s")
    from mira.base_path import BasePathMiddleware

    assert sum(m.cls is BasePathMiddleware for m in app.user_middleware) == 1
    c = TestClient(app, follow_redirects=False)
    assert c.get("/source/api/auth/config").json()["provider"] == "password"
    assert c.get("/api/auth/config").status_code == 404
    assert c.get("/health").status_code != 404
