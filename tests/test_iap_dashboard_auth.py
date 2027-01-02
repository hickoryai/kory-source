"""Dashboard sign-in through Google Identity-Aware Proxy (simulated assertions).

These tests sign assertions with local keys and never reach Google or IAP.
"""

from __future__ import annotations

import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, Mock

import jwt
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from mira.base_path import install_base_path
from mira.dashboard import auth as auth_module
from mira.dashboard import db as db_module
from mira.dashboard import iap_auth
from mira.dashboard.auth import ASSOCIATION_HEADER, AuthMiddleware, create_auth_router
from mira.dashboard.db import AppDatabase
from mira.db.postgres import connect
from mira.registry import set_registry, ticket_api
from mira.registry.db import RegistryDB
from mira.registry.service import Registry
from tests.server_db import BACKENDS, app_database

ORIGIN = "https://source.example.com"
AUDIENCE = "/projects/123456789/global/backendServices/987654321"
LISTED = (
    "/projects/123456789/global/backendServices/111",
    "/projects/555/global/backendServices/222",
)
UNLISTED = "/projects/123456789/global/backendServices/333"
EXTRA = "AUTH_IAP_EXTRA_AUDIENCES"
DOMAINS = "AUTH_IAP_EXTRA_AUDIENCE_DOMAINS"
CONFIG = {
    "AUTH_PROVIDER": "iap",
    "AUTH_IAP_AUDIENCE": AUDIENCE,
    "AUTH_ADMIN_EMAILS": "owner@example.com",
}
ENV = (*CONFIG, EXTRA, DOMAINS, "AUTH_IAP_ALLOWED_DOMAINS", "AUTH_GOOGLE_CLIENT_ID")
HEADER = iap_auth.ASSERTION_HEADER
FORWARDED = "X-Kory-Source-IAP-Assertion"
OMIT = object()
ADMIN_PASSWORD = secrets.token_urlsafe(16)
# The dashboard sends this on every request; another site cannot.
FROM_DASHBOARD = {"X-Requested-With": "XMLHttpRequest"}


@pytest.fixture(autouse=True)
def clean_auth_env(monkeypatch):
    for name in ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def db(tmp_path):
    return AppDatabase(str(tmp_path / "app.db"), admin_password=ADMIN_PASSWORD)


def make_client(db, base_path=""):
    app = FastAPI()
    app.add_middleware(AuthMiddleware, db=db)
    app.include_router(create_auth_router(db))

    @app.get("/health")
    @app.get("/mcp")
    @app.get("/webhook/github")
    @app.get("/assets/app.js")
    def service_route():
        return {"ok": True}

    @app.post("/api/registry/token")
    def registry_token():
        return {"ok": True}

    if base_path:
        install_base_path(app, None, base_path)
    return TestClient(app, base_url=ORIGIN)


def ec_key():
    return ec.generate_private_key(ec.SECP256R1())


def jwk_for(private_key, kid):
    public = private_key.public_key()
    if isinstance(public, ec.EllipticCurvePublicKey):
        data = jwt.algorithms.ECAlgorithm.to_jwk(public, as_dict=True)
    else:
        data = jwt.algorithms.RSAAlgorithm.to_jwk(public, as_dict=True)
    data["kid"] = kid
    return jwt.PyJWK.from_dict(data)


@pytest.fixture(scope="module")
def signing_key():
    return ec_key()


class KeySet:
    """A stub IAP key endpoint whose served keys a test can rotate."""

    def __init__(self, keys):
        self.keys = keys
        self.fetches = 0

    def __call__(self):
        self.fetches += 1
        return dict(self.keys), 3600


@pytest.fixture
def key_set(signing_key, monkeypatch):
    served = KeySet({"iap-key": jwk_for(signing_key, "iap-key")})
    keys = iap_auth.GoogleKeys(served, name="test-iap-keys")
    monkeypatch.setattr(iap_auth, "_KEYS", keys)
    yield served, keys
    keys.stop()


@pytest.fixture
def iap_client(db, monkeypatch, key_set):
    for key, value in CONFIG.items():
        monkeypatch.setenv(key, value)
    client = make_client(db)
    key_set[1].start()
    assert key_set[1].wait_loaded(5)
    return client


