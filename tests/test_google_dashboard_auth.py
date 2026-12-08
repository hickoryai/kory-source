from __future__ import annotations

import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mira.dashboard import google_auth
from mira.dashboard.auth import AuthMiddleware, create_auth_router
from mira.dashboard.db import AppDatabase
from tests.server_db import BACKENDS, app_database

ORIGIN = "https://source.example.com"
CONFIG = {
    "AUTH_PROVIDER": "google",
    "AUTH_GOOGLE_CLIENT_ID": "12345-example.apps.googleusercontent.com",
    "AUTH_GOOGLE_CLIENT_SECRET": "test-secret",
    "AUTH_GOOGLE_ALLOWED_DOMAINS": "example.com",
    "AUTH_GOOGLE_ALLOWED_EMAILS": "outside@example.net",
    "AUTH_PUBLIC_BASE_URLS": f"{ORIGIN},https://alternate.example.com",
    "AUTH_ADMIN_EMAILS": "owner@example.com",
}


@pytest.fixture(autouse=True)
def clean_auth_env(monkeypatch):
    for name in (*CONFIG, "AUTH_GOOGLE_CLIENT_SECRET_SECRET_ID", "GOOGLE_CLOUD_PROJECT"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def db(tmp_path):
    return AppDatabase(str(tmp_path / "app.db"), admin_password="existing-password")


def make_client(db, base_url=ORIGIN):
    app = FastAPI()
    app.add_middleware(AuthMiddleware, db=db)
    app.include_router(create_auth_router(db))

    @app.get("/health")
    @app.get("/mcp")
    @app.get("/webhook/github")
    def service_route():
        return {"ok": True}

    return TestClient(app, base_url=base_url)


@pytest.fixture
def google_client(db, monkeypatch):
    for key, value in CONFIG.items():
        monkeypatch.setenv(key, value)
    return make_client(db)


def start(client):
    response = client.get("/api/auth/google/start", follow_redirects=False)
    assert response.status_code == 303
    return response, {
        key: value[0]
        for key, value in parse_qs(urlsplit(response.headers["location"]).query).items()
    }


def test_password_is_default(db):
    client = make_client(db)
    assert client.get("/api/auth/config").json() == {"provider": "password", "configured": True}
    assert client.get("/api/auth/google/start").status_code == 404
    credentials = {"username": "admin", "password": "existing-password"}
    assert client.post("/api/auth/login", json=credentials).status_code == 200
    assert client.get("/api/auth/me").json()["is_admin"] is True


def test_only_public_settings_are_exposed(google_client, db):
    assert google_client.get("/api/auth/config").json() == {
        "provider": "google",
        "configured": True,
    }
    assert google_client.post("/api/auth/login").status_code == 404
    admin = db.authenticate("admin", "existing-password")
    assert admin is not None
    google_client.cookies.set("mira_session", db.create_session(admin.id))
    assert google_client.get("/api/auth/me").status_code == 401


@pytest.mark.parametrize("provider", ["google", "iap", "custom"])
def test_incomplete_or_unsupported_provider_fails_closed(db, monkeypatch, provider):
    monkeypatch.setenv("AUTH_PROVIDER", provider)
    client = make_client(db)
    assert client.get("/api/auth/config").json()["configured"] is False
    assert client.get("/api/auth/google/start").status_code == 503
    assert client.get("/api/auth/google/callback").status_code == 503
    assert client.post("/api/auth/login").status_code == (404 if provider == "google" else 503)
    for path in ("/health", "/mcp", "/webhook/github"):
        assert client.get(path).status_code == 200


def test_both_allowlists_empty_fail_closed(db, google_client, monkeypatch):
    monkeypatch.delenv("AUTH_GOOGLE_ALLOWED_DOMAINS")
    monkeypatch.delenv("AUTH_GOOGLE_ALLOWED_EMAILS")
    assert make_client(db).get("/api/auth/google/start").status_code == 503


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("AUTH_GOOGLE_CLIENT_ID", "malformed-client-id"),
        ("AUTH_GOOGLE_ALLOWED_DOMAINS", "@example.com"),
        ("AUTH_GOOGLE_ALLOWED_EMAILS", "reviewer"),
        ("AUTH_PUBLIC_BASE_URLS", "http://source.example.com"),
    ],
)
def test_invalid_google_settings_are_unavailable(db, google_client, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    client = make_client(db)
    assert client.get("/api/auth/config").json()["configured"] is False
    assert client.get("/api/auth/google/start").status_code == 503


def test_origin_and_flow_cookie(google_client):
    response, params = start(google_client)
    assert response.headers["location"].startswith("https://accounts.google.com/")
    assert params["redirect_uri"] == f"{ORIGIN}/api/auth/google/callback"
    assert params["code_challenge_method"] == "S256"
    cookie = response.headers["set-cookie"]
    assert cookie.startswith("__Host-mira_google_flow=")
    assert all(
        attribute in cookie for attribute in ("HttpOnly", "Secure", "SameSite=lax", "Path=/")
    )
    assert (
        google_client.get(
            "https://alternate.example.com/api/auth/google/start", follow_redirects=False
        ).status_code
        == 303
    )
    assert google_client.get("https://unknown.example.com/api/auth/google/start").status_code == 400
    assert (
        google_client.get(
            "/api/auth/google/callback?code=code&state=wrong", follow_redirects=False
        ).headers["location"]
        == "/login?google=failed"
    )
    assert google_client.get("/api/auth/me").status_code == 401


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.mark.parametrize(
    ("claims_override", "success", "admin"),
    [
        ({}, True, True),
        ({"hd": "", "email": "Outside@Example.net"}, True, False),
        ({"hd": ""}, False, False),
        ({"email_verified": False}, False, False),
        ({"aud": "other-client"}, False, False),
        ({"nonce": "other-flow"}, False, False),
        ({"iss": "https://identity.example.com"}, False, False),
    ],
)
def test_authorization_code_callback(
    google_client, db, signing_key, monkeypatch, claims_override, success, admin
):
    _, params = start(google_client)
    now = int(time.time())
    claims = {
        "iss": "https://accounts.google.com",
        "sub": "example-sub",
        "aud": CONFIG["AUTH_GOOGLE_CLIENT_ID"],
        "iat": now,
        "exp": now + 60,
        "email": "Owner@Example.com",
        "email_verified": True,
        "hd": "example.com",
        "nonce": params["nonce"],
        **claims_override,
    }
    token = jwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": "key"})
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key(), as_dict=True)
    jwk["kid"] = "key"
    client_factory = httpx.Client

    def exchange(request):
        if request.method == "POST":
            assert str(request.url) == google_auth._TOKEN_ENDPOINT
            form = parse_qs(request.content.decode())
            assert form["client_secret"] == [CONFIG["AUTH_GOOGLE_CLIENT_SECRET"]]
            assert form["redirect_uri"] == [params["redirect_uri"]]
            assert form["code_verifier"]
            return httpx.Response(200, json={"id_token": token})
        assert str(request.url) == google_auth._KEYS_ENDPOINT
        return httpx.Response(200, json={"keys": [jwk]})

    monkeypatch.setattr(
        google_auth.httpx,
        "Client",
        lambda **kwargs: client_factory(transport=httpx.MockTransport(exchange), **kwargs),
    )
    response = google_client.get(
        "/api/auth/google/callback",
        params={"code": "test-code", "state": params["state"]},
        follow_redirects=False,
    )
    assert response.status_code == 303
    me = google_client.get("/api/auth/me")
    if success:
        assert response.headers["location"] == "/"
        assert me.json()["username"] == claims["email"].lower()
        assert me.json()["is_admin"] is admin
        assert db.authenticate(claims["email"].lower(), "existing-password") is None
    else:
        assert response.headers["location"] == "/login?google=failed"
        assert me.status_code == 401


