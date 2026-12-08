from __future__ import annotations

import time
from pathlib import Path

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
    "AUTH_GOOGLE_ALLOWED_DOMAINS": "example.com",
    "AUTH_GOOGLE_ALLOWED_EMAILS": "outside@example.net",
    "AUTH_GOOGLE_LOGIN_URL": "https://login.example.com/login-proxy",
    "AUTH_ADMIN_EMAILS": "owner@example.com",
}


@pytest.fixture(autouse=True)
def clean_auth_env(monkeypatch):
    for name in CONFIG:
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


def test_password_is_default(db):
    client = make_client(db)
    assert client.get("/api/auth/config").json() == {"provider": "password", "configured": True}
    assert client.post("/api/auth/google", json={"credential": "unused"}).status_code == 404
    credentials = {"username": "admin", "password": "existing-password"}
    assert client.post("/api/auth/login", json=credentials).status_code == 200
    assert client.get("/api/auth/me").json()["is_admin"] is True


def test_only_public_settings_are_exposed(google_client, db):
    assert google_client.get("/api/auth/config").json() == {
        "provider": "google",
        "configured": True,
        "google_client_id": CONFIG["AUTH_GOOGLE_CLIENT_ID"],
        "google_login_url": CONFIG["AUTH_GOOGLE_LOGIN_URL"],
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
    assert client.post("/api/auth/google", json={"credential": "unused"}).status_code == 503
    assert client.post("/api/auth/login").status_code == (404 if provider == "google" else 503)
    for path in ("/health", "/mcp", "/webhook/github"):
        assert client.get(path).status_code == 200


def test_both_allowlists_empty_fail_closed(db, google_client, monkeypatch):
    monkeypatch.delenv("AUTH_GOOGLE_ALLOWED_DOMAINS")
    monkeypatch.delenv("AUTH_GOOGLE_ALLOWED_EMAILS")
    assert (
        make_client(db).post("/api/auth/google", json={"credential": "unused"}).status_code == 503
    )


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("AUTH_GOOGLE_CLIENT_ID", "malformed-client-id"),
        ("AUTH_GOOGLE_ALLOWED_DOMAINS", "@example.com"),
        ("AUTH_GOOGLE_ALLOWED_EMAILS", "reviewer"),
        ("AUTH_GOOGLE_LOGIN_URL", "http://login.example.com"),
        ("AUTH_GOOGLE_LOGIN_URL", "https://login.example.com/#fragment"),
        ("AUTH_GOOGLE_LOGIN_URL", "https://login.example.com:abc"),
    ],
)
def test_invalid_google_settings_are_unavailable(db, google_client, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    client = make_client(db)
    assert client.get("/api/auth/config").json()["configured"] is False
    assert client.post("/api/auth/google", json={"credential": "unused"}).status_code == 503


def test_inline_sign_in_requires_no_proxy(db, google_client, monkeypatch):
    monkeypatch.delenv("AUTH_GOOGLE_LOGIN_URL")
    config = make_client(db).get("/api/auth/config").json()
    assert config["configured"] is True
    assert config["google_login_url"] == ""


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
        ({"exp": 1}, False, False),
        ({"email": "owner@example.net"}, False, False),
        ({"hd": "other.example.com"}, False, False),
        ({"azp": "other-client"}, False, False),
        ({"iss": "https://identity.example.com"}, False, False),
    ],
)
def test_google_id_token(
    google_client, db, signing_key, monkeypatch, claims_override, success, admin
):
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
        **claims_override,
    }
    token = jwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": "key"})
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key(), as_dict=True)
    jwk["kid"] = "key"

    def signing_key_for(credential):
        assert jwt.get_unverified_header(credential)["kid"] == "key"
        return jwt.PyJWK.from_dict(jwk)

    monkeypatch.setattr(google_auth._KEYS, "get_signing_key_from_jwt", signing_key_for)
    response = google_client.post("/api/auth/google", json={"credential": token})
    me = google_client.get("/api/auth/me")
    if success:
        assert response.status_code == 200
        assert "Secure" in response.headers["set-cookie"]
        assert google_client.post("/api/auth/google", json={"credential": token}).status_code == 409
        assert me.json()["username"] == claims["email"].lower()
        assert me.json()["is_admin"] is admin
        assert db.authenticate(claims["email"].lower(), "existing-password") is None
    else:
        assert response.status_code == 401
        assert me.status_code == 401


@pytest.mark.parametrize("backend", BACKENDS)
def test_google_user_keeps_id_and_updates_admin(backend, tmp_path):
    with app_database(backend, str(tmp_path / "app.db")) as db:
        existing = db.create_user("member@example.com", "password")
        member = db.google_user("member@example.com", True)
        assert member is not None and member.id == existing.id and member.is_admin
        returning = db.google_user("member@example.com", False)
        assert returning is not None and returning.id == member.id and not returning.is_admin
        assert db.google_user("new@example.com", False) is not None


def test_rejects_unsigned_token_without_loading_keys(google_client):
    credential = jwt.encode({"iss": "https://accounts.google.com"}, "", algorithm="none")
    assert (
        google_client.post("/api/auth/google", json={"credential": credential}).status_code == 401
    )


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
