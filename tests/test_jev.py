"""Jev is opt-in. No real credentials or network calls."""

from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mira.dashboard.api import router
from mira.registry import jev, jev_settings
from mira.registry.db import RegistryDB

pytestmark = pytest.mark.usefixtures("jev_wrapping_secret")


@pytest.fixture
def provider(monkeypatch):
    calls = []

    def post(url, *, headers, json, timeout):
        calls.append((headers, json))
        request = httpx.Request("POST", url)
        if headers["Authorization"] == "Bearer invalid":
            return httpx.Response(401, request=request, text="invalid")
        return httpx.Response(
            200, request=request, json={"answers": {"d0": {"type": "noul", "noul": 0.9}}}
        )

    monkeypatch.setattr(jev, "_post", post)
    return calls


@pytest.fixture
def settings_db(monkeypatch, tmp_path):
    with closing(RegistryDB(path=str(tmp_path / "registry.db"))) as db:
        monkeypatch.setattr(jev_settings, "settings", jev_settings.Settings())
        monkeypatch.setattr(jev_settings, "database", lambda: db)
        yield db


@pytest.fixture
def admin_client():
    app = FastAPI()
    app.include_router(router)

    @app.middleware("http")
    async def admin(request, call_next):
        request.state.user = SimpleNamespace(is_admin=request.headers.get("test-role") == "admin")
        return await call_next(request)

    return TestClient(app, headers={"test-role": "admin"})


def test_admin_lifecycle(provider, settings_db, admin_client, caplog, tmp_path):
    client = admin_client
    path = "/api/settings/jev"

    def enable(key):
        return client.put(path, json={"enabled": True, "api_key": key})

    assert client.get(path).json() == {"enabled": False}
    assert enable("invalid").status_code == 400
    assert not jev.key()
    assert enable("first-key").json() == {"enabled": True}
    assert enable("invalid").status_code == 400
    assert jev.key() == "first-key"
    assert enable("second-key").json() == {"enabled": True}
    assert jev.key() == "second-key"
    assert not (tmp_path / ".jev-key").exists()
    assert client.get(path).json() == {"enabled": True}
    assert "second-key" not in caplog.text
    assert client.put(path, json={"enabled": False}).json() == {"enabled": False}
    assert not jev.key()
    assert len(provider) == 4


def test_jev_settings_require_an_admin(provider, settings_db, admin_client):
    path = "/api/settings/jev"
    headers = {"test-role": "member"}
    assert admin_client.get(path, headers=headers).status_code == 403
    assert admin_client.put(path, headers=headers, json={"enabled": False}).status_code == 403
    assert not provider
    assert jev_settings.revision(settings_db) is None


def test_rotation_loses_to_a_disable_committed_during_validation(
    monkeypatch, settings_db, admin_client
):
    from mira.dashboard.routers import admin

    jev_settings.settings.save(settings_db, "previous", None)
    other_instance = jev_settings.Settings()

    async def validate(token):
        other_instance.save(settings_db, "", 1)

    monkeypatch.setattr(admin, "_validate_jev", validate)
    response = admin_client.put("/api/settings/jev", json={"enabled": True, "api_key": "loser"})
    assert response.status_code == 409
    assert "loser" not in response.text
    jev_settings.settings.refresh(settings_db)
    assert not jev.key()
    assert jev_settings.revision(settings_db) == 2


def test_failed_admin_save_keeps_previous_setting(
    provider, monkeypatch, settings_db, admin_client, caplog
):
    jev_settings.settings.save(settings_db, "previous", None)

    def fail(sql, params):
        raise RuntimeError("Sensitive parameter: synthetic-new-key")

    monkeypatch.setattr(settings_db, "execute_rowcount", fail)
    response = admin_client.put(
        "/api/settings/jev", json={"enabled": True, "api_key": "synthetic-new-key"}
    )
    assert response.status_code == 500
    assert "synthetic-new-key" not in response.text + caplog.text
    assert jev.key() == "previous"
    assert jev_settings.revision(settings_db) == 1


def _screen(ranked, pool, remainder=0, counted=()):
    from mira.registry.service import _JevScreen

    return _JevScreen(
        request=("", "", "", [], 0),
        ranked=[{"id": oid} for oid in ranked],
        remainder=remainder,
        pool={oid: {"id": oid} for oid in pool},
        counted=set(counted),
    )


