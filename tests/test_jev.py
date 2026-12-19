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

    monkeypatch.setattr(httpx, "post", post)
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
    assert enable("second-key").json() == {"enabled": True}
    assert jev.key() == "second-key"
    assert (tmp_path / ".jev-key").stat().st_mode & 0o777 == 0o600
    assert client.get(path).json() == {"enabled": True}
    assert "second-key" not in caplog.text
    assert client.put(path, json={"enabled": False}).json() == {"enabled": False}
    assert not jev.key()
    assert len(provider) == 4