def assertion(key, kid="iap-key", algorithm="ES256", **overrides):
    now = int(time.time())
    claims = {
        "iss": "https://cloud.google.com/iap",
        "aud": AUDIENCE,
        "sub": "accounts.google.com:1001",
        "email": "Owner@Example.com",
        "hd": "example.com",
        "iat": now,
        "exp": now + 600,
        **overrides,
    }
    claims = {name: value for name, value in claims.items() if value is not OMIT}
    return jwt.encode(claims, key, algorithm=algorithm, headers={"kid": kid})


def me(client, token=None, **headers):
    if token is not None:
        headers[HEADER] = token
    return client.get("/api/auth/me", headers=headers)


def test_config_and_other_sign_ins_are_closed(iap_client):
    assert iap_client.get("/api/auth/config").json() == {"provider": "iap", "configured": True}
    credentials = {"username": "admin", "password": ADMIN_PASSWORD}
    assert iap_client.post("/api/auth/login", json=credentials).status_code == 404
    assert iap_client.post("/api/auth/google", json={"credential": "unused"}).status_code == 404
    assert iap_client.post("/api/auth/google/nonce").status_code == 404


def test_verified_assertion_signs_in_without_a_session(iap_client, db, signing_key):
    response = me(iap_client, assertion(signing_key))
    assert response.status_code == 200
    assert response.json()["username"] == "owner@example.com"
    assert response.json()["is_admin"] is True
    assert "set-cookie" not in response.headers
    member = me(
        iap_client,
        assertion(signing_key, sub="accounts.google.com:1002", email="member@example.com"),
    )
    assert member.status_code == 200
    assert member.json()["is_admin"] is False
    # Each request stands on its own assertion.
    assert me(iap_client).status_code == 401


@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": "/projects/123456789/global/backendServices/1"},
        {"aud": OMIT},
        {"iss": "https://accounts.google.com"},
        {"iss": OMIT},
        {"exp": int(time.time()) - 60},
        {"exp": OMIT},
        {"iat": OMIT},
        {"iat": int(time.time()) + 3600},
        {"sub": OMIT},
        {"sub": "1001"},
        {"sub": "securetoken.google.com/example-project:1001"},
        {"sub": "accounts.google.com:"},
        {"sub": 1001},
        {"email": OMIT},
        {"email": "not-an-email"},
        {"email": "accounts.google.com:owner@example.com"},
    ],
)
def test_invalid_claims_are_refused(iap_client, signing_key, overrides):
    assert me(iap_client, assertion(signing_key, **overrides)).status_code == 401


def test_small_clock_differences_are_accepted(iap_client, signing_key):
    now = int(time.time())
    assert me(iap_client, assertion(signing_key, iat=now + 10)).status_code == 200
    assert me(iap_client, assertion(signing_key, exp=now - 5)).status_code == 200


@pytest.fixture
def registry(tmp_path):
    """Removing an account records its name here."""
    with closing(RegistryDB(path=str(tmp_path / "registry.db"))) as registry_db:
        set_registry(Registry(registry_db))
        yield
        set_registry(None)


def test_cross_site_writes_are_refused(iap_client, db, signing_key, registry):
    signed = {HEADER: assertion(signing_key)}
    assert me(iap_client, signed[HEADER]).status_code == 200
    member = db.create_user("member@example.com", secrets.token_urlsafe(16))
    path = f"/api/auth/users/{member.id}"
    # IAP signs a request another site started, such as a form post.
    for extra in ({}, {"Origin": "https://other.example.com"}, {"X-Requested-With": "other"}):
        assert iap_client.delete(path, headers={**signed, **extra}).status_code == 403
        assert iap_client.post("/api/auth/logout", headers={**signed, **extra}).status_code == 403
    assert member.id in [user.id for user in db.list_users()]
    # The header alone proves nothing without an assertion.
    assert iap_client.delete(path, headers=FROM_DASHBOARD).status_code == 401
    assert iap_client.delete(path, headers={**signed, **FROM_DASHBOARD}).status_code == 200
    assert member.id not in [user.id for user in db.list_users()]


def test_wrong_signatures_and_algorithms_are_refused(iap_client, signing_key, key_set):
    served, _ = key_set
    assert me(iap_client, assertion(ec_key())).status_code == 401
    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert me(iap_client, assertion(rsa_key, algorithm="RS256")).status_code == 401
    unsigned = jwt.encode({"sub": "accounts.google.com:1001"}, "", algorithm="none")
    assert me(iap_client, unsigned).status_code == 401
    assert me(iap_client, "not-a-jwt").status_code == 401
    # An unknown key id is refused from the cached set, without a fetch.
    for _ in range(3):
        assert me(iap_client, assertion(signing_key, kid="unknown")).status_code == 401
    assert served.fetches == 1