@pytest.mark.parametrize("backend", BACKENDS)
def test_google_user_keeps_id_and_updates_admin(backend, tmp_path):
    with app_database(backend, str(tmp_path / "app.db")) as db:
        existing = db.create_user("member@example.com", "password")
        member = db.google_user("subject", "member@example.com", True)
        assert member is not None and member.id == existing.id and member.is_admin
        returning = db.google_user("subject", "renamed@example.com", False)
        assert returning is not None and returning.id == member.id and not returning.is_admin
        assert db.google_user("different-subject", "member@example.com", True) is None
        assert db.google_user("new-subject", "new@example.com", False) is not None


def test_unavailable_managed_secret_is_login_failure(db, google_client, monkeypatch):
    monkeypatch.delenv("AUTH_GOOGLE_CLIENT_SECRET")
    monkeypatch.setenv("AUTH_GOOGLE_CLIENT_SECRET_SECRET_ID", "example-source-login")

    def unavailable(_):
        raise httpx.ConnectError("unavailable")

    monkeypatch.setattr(google_auth, "_secret_manager_value", unavailable)
    client = make_client(db)
    assert client.get("/api/auth/config").json()["configured"] is False
    assert client.get("/api/auth/google/start").status_code == 503
    assert client.get("/health").status_code == 200


def test_deployment_defaults_and_docs_are_organization_neutral():
    root = Path(__file__).resolve().parents[1]
    for path in (
        root / "src/mira/dashboard/google_auth.py",
        root / "src/mira/dashboard/auth.py",
        root / "docs/sign-in.md",
    ):
        content = path.read_text().lower()
        assert "hickory" + ".ai" not in content
        assert ".apps." + "googleusercontent.com" not in content
