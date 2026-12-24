from __future__ import annotations

import threading
import time
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mira.dashboard import auth, google_auth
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


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def key_fetches(signing_key, monkeypatch):
    """Serve the test key set through a stub fetch; tests never reach Google."""
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key(), as_dict=True)
    jwk["kid"] = "key"
    fetches = []

    def fetch():
        fetches.append(time.monotonic())
        return {"key": jwt.PyJWK.from_dict(jwk)}, 3600

    keys = google_auth.GoogleKeys(fetch)
    monkeypatch.setattr(google_auth, "_KEYS", keys)
    yield fetches
    keys.stop()


@pytest.fixture
def google_client(db, monkeypatch, key_fetches):
    for key, value in CONFIG.items():
        monkeypatch.setenv(key, value)
    client = make_client(db)
    assert google_auth._KEYS.wait_loaded(5)
    return client


OMIT = object()


def google_token(signing_key, kid="key", **overrides):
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
        "nonce": "unissued-nonce",
        **overrides,
    }
    claims = {name: value for name, value in claims.items() if value is not OMIT}
    return claims, jwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": kid})


def new_nonce(client):
    response = client.post("/api/auth/google/nonce")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    return response.json()["nonce"]


def sign_in(client, signing_key, **overrides):
    nonce = new_nonce(client)
    claims, token = google_token(signing_key, **{"nonce": nonce, **overrides})
    response = client.post("/api/auth/google", json={"credential": token, "nonce": nonce})
    return response, claims, token, nonce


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
    google_status = 404 if provider == "iap" else 503
    assert client.post("/api/auth/google", json={"credential": "unused"}).status_code == (
        google_status
    )
    assert client.post("/api/auth/login").status_code == (503 if provider == "custom" else 404)
    assert client.get("/api/auth/me").status_code in {401, 503}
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
        ({"sub": OMIT}, False, False),
        ({"sub": ""}, False, False),
        ({"iat": OMIT}, False, False),
        ({"nonce": OMIT}, False, False),
        ({"nonce": "nonce-for-another-app"}, False, False),
    ],
)
def test_google_id_token(google_client, db, signing_key, claims_override, success, admin):
    response, claims, token, nonce = sign_in(google_client, signing_key, **claims_override)
    me = google_client.get("/api/auth/me")
    if success:
        assert response.status_code == 200
        assert "Secure" in response.headers["set-cookie"]
        body = {"credential": token, "nonce": nonce}
        assert google_client.post("/api/auth/google", json=body).status_code == 409
        assert me.json()["username"] == claims["email"].lower()
        assert me.json()["is_admin"] is admin
        assert db.authenticate(claims["email"].lower(), "existing-password") is None
    else:
        assert response.status_code == 401
        assert me.status_code == 401


def test_replayed_token_is_rejected(google_client, signing_key):
    response, _, token, nonce = sign_in(google_client, signing_key)
    assert response.status_code == 200
    assert google_client.post("/api/auth/logout").status_code == 200
    replay = google_client.post("/api/auth/google", json={"credential": token, "nonce": nonce})
    assert replay.status_code == 401
    assert google_client.get("/api/auth/me").status_code == 401


@pytest.mark.parametrize("sent", ["", "unissued-nonce", "other"])
def test_missing_wrong_or_unissued_nonce_is_rejected(google_client, signing_key, sent):
    # The token names "unissued-nonce", which the server never handed out.
    _, token = google_token(signing_key)
    new_nonce(google_client)
    body = {"credential": token, "nonce": sent} if sent else {"credential": token}
    assert google_client.post("/api/auth/google", json=body).status_code == 401
    assert google_client.get("/api/auth/me").status_code == 401


def test_rejected_token_does_not_spend_nonce(google_client, signing_key):
    nonce = new_nonce(google_client)
    _, wrong = google_token(signing_key, nonce=nonce, aud="other-client")
    body = {"credential": wrong, "nonce": nonce}
    assert google_client.post("/api/auth/google", json=body).status_code == 401
    _, token = google_token(signing_key, nonce=nonce)
    body = {"credential": token, "nonce": nonce}
    assert google_client.post("/api/auth/google", json=body).status_code == 200