def test_key_rotation(iap_client, signing_key, key_set):
    served, keys = key_set
    rotated = ec_key()
    served.keys = {"rotated": jwk_for(rotated, "rotated")}
    keys.refresh()
    assert me(iap_client, assertion(rotated, kid="rotated")).status_code == 200
    assert me(iap_client, assertion(signing_key)).status_code == 401


def test_keys_not_loaded_is_unavailable(db, signing_key, monkeypatch):
    for key, value in CONFIG.items():
        monkeypatch.setenv(key, value)

    def fetch():
        raise OSError("keys unavailable")

    keys = iap_auth.GoogleKeys(fetch, name="test-iap-keys")
    monkeypatch.setattr(iap_auth, "_KEYS", keys)
    try:
        assert me(make_client(db), assertion(signing_key)).status_code == 503
    finally:
        keys.stop()


def test_cookies_and_unsigned_headers_never_substitute(iap_client, db, signing_key):
    admin = db.authenticate("admin", ADMIN_PASSWORD)
    assert admin is not None
    iap_client.cookies.set("mira_session", db.create_session(admin.id))
    assert me(iap_client).status_code == 401
    iap_client.cookies.set("mira_session", db.create_session(admin.id, google=True))
    assert me(iap_client).status_code == 401
    unsigned = {
        "x-goog-authenticated-user-email": "accounts.google.com:owner@example.com",
        "x-goog-authenticated-user-id": "accounts.google.com:1001",
    }
    assert me(iap_client, **unsigned).status_code == 401
    # A valid assertion is the identity even when a cookie names someone else.
    response = me(
        iap_client,
        assertion(signing_key, sub="accounts.google.com:1003", email="third@example.com"),
    )
    assert response.json()["username"] == "third@example.com"


def test_machine_routes_and_assets_keep_their_own_authentication(iap_client):
    for path in ("/health", "/mcp", "/webhook/github", "/assets/app.js"):
        assert iap_client.get(path).status_code == 200
    assert iap_client.post("/api/registry/token").status_code == 200
    bearer = iap_client.get("/api/auth/me", headers={"Authorization": "Bearer unused"})
    assert bearer.json() == {"error": "Bearer tokens are for /api/reviews only"}


def test_ticket_dispatch_keeps_machine_auth_in_iap_mode(iap_client, signing_key, monkeypatch):
    iap_client.app.include_router(ticket_api.router)
    monkeypatch.setenv("KORY_SOURCE_TICKET_INTAKE_TOKEN", "intake-fixture")
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", "worker-fixture")
    dispatcher = Mock()
    dispatcher.intake.return_value = {"status": "disabled"}
    dispatcher.poll.return_value = {"offers": []}
    monkeypatch.setattr(ticket_api, "dispatcher", lambda: dispatcher)

    intake_headers = {"Authorization": "Bearer intake-fixture"}
    worker_headers = {"Authorization": "Bearer worker-fixture"}
    iap_headers = {HEADER: assertion(signing_key)}
    payload = {
        "repository": "example/demo",
        "issue_id": "00000000-0000-0000-0000-000000000001",
        "legacy_started": False,
    }
    intake = ticket_api.INTAKE_PATH
    worker = ticket_api.WORKER_PATH
    assert iap_client.post(intake, json=payload, headers=iap_headers).status_code == 401
    assert iap_client.post(intake, json=payload, headers=worker_headers).status_code == 401
    assert iap_client.post(intake, json=payload, headers=intake_headers).json() == {
        "status": "disabled"
    }
    dispatcher.intake.assert_called_once_with(
        payload["repository"], payload["issue_id"], legacy_started=False
    )

    network = Mock()
    network.workstations.verified_workstation.side_effect = {"association": "workstation"}.get
    monkeypatch.setattr(ticket_api, "get_network", lambda: network)
    assert iap_client.get(worker, headers=iap_headers).status_code == 401
    assert iap_client.get(worker, headers=intake_headers).status_code == 401
    assert iap_client.get(worker, headers=worker_headers).status_code == 403
    worker_headers["X-Kory-Source-Workstation-Association"] = "association"
    assert iap_client.get(worker, headers=worker_headers).json() == {"offers": []}
    dispatcher.poll.assert_called_once_with("workstation")
    assert iap_client.get("/api/auth/me", headers=worker_headers).status_code == 401


