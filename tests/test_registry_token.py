"""HAI-15192: reach /mcp without a gateway, with an agent API key or a minted token."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import jwt
import pytest
from click.testing import CliRunner
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mira.cli import main as cli
from mira.dashboard.auth import AuthMiddleware, create_auth_router
from mira.dashboard.db import AppDatabase
from mira.registry import set_registry
from mira.registry.agent_keys import KEYS_FILE_ENV, authenticate, load_entries
from mira.registry.auth import AuthError, mint_token, verify_token
from mira.registry.db import RegistryDB
from mira.registry.service import Registry
from mira.registry.token_api import TOKEN_TTL_SECONDS
from tests.test_decision_registry import AGENT, Clock, ScriptedJudge, approved, claim

SECRET = "test-secret-of-adequate-length-123"
AGENT_KEY = "agent-key-" + "a" * 54
HUMAN_KEY = "human-key-" + "b" * 54
TOKEN = "/api/registry/token"


def digest(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


@pytest.fixture
def reg(tmp_path):
    registry = Registry(
        RegistryDB(path=str(tmp_path / "registry.db")), judge=ScriptedJudge(), clock=Clock()
    )
    set_registry(registry)
    yield registry
    set_registry(None)


@pytest.fixture
def keys_file(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "agent-keys.json"
    path.write_text(
        json.dumps(
            [
                {
                    "sha256": digest(AGENT_KEY),
                    "sub": "example-build-agent",
                    "kind": "agent",
                    "repos": ["example/repository"],
                },
                {"sha256": digest(HUMAN_KEY), "sub": "a-person", "kind": "human", "repos": []},
            ]
        )
    )
    monkeypatch.setenv(KEYS_FILE_ENV, str(path))
    return path


@pytest.fixture
def server(reg, tmp_path, monkeypatch) -> TestClient:
    """The dashboard middleware and sign-in in front of the registry, as in production."""
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.setenv("REGISTRY_JWT_SECRET", SECRET)
    monkeypatch.delenv("REGISTRY_JWT_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("AUTH_PROVIDER", raising=False)
    db = AppDatabase(url="", admin_password="admin-password-for-tests")
    app = FastAPI()
    app.add_middleware(AuthMiddleware, db=db)
    app.include_router(create_auth_router(db))
    from mira.registry import install

    install(app)

    @app.get("/api/other")
    def other() -> dict:
        return {"ok": True}

    return TestClient(app, base_url="https://testserver")


def rpc(client: TestClient, tok: str, method: str, params: dict | None = None):
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers={"Authorization": f"Bearer {tok}"},
    )


def exchange(client: TestClient, key: str = AGENT_KEY, **kw):
    headers = {"Authorization": f"Bearer {key}", **kw.pop("headers", {})}
    return client.post(TOKEN, headers=headers, **kw)


async def assert_mcp_works(client: TestClient, reg, tok: str) -> None:
    init = rpc(client, tok, "initialize", {"protocolVersion": "2025-06-18"})
    assert init.status_code == 200, init.text
    assert init.json()["result"]["serverInfo"]["name"] == "kory-source"
    record = await approved(reg, title="Garden irrigation", body="Irrigate the whole garden.")
    result = rpc(
        client,
        tok,
        "tools/call",
        {"name": "search_decisions", "arguments": {"query": "garden irrigation"}},
    ).json()["result"]
    assert result["isError"] is False
    assert [row["id"] for row in result["structuredContent"]["items"]] == [record["id"]]


# ── mint_token ──────────────────────────────────────────────────────────


def test_mint_token_follows_the_verification_rules(monkeypatch):
    monkeypatch.setenv("REGISTRY_JWT_SECRET", SECRET)
    actor, claims = verify_token(mint_token("agent", " bot ", model="m-1", ttl=60, key=SECRET))
    assert (actor.kind, actor.sub, actor.model) == ("agent", "bot", "m-1")
    assert claims["exp"] - claims["iat"] == 60
    for kind, sub, model, ttl in (
        ("agent", "bot", "", 60),
        ("robot", "bot", "m", 60),
        ("human", " ", "", 60),
        ("human", "p", "", 0),
    ):
        with pytest.raises(AuthError):
            mint_token(kind, sub, model=model, ttl=ttl, key=SECRET)
    with pytest.raises(AuthError):
        mint_token("human", "p", ttl=60, key=SECRET, alg="none")
    with pytest.raises(AuthError):
        mint_token("human", "p", ttl=60, key="")


# ── CLI ─────────────────────────────────────────────────────────────────


async def test_cli_hs256_token_reaches_mcp(server, reg, monkeypatch):
    monkeypatch.setenv("SIGNING_SECRET_FOR_TEST", SECRET)
    out = CliRunner().invoke(
        cli,
        [
            "registry",
            "mint-token",
            "--kind",
            "agent",
            "--sub",
            "local-agent",
            "--model",
            "m-1",
            "--ttl",
            "15m",
            "--secret-env",
            "SIGNING_SECRET_FOR_TEST",
        ],
    )
    assert out.exit_code == 0, out.output
    tok = out.output.strip()
    assert "\n" not in tok and SECRET not in out.output
    claims = jwt.decode(tok, SECRET, algorithms=["HS256"])
    assert claims["exp"] - claims["iat"] == 900
    await assert_mcp_works(server, reg, tok)


async def test_cli_rs256_token_reaches_mcp(server, reg, tmp_path, monkeypatch):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = tmp_path / "key.pem"
    pem.write_bytes(
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    public = private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    monkeypatch.setenv("REGISTRY_JWT_PUBLIC_KEY", public.decode())
    out = CliRunner().invoke(
        cli,
        ["registry", "mint-token", "--kind", "human", "--sub", "p-1"]
        + ["--private-key-file", str(pem)],
    )
    assert out.exit_code == 0, out.output
    tok = out.output.strip()
    assert jwt.get_unverified_header(tok)["alg"] == "RS256"
    await assert_mcp_works(server, reg, tok)


def test_cli_refuses_bad_options(tmp_path, monkeypatch):
    monkeypatch.delenv("REGISTRY_JWT_SECRET", raising=False)
    runner = CliRunner()
    base = ["registry", "mint-token", "--kind", "agent", "--sub", "a", "--model", "m"]
    assert runner.invoke(cli, base).exit_code != 0  # no secret
    monkeypatch.setenv("REGISTRY_JWT_SECRET", SECRET)
    for ttl in ("0", "-1h", "1w", "h", "1.5h"):
        assert runner.invoke(cli, [*base, "--ttl", ttl]).exit_code != 0, ttl
    pem = tmp_path / "k.pem"
    pem.write_text("x")
    both = [*base, "--secret-env", "REGISTRY_JWT_SECRET", "--private-key-file", str(pem)]
    assert "mutually exclusive" in runner.invoke(cli, both).output
    no_model = ["registry", "mint-token", "--kind", "agent", "--sub", "a"]
    assert runner.invoke(cli, no_model).exit_code != 0
    assert "--secret" not in [
        p.name for p in cli.commands["registry"].commands["mint-token"].params
    ]


# ── agent keys ──────────────────────────────────────────────────────────


def test_keys_file_keeps_only_valid_agent_entries(tmp_path, monkeypatch, caplog):
    path = tmp_path / "keys.json"
    path.write_text(
        json.dumps(
            [
                {"sha256": digest(AGENT_KEY), "sub": "ok", "kind": "agent", "repos": ["o/r"]},
                {"sha256": digest(HUMAN_KEY), "sub": "h", "kind": "human"},
                {"sha256": "not-hex", "sub": "bad", "kind": "agent"},
                {"sha256": digest("x"), "sub": "bad-repos", "kind": "agent", "repos": ["norepo"]},
                "junk",
            ]
        )
    )
    monkeypatch.setenv(KEYS_FILE_ENV, str(path))
    entries = load_entries()
    assert [(e.key.sub, e.key.repos) for e in entries] == [("ok", ("o/r",))]
    assert authenticate(AGENT_KEY).sub == "ok"
    assert authenticate(HUMAN_KEY) is None
    assert authenticate("") is None
    assert AGENT_KEY not in caplog.text and HUMAN_KEY not in caplog.text
    path.write_text("[]")  # re-read per request: revocation needs no restart
    assert authenticate(AGENT_KEY) is None


# ── POST /api/registry/token ────────────────────────────────────────────


async def test_exchanged_token_reaches_mcp(server, reg, keys_file):
    before = time.time()
    r = exchange(server, headers={"X-Kory-Agent-Model": "m-1"})
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["expires_in"] == TOKEN_TTL_SECONDS == 900
    claims = jwt.decode(body["token"], SECRET, algorithms=["HS256"])
    assert (claims["kind"], claims["sub"], claims["model"]) == (
        "agent",
        "example-build-agent",
        "m-1",
    )
    assert body["expiresAt"] == claims["exp"] * 1000
    assert before + 899 <= claims["exp"] <= time.time() + 901
    assert claims["repos"] == ["example/repository"]  # /mcp does not enforce it
    await assert_mcp_works(server, reg, body["token"])


def test_model_comes_from_header_or_body(server, keys_file):
    r = exchange(server, json={"model": "body-model"})
    assert jwt.decode(r.json()["token"], SECRET, algorithms=["HS256"])["model"] == "body-model"
    r = exchange(server, json={"model": "body"}, headers={"X-Kory-Agent-Model": "header"})
    assert jwt.decode(r.json()["token"], SECRET, algorithms=["HS256"])["model"] == "header"
    assert exchange(server).status_code == 400
    assert exchange(server, json={"model": "x" * 201}).status_code == 400


def test_endpoint_never_mints_a_human_token(server, keys_file):
    assert exchange(server, HUMAN_KEY, json={"model": "m"}).status_code == 401
    r = exchange(server, json={"model": "m", "kind": "human", "sub": "someone-else"})
    claims = jwt.decode(r.json()["token"], SECRET, algorithms=["HS256"])
    assert (claims["kind"], claims["sub"]) == ("agent", "example-build-agent")


def test_endpoint_refuses_missing_wrong_and_session_credentials(server, keys_file):
    assert server.post(TOKEN, json={"model": "m"}).status_code == 401
    assert exchange(server, "wrong-key", json={"model": "m"}).status_code == 401
    assert exchange(server, "", json={"model": "m"}).status_code == 401
    login = server.post(
        "/api/auth/login", json={"username": "admin", "password": "admin-password-for-tests"}
    )
    assert login.status_code == 200, login.text
    assert server.get("/api/auth/me").status_code == 200  # the session works
    assert server.post(TOKEN, json={"model": "m"}).status_code == 401


def test_endpoint_needs_https_and_a_signing_secret(server, keys_file, monkeypatch):
    plain = TestClient(server.app, base_url="http://kory-source.example.com")
    assert exchange(plain, json={"model": "m"}).status_code == 403
    proxied = exchange(plain, json={"model": "m"}, headers={"X-Forwarded-Proto": "https"})
    assert proxied.status_code == 200
    loopback = TestClient(server.app, base_url="http://127.0.0.1")
    assert exchange(loopback, json={"model": "m"}).status_code == 200
    monkeypatch.delenv("REGISTRY_JWT_SECRET")
    assert exchange(server, json={"model": "m"}).status_code == 503


def test_endpoint_is_404_when_no_keys_file(server, monkeypatch):
    monkeypatch.delenv(KEYS_FILE_ENV, raising=False)
    assert exchange(server, json={"model": "m"}).status_code == 404


def test_agent_key_and_token_open_no_other_route(server, keys_file):
    tok = exchange(server, json={"model": "m"}).json()["token"]
    for bearer in (AGENT_KEY, tok):
        headers = {"Authorization": f"Bearer {bearer}"}
        assert server.get("/api/other", headers=headers).status_code == 401
        assert server.get("/api/registry/coverage", headers=headers).status_code == 401
        assert server.get(TOKEN, headers=headers).status_code in (401, 405)
        assert server.post(TOKEN + "/", headers=headers).status_code == 401
    assert rpc(server, AGENT_KEY, "ping").status_code == 401  # a raw key is not a JWT


async def test_admin_resolves_through_a_real_login_cookie(server, reg):
    existing = await approved(reg, branch="feat/old")
    proposal = (await reg.put_object(claim(body="only admins may edit"), AGENT))["object"]
    path = f"/api/registry/objects/{proposal['id']}/resolve"
    assert server.post(path, json={"choice": "keep"}).status_code == 401
    login = server.post(
        "/api/auth/login", json={"username": "admin", "password": "admin-password-for-tests"}
    )
    assert login.status_code == 200, login.text
    r = server.post(path, json={"choice": "keep"})
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["decided_by"]) == ("rejected", "admin")
    assert reg.get(existing["id"])["status"] == "approved"