def test_expired_nonce_is_rejected(google_client, db, signing_key, monkeypatch):
    nonce = new_nonce(google_client)
    real_time = time.time
    monkeypatch.setattr(
        "mira.dashboard.db.time.time", lambda: real_time() + auth.GOOGLE_NONCE_SECONDS + 1
    )
    assert not db.consume_google_nonce(nonce)


def test_reassigned_address_cannot_take_over_account(google_client, signing_key):
    first, _, _, _ = sign_in(google_client, signing_key, sub="original-sub")
    assert first.status_code == 200
    original = google_client.get("/api/auth/me").json()["id"]
    assert google_client.post("/api/auth/logout").status_code == 200

    reassigned, _, _, _ = sign_in(google_client, signing_key, sub="new-owner-sub")
    assert reassigned.status_code == 403
    assert google_client.get("/api/auth/me").status_code == 401

    again, _, _, _ = sign_in(google_client, signing_key, sub="original-sub")
    assert again.status_code == 200
    assert google_client.get("/api/auth/me").json()["id"] == original


@pytest.mark.parametrize("backend", BACKENDS)
def test_google_user_binds_subject_once(backend, tmp_path):
    with app_database(backend, str(tmp_path / "app.db")) as db:
        existing = db.create_user("member@example.com", "password")
        member = db.google_user("member-sub", "member@example.com", True)
        assert member is not None and member.id == existing.id and member.is_admin
        returning = db.google_user("member-sub", "member@example.com", False)
        assert returning is not None and returning.id == member.id and not returning.is_admin
        # The password account is bound; another subject with the same email is refused.
        assert db.google_user("other-sub", "member@example.com", False) is None
        # The bound subject keeps its account even if its email changes.
        renamed = db.google_user("member-sub", "renamed@example.com", False)
        assert renamed is not None and renamed.id == member.id
        created = db.google_user("new-sub", "new@example.com", False)
        assert created is not None and created.username == "new@example.com"
        # One subject cannot claim a second account.
        db.create_user("second@example.com", "password")
        bound = db.google_user("new-sub", "second@example.com", False)
        assert bound is not None and bound.id == created.id


def count_rows(db, table):
    if db._sqlite_conn is not None:
        return db._sqlite_conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    with db._pg_cursor() as cur:
        cur.execute(f"SELECT COUNT(*) FROM {table}")
        return cur.fetchone()[0]


@pytest.mark.parametrize("backend", BACKENDS)
def test_nonce_is_single_use(backend, tmp_path):
    with app_database(backend, str(tmp_path / "app.db")) as db:
        nonce = db.issue_google_nonce(60)
        assert db.consume_google_nonce(nonce)
        assert not db.consume_google_nonce(nonce)
        assert not db.consume_google_nonce("never-issued")


@pytest.mark.parametrize("backend", BACKENDS)
def test_issuing_nonces_writes_no_rows(backend, tmp_path):
    with app_database(backend, str(tmp_path / "app.db")) as db:
        db.issue_google_nonce(60)  # Creates the deployment's nonce key once.
        settings = count_rows(db, "settings")
        nonces = {db.issue_google_nonce(60) for _ in range(500)}
        assert len(nonces) == 500
        assert count_rows(db, "google_nonces") == 0
        assert count_rows(db, "settings") == settings


@pytest.mark.parametrize("backend", BACKENDS)
def test_nonce_key_is_shared_across_instances(backend, tmp_path):
    with app_database(backend, str(tmp_path / "app.db")) as db:
        nonce = db.issue_google_nonce(60)
        other = AppDatabase(url=db._url, admin_password="admin")
        try:
            assert other.consume_google_nonce(nonce)
            assert not db.consume_google_nonce(nonce)
        finally:
            if other._pg_conn is not None:
                other._pg_conn.close()