def test_existing_google_account_is_reused_and_conflicts_refused(iap_client, db, signing_key):
    google = db.google_user("1001", "owner@example.com", False)
    assert google is not None
    response = me(iap_client, assertion(signing_key))
    assert response.json()["id"] == google.id
    # The same address presented by another Google account is refused.
    other = assertion(signing_key, sub="accounts.google.com:2002")
    response = me(iap_client, other)
    assert response.status_code == 403
    assert response.json()["error"] == "This email belongs to a different Google account"


def test_unbound_password_account_binds_once(iap_client, db, signing_key):
    existing = db.create_user("member@example.com", "password")
    token = assertion(signing_key, sub="accounts.google.com:3003", email="member@example.com")
    assert me(iap_client, token).json()["id"] == existing.id
    renamed = assertion(signing_key, sub="accounts.google.com:3003", email="new@example.com")
    assert me(iap_client, renamed).json()["id"] == existing.id


def test_admin_list_changes_apply_on_the_next_request(iap_client, db, signing_key, monkeypatch):
    assert me(iap_client, assertion(signing_key)).json()["is_admin"] is True
    monkeypatch.setenv("AUTH_ADMIN_EMAILS", "someone@example.com")
    client = make_client(db)
    assert me(client, assertion(signing_key)).json()["is_admin"] is False
    assert db.list_users()[-1].is_admin is False


def test_logout_returns_the_iap_sign_out_url(iap_client, signing_key):
    headers = {HEADER: assertion(signing_key), **FROM_DASHBOARD}
    response = iap_client.post("/api/auth/logout", headers=headers)
    assert response.json() == {"ok": True, "redirect": "/?gcp-iap-mode=CLEAR_LOGIN_COOKIE"}
    assert iap_client.post("/api/auth/logout").status_code == 401


def test_prefixed_iap_sign_in_and_sign_out(iap_client, db, signing_key, monkeypatch):
    monkeypatch.setenv("BASE_PATH", "/source")
    client = make_client(db, base_path="/source")
    headers = {HEADER: assertion(signing_key), **FROM_DASHBOARD}
    assert client.get("/source/api/auth/me").status_code == 401
    assert client.get("/source/api/auth/me", headers=headers).json()["is_admin"] is True
    response = client.post("/source/api/auth/logout", headers=headers)
    assert response.json() == {"ok": True, "redirect": "/source/?gcp-iap-mode=CLEAR_LOGIN_COOKIE"}
    assert "Path=/source" in response.headers["set-cookie"]


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("AUTH_IAP_AUDIENCE", ""),
        ("AUTH_IAP_AUDIENCE", "12345-example.apps.googleusercontent.com"),
        ("AUTH_IAP_AUDIENCE", "/projects/example/global/backendServices/1"),
        ("AUTH_IAP_AUDIENCE", "/projects/1/global/backend services/1"),
        ("AUTH_ADMIN_EMAILS", "owner"),
        (EXTRA, "12345-example.apps.googleusercontent.com"),
        (EXTRA, f"{LISTED[0]},/projects/example/global/backendServices/1"),
        (EXTRA, f"{LISTED[0]} {LISTED[1]}"),
        (EXTRA, f"{LISTED[0]},*"),
        ("AUTH_IAP_ALLOWED_DOMAINS", "example.com"),
        (DOMAINS, "*"),
        (DOMAINS, "*.example.com"),
        (DOMAINS, "example"),
        (DOMAINS, "@example.com"),
        (DOMAINS, "example.com other.example.org"),
        (DOMAINS, "example.com,https://example.org"),
    ],
)
def test_incomplete_settings_fail_closed(db, iap_client, signing_key, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    client = make_client(db)
    assert client.get("/api/auth/config").json() == {"provider": "iap", "configured": False}
    assert me(client, assertion(signing_key)).status_code == 503
    assert client.get("/health").status_code == 200


@pytest.fixture
def listed_client(db, iap_client, monkeypatch):
    monkeypatch.setenv(EXTRA, f" {LISTED[0]} , {LISTED[1]},")
    monkeypatch.setenv(DOMAINS, " Example.COM , example.org,")
    return make_client(db)


@pytest.mark.parametrize("audience", [AUDIENCE, *LISTED])
def test_own_and_listed_audiences_are_accepted(listed_client, signing_key, audience):
    admin = me(listed_client, assertion(signing_key, aud=audience, hd="example.com"))
    assert admin.status_code == 200
    assert admin.json()["is_admin"] is True
    member = assertion(
        signing_key,
        aud=audience,
        sub="accounts.google.com:1002",
        email="member@example.com",
        hd="example.com",
    )
    response = me(listed_client, member)
    assert response.status_code == 200
    assert response.json()["is_admin"] is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": UNLISTED},
        {"aud": OMIT},
        {"aud": LISTED[0], "iss": "https://accounts.google.com"},
        {"aud": LISTED[0], "exp": int(time.time()) - 60},
        {"aud": LISTED[0], "sub": "securetoken.google.com/example-project:1001"},
    ],
)
def test_extra_audiences_relax_no_other_check(listed_client, signing_key, overrides):
    claims = {"hd": "example.com", **overrides}
    assert me(listed_client, assertion(signing_key, **claims)).status_code == 401