def test_flagged_records_never_displace_any_candidate():
    from mira.registry.service import MAX_CANDIDATES

    full = [f"d{i}" for i in range(MAX_CANDIDATES - 1)] + ["org1"]
    screen = _screen(full, ["a", "b", "c"], remainder=3)
    merged, remainder = screen.merge(["c", "a", "b"])
    assert [r["id"] for r in merged] == [*full, "c", "a"]
    assert remainder == 3
    assert screen.merge([]) == (screen.ranked, 3)


def test_flagged_records_take_free_slots_and_two_more():
    from mira.registry.service import MAX_CANDIDATES

    ranked = [*(f"d{i}" for i in range(MAX_CANDIDATES - 3)), "org1"]
    screen = _screen(ranked, ["a", "b", "c", "d", "e"])
    merged, remainder = screen.merge(["c", "a", "b", "e", "d"])
    assert [r["id"] for r in merged] == [*ranked, "c", "a", "b", "e"]
    assert remainder == 0


def test_a_judged_stale_record_is_no_longer_counted_as_left_out():
    screen = _screen(["d0"], ["stale", "fresh"], remainder=1, counted=["stale"])
    merged, remainder = screen.merge(["stale"])
    assert [r["id"] for r in merged] == ["d0", "stale"]
    assert remainder == 0


@pytest.mark.parametrize("stall", [True, False])
def test_slow_body_closes_at_the_total_deadline(monkeypatch, stall):
    import asyncio
    from contextlib import asynccontextmanager

    closed = False
    interrupted = False

    async def chunks(chunk_size):
        nonlocal interrupted
        assert chunk_size == 65536
        yield b"{"
        for _ in range(100):
            try:
                await asyncio.sleep(5 if stall else 0.01)
            except asyncio.CancelledError:
                interrupted = True
                raise
            yield b" "

    @asynccontextmanager
    async def stream(self, method, url, **kwargs):
        nonlocal closed
        try:
            yield SimpleNamespace(aiter_bytes=chunks)
        finally:
            closed = True

    monkeypatch.setattr(httpx.AsyncClient, "stream", stream)
    client = httpx.AsyncClient()
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client)
    with pytest.raises(httpx.ReadTimeout):
        jev._post("https://example.com", headers={}, json={}, timeout=0.2)
    assert closed and (interrupted or not stall)


def test_a_busy_pool_skips_jev_and_says_so(monkeypatch, caplog):
    monkeypatch.setattr(jev, "_slots", __import__("threading").BoundedSemaphore(1))
    jev._slots.acquire()
    assert jev.rank("t", "s", jev.SEARCH, [{"id": "d1", "title": "x"}], 1) == []
    assert "slot" in caplog.text


def test_the_screen_repr_omits_the_key():
    from mira.registry.service import _JevScreen

    screen = _JevScreen(
        request=("secret-example", "", "", [], 0), ranked=[], remainder=0, pool={}, counted=set()
    )
    assert "secret-example" not in repr(screen)


def test_admin_get_explains_unreadable_key_and_allows_replacement(
    provider, settings_db, admin_client, monkeypatch
):
    path = "/api/settings/jev"
    assert admin_client.put(path, json={"enabled": True, "api_key": "previous"}).is_success
    monkeypatch.setenv("MIRA_WEBHOOK_SECRET", "rotated-example")
    jev_settings.settings.refresh(settings_db)
    response = admin_client.get(path)
    assert response.status_code == 200
    assert response.json()["enabled"] is False
    assert "enter the typesafe api key again" in response.json()["warning"].lower()
    assert "previous" not in response.text and "rotated-example" not in response.text
    response = admin_client.put(path, json={"enabled": True, "api_key": "replacement"})
    assert response.json() == {"enabled": True}
    assert admin_client.get(path).json() == response.json()


def test_admin_cannot_enable_without_a_wrapping_secret(
    provider, settings_db, admin_client, monkeypatch
):
    monkeypatch.delenv("MIRA_WEBHOOK_SECRET")
    path = "/api/settings/jev"
    denied = admin_client.put(path, json={"enabled": True, "api_key": "unused-example"})
    assert denied.status_code == 503
    assert admin_client.get(path).json()["warning"] == jev_settings.MISSING_SECRET_MESSAGE
    assert not provider
    assert jev_settings.revision(settings_db) is None
    disabled = admin_client.put(path, json={"enabled": False})
    assert disabled.status_code == 200
    assert disabled.json() == {"enabled": False, "warning": jev_settings.MISSING_SECRET_MESSAGE}
    assert disabled.json() == admin_client.get(path).json()