def test_tampered_or_foreign_nonce_is_refused(db, tmp_path):
    nonce = db.issue_google_nonce(60)
    expiry, random_part, mac = nonce.split(".")
    flipped = "A" if random_part[0] != "A" else "B"
    assert not db.consume_google_nonce(f"{expiry}.{flipped}{random_part[1:]}.{mac}")
    assert not db.consume_google_nonce(f"{int(expiry) + 3600}.{random_part}.{mac}")
    assert not db.consume_google_nonce(f"{expiry}.{random_part}.{mac[:-1]}")
    assert not db.consume_google_nonce(f"{expiry}.{random_part}")
    assert not db.consume_google_nonce("")
    foreign = AppDatabase(str(tmp_path / "other.db"), admin_password="other-password")
    assert not db.consume_google_nonce(foreign.issue_google_nonce(60))
    assert db.consume_google_nonce(nonce)


def test_tampered_nonce_cannot_sign_in(google_client, signing_key):
    nonce = new_nonce(google_client)
    expiry, random_part, mac = nonce.split(".")
    forged = f"{int(expiry) + 3600}.{random_part}.{mac}"
    _, token = google_token(signing_key, nonce=forged)
    body = {"credential": token, "nonce": forged}
    assert google_client.post("/api/auth/google", json=body).status_code == 401


def test_spent_nonces_are_purged_after_expiry(db, monkeypatch):
    assert db.consume_google_nonce(db.issue_google_nonce(60))
    assert count_rows(db, "google_nonces") == 1
    real_time = time.time
    monkeypatch.setattr("mira.dashboard.db.time.time", lambda: real_time() + 61)
    assert db.consume_google_nonce(db.issue_google_nonce(60))
    assert count_rows(db, "google_nonces") == 1


def test_unknown_key_id_is_rejected_without_fetching_keys(google_client, signing_key, key_fetches):
    for _ in range(3):
        nonce = new_nonce(google_client)
        _, token = google_token(signing_key, kid="rotated-key", nonce=nonce)
        body = {"credential": token, "nonce": nonce}
        assert google_client.post("/api/auth/google", json=body).status_code == 401
    assert len(key_fetches) == 1


def test_sign_in_waits_for_first_key_set_without_fetching(db, signing_key, monkeypatch):
    for key, value in CONFIG.items():
        monkeypatch.setenv(key, value)
    release = threading.Event()

    def fetch():
        release.wait(5)
        raise OSError("keys unavailable")

    keys = google_auth.GoogleKeys(fetch)
    monkeypatch.setattr(google_auth, "_KEYS", keys)
    try:
        client = make_client(db)
        nonce = new_nonce(client)
        _, token = google_token(signing_key, nonce=nonce)
        response = client.post("/api/auth/google", json={"credential": token, "nonce": nonce})
        assert response.status_code == 503
    finally:
        keys.stop()
        release.set()


@pytest.mark.parametrize(
    ("header", "seconds"),
    [
        ("public, max-age=21417, must-revalidate, no-transform", 21417),
        ("max-age=0", google_auth._DEFAULT_REFRESH_SECONDS),
        ("no-cache", google_auth._DEFAULT_REFRESH_SECONDS),
        (None, google_auth._DEFAULT_REFRESH_SECONDS),
    ],
)
def test_keys_refresh_on_google_cache_expiry(header, seconds):
    assert google_auth._refresh_seconds(header) == seconds


def test_background_refresh_follows_expiry_and_survives_failures():
    calls = []
    refetched = threading.Event()

    def fetch():
        calls.append(None)
        if len(calls) == 2:
            raise OSError("temporary failure")
        if len(calls) >= 3:
            refetched.set()
        return {}, 0.01

    keys = google_auth.GoogleKeys(fetch)
    original_retry = google_auth._RETRY_SECONDS
    google_auth._RETRY_SECONDS = 0.01
    try:
        keys.start()
        keys.start()
        assert refetched.wait(5)
        assert keys.wait_loaded(0)
    finally:
        keys.stop()
        google_auth._RETRY_SECONDS = original_retry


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