def test_listed_audience_keeps_signature_and_cross_site_checks(listed_client, db, signing_key):
    forged = assertion(ec_key(), aud=LISTED[0], hd="example.com")
    assert me(listed_client, forged).status_code == 401
    signed = {HEADER: assertion(signing_key, aud=LISTED[0], hd="example.com")}
    assert listed_client.post("/api/auth/logout", headers=signed).status_code == 403


SERVICE_ACCOUNT = "dev-x-sa@example-project.iam.gserviceaccount.com"


@pytest.mark.parametrize("audience", LISTED)
@pytest.mark.parametrize(
    ("email", "hosted_domain"),
    [
        (SERVICE_ACCOUNT, OMIT),
        (SERVICE_ACCOUNT, "example.com"),
        (SERVICE_ACCOUNT.upper(), "example.com"),
        ("person@example.com", OMIT),
        ("person@example.com", ""),
        ("person@example.com", ["example.com"]),
        ("person@example.com", "other.example.net"),
        ("person@gmail.com", OMIT),
        ("person@gmail.com", "example.com"),
        ("person@sub.example.com", "example.com"),
        ("person@example.com", "sub.example.com"),
        ("person@notexample.com", "example.com"),
        ("person@example.com.attacker.net", "example.com"),
    ],
)
def test_listed_audiences_admit_only_listed_people(
    listed_client, db, signing_key, audience, email, hosted_domain
):
    before = len(db.list_users())
    token = assertion(signing_key, aud=audience, email=email, hd=hosted_domain)
    response = me(listed_client, token)
    assert response.status_code == 401
    assert response.json() == {"error": "Invalid IAP assertion"}
    assert len(db.list_users()) == before


def test_a_configured_service_account_domain_still_refuses_service_accounts(
    listed_client, db, signing_key, monkeypatch
):
    domain = SERVICE_ACCOUNT.partition("@")[2]
    monkeypatch.setenv(DOMAINS, domain)
    client = make_client(db)
    token = assertion(signing_key, aud=LISTED[0], email=SERVICE_ACCOUNT, hd=domain)
    assert me(client, token).status_code == 401


def test_listed_domains_match_without_case(listed_client, signing_key):
    token = assertion(signing_key, aud=LISTED[0], email="Owner@EXAMPLE.com", hd="Example.Com")
    assert me(listed_client, token).status_code == 200


def test_an_audience_list_claim_is_not_the_own_audience(listed_client, signing_key):
    token = assertion(signing_key, aud=[AUDIENCE, LISTED[0]], email=SERVICE_ACCOUNT)
    assert me(listed_client, token).status_code == 401


@pytest.mark.parametrize("audience", LISTED)
def test_forwarded_assertion_signs_in_its_person(listed_client, signing_key, audience):
    admin = me(listed_client, **{FORWARDED: assertion(signing_key, aud=audience)})
    assert admin.status_code == 200
    assert admin.json()["username"] == "owner@example.com"
    assert admin.json()["is_admin"] is True
    member = assertion(
        signing_key, aud=audience, sub="accounts.google.com:1002", email="member@example.com"
    )
    response = me(listed_client, **{FORWARDED: member})
    assert response.status_code == 200
    assert response.json()["username"] == "member@example.com"
    assert response.json()["is_admin"] is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": AUDIENCE},
        {"aud": UNLISTED},
        {"aud": OMIT},
        {"iss": "https://accounts.google.com"},
        {"exp": int(time.time()) - 60},
        {"sub": "securetoken.google.com/example-project:1001"},
        {"email": SERVICE_ACCOUNT},
        {"hd": OMIT},
        {"hd": "other.example.net"},
        {"email": "person@gmail.com"},
    ],
)
def test_forwarded_assertion_keeps_every_check(listed_client, db, signing_key, overrides):
    before = len(db.list_users())
    token = assertion(signing_key, **{"aud": LISTED[0], **overrides})
    response = me(listed_client, **{FORWARDED: token})
    assert response.status_code == 401
    assert response.json() == {"error": "Invalid IAP assertion"}
    assert len(db.list_users()) == before


