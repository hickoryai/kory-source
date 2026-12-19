"""Jev is opt-in. No real credentials or network calls."""

from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mira.dashboard.api import router
from mira.registry import jev


@pytest.fixture
def provider(monkeypatch, tmp_path):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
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


def test_admin_lifecycle(provider, caplog, tmp_path):
    app = FastAPI()
    app.include_router(router)

    @app.middleware("http")
    async def admin(request, call_next):
        request.state.user = SimpleNamespace(is_admin=True)
        return await call_next(request)

    client = TestClient(app)
    path = "/api/settings/jev"

    def enable(key):
        return client.put(path, json={"enabled": True, "api_key": key})

    assert client.get(path).json() == {"enabled": False}
    assert enable("invalid").status_code == 400
    assert not jev.key()
    assert enable("first-key").json() == {"enabled": True}
    assert enable("invalid").status_code == 400
    assert jev.key() == "first-key"
    with jev.settings_lock():
        assert enable("overlapping").status_code == 409
        assert client.put(path, json={"enabled": False}).status_code == 409
    assert jev.key() == "first-key"
    assert enable("second-key").json() == {"enabled": True}
    assert jev.key() == "second-key"
    assert (tmp_path / ".jev-key").stat().st_mode & 0o777 == 0o600
    assert client.get(path).json() == {"enabled": True}
    assert "second-key" not in caplog.text
    assert client.put(path, json={"enabled": False}).json() == {"enabled": False}
    assert not jev.key()
    assert len(provider) == 4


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
    screen = _screen(full, ["new"], remainder=3)
    assert screen.merge(["new"]) == (screen.ranked, 3)


def test_flagged_records_take_only_free_slots():
    from mira.registry.service import MAX_CANDIDATES

    ranked = [*(f"d{i}" for i in range(MAX_CANDIDATES - 3)), "org1"]
    screen = _screen(ranked, ["a", "b", "c"])
    merged, remainder = screen.merge(["c", "a", "b"])
    assert [r["id"] for r in merged] == [*ranked, "c", "a"]
    assert remainder == 0


def test_a_judged_stale_record_is_no_longer_counted_as_left_out():
    screen = _screen(["d0"], ["stale", "fresh"], remainder=1, counted=["stale"])
    merged, remainder = screen.merge(["stale"])
    assert [r["id"] for r in merged] == ["d0", "stale"]
    assert remainder == 0


def test_a_trickling_response_stops_at_the_total_deadline(monkeypatch):
    from contextlib import contextmanager

    clock = iter(range(100))
    monkeypatch.setattr(jev.time, "monotonic", lambda: next(clock))

    @contextmanager
    def stream(method, url, **kwargs):
        response = httpx.Response(200, request=httpx.Request(method, url))
        response.iter_bytes = lambda: iter([b"{"] * 50)
        yield response

    monkeypatch.setattr(jev._client, "stream", stream)
    with pytest.raises(httpx.ReadTimeout):
        jev._post("https://example.com", headers={}, json={}, timeout=3)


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
