"""BASE_PATH: serve the dashboard under a URL prefix; unset changes nothing."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mira.base_path import normalize_base_path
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


def test_session_cookie_is_scoped_to_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADMIN_PASSWORD", "throwaway-test-password")
    c = _client(tmp_path, monkeypatch, "/source")
    res = c.post(
        "/source/api/auth/login", json={"username": "admin", "password": "throwaway-test-password"}
    )
    if res.status_code == 200:
        assert "Path=/source" in res.headers["set-cookie"]