def test_forwarded_assertion_keeps_signature_and_cross_site_checks(listed_client, signing_key):
    for bad in ("not-a-jwt", assertion(ec_key(), aud=LISTED[0])):
        assert me(listed_client, **{FORWARDED: bad}).status_code == 401
    signed = {FORWARDED: assertion(signing_key, aud=LISTED[0])}
    assert listed_client.post("/api/auth/logout", headers=signed).status_code == 403
    response = listed_client.post("/api/auth/logout", headers={**signed, **FROM_DASHBOARD})
    assert response.status_code == 200


def test_forwarded_assertion_needs_a_listed_audience(iap_client, signing_key):
    for audience in (AUDIENCE, LISTED[0]):
        token = assertion(signing_key, aud=audience)
        assert me(iap_client, **{FORWARDED: token}).status_code == 401


def test_the_own_audience_is_never_forwarded_even_when_listed(
    db, iap_client, signing_key, monkeypatch
):
    monkeypatch.setenv(EXTRA, f"{AUDIENCE},{LISTED[0]}")
    monkeypatch.setenv(DOMAINS, "example.com")
    client = make_client(db)
    for audience in (AUDIENCE, [AUDIENCE], [LISTED[0], AUDIENCE]):
        token = assertion(signing_key, aud=audience)
        refused = me(client, **{FORWARDED: token})
        assert refused.status_code == 401
        assert refused.json() == {"error": "Invalid IAP assertion"}
        assert me(client, token).status_code == 200


def test_the_iap_header_decides_alone_when_both_are_sent(listed_client, signing_key):
    member = assertion(
        signing_key, aud=LISTED[0], sub="accounts.google.com:1002", email="member@example.com"
    )
    both = me(listed_client, assertion(signing_key), **{FORWARDED: member})
    assert both.json()["username"] == "owner@example.com"
    assert me(listed_client, assertion(signing_key), **{FORWARDED: "bad"}).status_code == 200
    assert me(listed_client, "bad", **{FORWARDED: member}).status_code == 401
    # A proxy may leave an empty copy in front of the one that has a value.
    repeated = [(HEADER, ""), (HEADER, "bad"), (FORWARDED, member)]
    response = listed_client.get("/api/auth/me", headers=repeated)
    assert response.status_code == 401
    assert response.json() == {"error": "Invalid IAP assertion"}
    empty = [(HEADER, ""), (FORWARDED, member)]
    assert listed_client.get("/api/auth/me", headers=empty).status_code == 200


@pytest.mark.parametrize("value", [None, "", "  ", " , "])
def test_listed_audiences_without_domains_admit_nobody(
    db, iap_client, signing_key, monkeypatch, value
):
    monkeypatch.setenv(EXTRA, LISTED[0])
    if value is not None:
        monkeypatch.setenv(DOMAINS, value)
    client = make_client(db)
    token = assertion(signing_key, aud=LISTED[0], hd="example.com")
    assert me(client, token).status_code == 401
    assert me(client, assertion(signing_key)).status_code == 200


@pytest.mark.parametrize("email", [SERVICE_ACCOUNT, "person@gmail.com"])
def test_the_own_audience_does_not_use_the_domain_list(listed_client, signing_key, email):
    token = assertion(signing_key, sub="accounts.google.com:1003", email=email)
    assert me(listed_client, token).status_code == 200


@pytest.mark.parametrize("value", [None, "", "  ", " , "])
def test_unset_or_empty_list_accepts_only_the_own_audience(
    db, iap_client, signing_key, monkeypatch, value
):
    if value is not None:
        monkeypatch.setenv(EXTRA, value)
    client = make_client(db)
    assert me(client, assertion(signing_key)).status_code == 200
    assert me(client, assertion(signing_key, aud=LISTED[0])).status_code == 401


def test_listed_audiences_do_not_replace_the_own_audience(db, iap_client, signing_key, monkeypatch):
    monkeypatch.setenv(EXTRA, LISTED[0])
    monkeypatch.delenv("AUTH_IAP_AUDIENCE")
    client = make_client(db)
    assert me(client, assertion(signing_key, aud=LISTED[0])).status_code == 503


@pytest.mark.parametrize(
    "audience",
    [
        "/projects/123456789/apps/example-project",
        "/projects/123456789/locations/us-central1/services/source",
        "/projects/123456789/locations/us-central1/backendServices/42",
    ],
)
def test_documented_audience_forms_are_accepted(monkeypatch, audience):
    monkeypatch.setenv("AUTH_IAP_AUDIENCE", audience)
    settings = iap_auth.IapSettings.load()
    assert settings is not None and settings.audience == audience


def test_workstations_reach_only_review_work_in_iap_mode(iap_client, monkeypatch):
    verified = {"association": "workstation"}
    monkeypatch.setattr(auth_module, "_verified_workstation", lambda t: verified.get(t, ""))

    @iap_client.app.post("/api/auto-review/work")
    @iap_client.app.post("/api/auto-review/work/{work_id}")
    @iap_client.app.post("/api/auto-review/work/{work_id}/hand-back")
    def work(request: Request):
        return {"workstation": request.state.review_workstation}

    live = {ASSOCIATION_HEADER: "association"}
    for path in ("work", "work/aw_1", "work/aw_1/hand-back"):
        url = f"/api/auto-review/{path}"
        assert iap_client.post(url, headers=live).json() == {"workstation": "workstation"}
        invalid = iap_client.post(url, headers={ASSOCIATION_HEADER: "expired"})
        assert invalid.status_code == 401
        assert invalid.json() == {"error": "A live workstation association is required"}
        assert iap_client.post(url).json() == {"error": "Not authenticated"}
    for path in ("auth/me", "auth/users", "auto-review/switch", "auto-review/tickets", "repos"):
        refused = iap_client.get(f"/api/{path}", headers=live)
        assert refused.status_code == 401
        assert refused.json() == {"error": "Not authenticated"}


@pytest.mark.parametrize("backend", BACKENDS)
def test_iap_user_writes_at_most_once_per_interval(backend, tmp_path, monkeypatch):
    with app_database(backend, str(tmp_path / "app.db")) as db:
        first = db.iap_user("4004", "seen@example.com", False)
        assert first is not None and first.last_login_at > 0
        writes = []
        original = db.google_user
        monkeypatch.setattr(
            db, "google_user", lambda *a, **k: writes.append(a) or original(*a, **k)
        )
        again = db.iap_user("4004", "seen@example.com", False)
        assert again is not None and again.id == first.id and writes == []
        promoted = db.iap_user("4004", "seen@example.com", True)
        assert promoted is not None and promoted.is_admin and len(writes) == 1
        real_time = time.time
        monkeypatch.setattr(
            db_module.time, "time", lambda: real_time() + db_module.IAP_SEEN_SECONDS + 1
        )
        later = db.iap_user("4004", "seen@example.com", True)
        assert later is not None and later.last_login_at > promoted.last_login_at
        assert len(writes) == 2
        assert db.iap_user("5005", "seen@example.com", False) is None


@pytest.mark.parametrize("backend", BACKENDS)
def test_returning_user_cannot_take_an_email_bound_to_another(backend, tmp_path):
    with app_database(backend, str(tmp_path / "app.db")) as db:
        owner = db.iap_user("6001", "owner@example.com", True)
        member = db.iap_user("6002", "member@example.com", False)
        assert owner is not None and member is not None
        # Refused on both the cached read and the path that would write.
        assert db.iap_user("6002", "owner@example.com", False) is None
        assert db.iap_user("6002", "owner@example.com", True) is None
        flags = {user.id: user.is_admin for user in db.list_users()}
        assert flags[owner.id] is True and flags[member.id] is False
        renamed = db.iap_user("6002", "renamed@example.com", False)
        assert renamed is not None and renamed.id == member.id


@pytest.mark.parametrize("backend", BACKENDS)
def test_renamed_account_keeps_both_emails(backend, tmp_path):
    with app_database(backend, str(tmp_path / "app.db")) as db:
        # An account from before IAP, then renamed while its sign-in is recent.
        google = db.google_user("7001", "old@example.com", False)
        assert google is not None
        for email in ("old@example.com", "new@example.com", "old@example.com"):
            user = db.iap_user("7001", email, False)
            assert user is not None and user.id == google.id
        # Neither address passes to another account, new or returning.
        member = db.iap_user("7002", "member@example.com", False)
        assert member is not None
        for subject in ("7002", "7003"):
            for email in ("old@example.com", "new@example.com"):
                assert db.iap_user(subject, email, True) is None
        assert "new@example.com" not in {user.username for user in db.list_users()}
        assert {user.id: user.is_admin for user in db.list_users()}[member.id] is False
        # Nor after going back to Google sign-in.
        assert db.google_user("7003", "new@example.com", True) is None
        assert len(db.list_users()) == 3  # the default admin and these two
        # Deleting the user releases its addresses.
        db.delete_user(google.id)
        assert db.iap_user("7003", "new@example.com", False) is not None


def test_losing_a_concurrent_claim_changes_no_user(db):
    winner = db.iap_user("8001", "first@example.com", False)
    existing = db.create_user("shared@example.com", "password")
    assert winner is not None
    before = db.list_users()
    # Another request claims the address just before this one's claim lands.
    db._sqlite_conn.execute(
        "CREATE TRIGGER race BEFORE INSERT ON google_emails WHEN NEW.google_sub != '8001' "
        "BEGIN INSERT INTO google_emails VALUES (NEW.email, '8001'); END"
    )
    # Neither a new user nor a binding to the unbound one is left behind.
    assert db.iap_user("8002", "new@example.com", True) is None
    assert db.iap_user("8002", "shared@example.com", True) is None
    assert db.list_users() == before
    db._sqlite_conn.execute("DROP TRIGGER race")
    db.delete_user(winner.id)
    bound = db.iap_user("8002", "shared@example.com", False)
    assert bound is not None and bound.id == existing.id


@pytest.mark.parametrize("backend", BACKENDS)
def test_failed_user_delete_keeps_the_user_and_its_emails(backend, tmp_path):
    path = str(tmp_path / "app.db")

    def run(db, sql):
        """Run one statement on a connection of its own."""
        if backend == "sqlite":
            with closing(sqlite3.connect(path)) as conn, conn:
                return conn.execute(sql).fetchall()
        with closing(connect(db._url)) as conn, conn.cursor() as cur:
            cur.execute(sql)
            return cur.fetchall() if cur.description else []

    with app_database(backend, path) as db:
        user = db.iap_user("9001", "old@example.com", False)
        assert user is not None
        assert db.iap_user("9001", "new@example.com", False) is not None
        # A row that still refers to the user makes the server refuse its delete.
        run(
            db,
            "CREATE TABLE IF NOT EXISTS user_holds (user_id INTEGER NOT NULL, "
            "FOREIGN KEY (user_id) REFERENCES users(id))",
        )
        run(db, f"INSERT INTO user_holds (user_id) VALUES ({user.id})")
        with pytest.raises(Exception, match="(?i)foreign key"):
            db.delete_user(user.id)
        assert len(run(db, f"SELECT id FROM users WHERE id = {user.id}")) == 1
        emails = run(db, "SELECT email FROM google_emails WHERE google_sub = '9001'")
        assert {row[0] for row in emails} == {"old@example.com", "new@example.com"}
        assert db.iap_user("9002", "new@example.com", True) is None
        run(db, "DELETE FROM user_holds")
        db.delete_user(user.id)
        assert run(db, "SELECT email FROM google_emails WHERE google_sub = '9001'") == []
        assert user.id not in {u.id for u in db.list_users()}


def test_user_delete_never_reconnects_between_its_statements(db, monkeypatch):
    conn = MagicMock()
    conn.transaction.return_value.__exit__.return_value = False
    conn.execute.side_effect = [None, psycopg.OperationalError("connection lost")]
    opened = Mock(return_value=conn)
    monkeypatch.setattr("mira.db.postgres.connect", opened)
    monkeypatch.setattr(db, "_backend", "postgres")
    with pytest.raises(psycopg.OperationalError):
        db.delete_user(1)
    assert opened.call_count == 1 and conn.execute.call_count == 2
    # The error reached the transaction, which rolls back.
    assert conn.transaction.return_value.__exit__.call_args.args[0] is psycopg.OperationalError
    conn.close.assert_called_once_with()


def test_sources_and_docs_are_organization_neutral():
    root = Path(__file__).resolve().parents[1]
    for path in (root / "src/mira/dashboard/iap_auth.py", root / "docs/sign-in.md"):
        content = path.read_text().lower()
        assert "hickory" + ".ai" not in content
        assert ".apps." + "googleusercontent.com" not in content
