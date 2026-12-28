"""Registry access from live GitHub write permission."""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.websockets import WebSocketDisconnect

from mira.exceptions import ProviderError
from mira.providers.github import GitHubProvider
from mira.registry import access, auth, github_access, workstation_stream
from mira.registry.access import PolicyError, context_for_actor, parse_policy
from mira.registry.github_access import (
    FRESH_SECONDS,
    NO_ACCOUNT,
    NOT_SET_UP,
    RETRY_SECONDS,
    STALE_SECONDS,
    UNCHECKED,
    GitHubAccessRefused,
    GitHubAccessUnchecked,
    WriteAccess,
    admit,
    no_write,
)
from mira.registry.mcp import TOOLS
from mira.registry.model import Actor, GitHubCaller
from mira.registry.service import _write_key
from tests import registry_policy as rp
from tests.test_agent_network import source  # noqa: F401 - fixture

REPO = "example/service"
WRITER = {"github_id": 42, "github_login": "octo-writer"}
MARKED = {**WRITER, "github_access_required": True}


class GitHub:
    """A scripted GitHub, with the clock its answers age by."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.write = True
        self.down = False
        self.calls: list = []
        self.gate: asyncio.Event | None = None
        self.access = WriteAccess(self.lookup, clock=lambda: self.now)

    async def lookup(self, key) -> bool:
        self.calls.append(key)
        if self.gate is not None:
            await self.gate.wait()
        if self.down:
            raise ProviderError("GitHub is down")
        return self.write


@pytest.fixture
def github():
    fake = GitHub()
    github_access.set_write_access(fake.access)
    with rp.policy(rp.manifest(github_write_access_repository=REPO)):
        yield fake
    github_access.set_write_access(None)


@pytest.fixture(scope="module")
def gateway_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def signed(gateway_key, monkeypatch):
    public = gateway_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    monkeypatch.setenv("REGISTRY_JWT_PUBLIC_KEY", public.decode())

    def issue(**claims) -> str:
        now = int(time.time())
        base = {"kind": "agent", "sub": "caller-1", "model": "example-model-1", "iat": now}
        return jwt.encode({**base, "exp": now + 300, **claims}, gateway_key, algorithm="RS256")

    return issue


def actor(sub: str = "caller-1", *, required: bool = False, account: int = 42) -> Actor:
    login = "octo-writer" if account else ""
    return Actor("agent", sub, "m", github=GitHubCaller(account, login, required))


async def ask(who: Actor, *, history: bool = True) -> bool:
    """Whether ``who`` is admitted with the corpus."""
    return context_for_actor(await admit(who, history=history)).has_corpus


# ── who gets in ──────────────────────────────────────────────────────


async def test_write_access_opens_the_corpus_for_marked_and_unmarked_callers(github):
    assert await ask(actor(required=True))
    assert await ask(actor("caller-2"))


async def test_a_marked_caller_is_refused_for_each_reason(github):
    with pytest.raises(GitHubAccessRefused, match=re.escape(NO_ACCOUNT)):
        await admit(actor(required=True, account=0), history=False)
    assert github.calls == []
    github.write = False
    with pytest.raises(GitHubAccessRefused) as refused:
        await admit(actor(required=True), history=False)
    assert str(refused.value) == no_write("octo-writer")
    github.down, github.now = True, github.now + STALE_SECONDS
    with pytest.raises(GitHubAccessUnchecked, match=re.escape(UNCHECKED)):
        await admit(actor(required=True), history=False)


@pytest.mark.parametrize("state", ["off", "missing", "disabled", "expired"])
async def test_a_marked_caller_is_refused_without_an_active_setting(github, state):
    assert await ask(actor(required=True))
    data = rp.manifest(github_write_access_repository=REPO)
    if state == "off":
        del data["github_write_access_repository"]
    elif state == "disabled":
        data["enabled"] = False
    elif state == "expired":
        data["approval"]["expires_at"] = "2020-01-01T00:00:00Z"
    rp.install(None if state == "missing" else data)
    with pytest.raises(GitHubAccessRefused, match=re.escape(NOT_SET_UP)):
        await admit(actor(required=True), history=True)
    assert not await ask(actor())
    assert len(github.calls) == 1


async def test_an_unmarked_caller_is_never_refused(github):
    github.write = False
    assert not await ask(actor())
    github.now += STALE_SECONDS
    github.down = True
    assert not await ask(actor())
    assert not await ask(actor(account=0))


async def test_an_unmarked_caller_is_looked_up_only_for_history(github):
    who = actor()
    assert await admit(who, history=False) is who
    assert await admit(Actor("human", "x"), history=True) == Actor("human", "x")
    assert github.calls == []


async def test_a_listed_reader_needs_no_lookup(github):
    github.down = True
    assert await ask(actor(rp.READER_SUB))
    assert github.calls == []


async def test_a_grant_ends_with_the_policy_and_with_its_repository(github):
    admitted = await admit(actor(), history=True)
    assert context_for_actor(admitted).has_corpus
    until = admitted.github.write_until
    assert until == pytest.approx(time.time() + STALE_SECONDS, abs=5)
    assert context_for_actor(admitted, now=until - 1).has_corpus
    assert not context_for_actor(admitted, now=until).has_corpus
    reader = await admit(actor(rp.READER_SUB), history=True)
    assert context_for_actor(reader, now=until).has_corpus
    rp.install(rp.manifest(github_write_access_repository="example/other"))
    assert not context_for_actor(admitted).has_corpus


async def test_a_policy_change_during_the_lookup_grants_nothing(github):
    github.gate = asyncio.Event()
    waiting = asyncio.create_task(admit(actor(required=True), history=True))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    rp.install(rp.manifest())
    github.gate.set()
    with pytest.raises(GitHubAccessRefused):
        await waiting


# ── remembered answers ───────────────────────────────────────────────


@pytest.mark.parametrize("write", [True, False])
async def test_an_answer_is_kept_for_ten_minutes(github, write):
    github.write = write
    assert await ask(actor()) is write
    github.now += FRESH_SECONDS - 1
    assert await ask(actor("someone-else")) is write
    assert len(github.calls) == 1
    github.now += 1
    assert await ask(actor()) is write
    assert len(github.calls) == 2


async def test_revoked_write_access_ends_after_ten_minutes(github):
    assert await ask(actor(required=True))
    github.write = False
    github.now += FRESH_SECONDS - 1
    assert await ask(actor(required=True))
    github.now += 1
    with pytest.raises(GitHubAccessRefused):
        await admit(actor(required=True), history=True)


async def test_simultaneous_calls_share_one_lookup_and_survive_a_cancelled_one(github):
    github.gate = asyncio.Event()
    calls = [asyncio.create_task(ask(actor(f"caller-{n}"))) for n in range(5)]
    await asyncio.sleep(0.01)
    calls[0].cancel()
    await asyncio.sleep(0)
    github.gate.set()
    assert await asyncio.gather(*calls[1:]) == [True] * 4
    assert len(github.calls) == 1


async def test_an_outage_reuses_the_last_answer_for_one_hour(github):
    assert await ask(actor(required=True))
    github.down = True
    github.now += FRESH_SECONDS
    assert await ask(actor(required=True))
    github.now += STALE_SECONDS - FRESH_SECONDS - 1
    assert await ask(actor(required=True))
    github.now += 1
    with pytest.raises(GitHubAccessUnchecked):
        await admit(actor(required=True), history=True)


async def test_a_failed_lookup_is_retried_after_a_pause(github):
    github.down = True
    for _ in range(3):
        with pytest.raises(GitHubAccessUnchecked):
            await admit(actor(required=True), history=True)
    assert len(github.calls) == 1
    github.down = False
    github.now += RETRY_SECONDS
    assert await ask(actor(required=True))


async def test_a_hung_lookup_ends_as_unchecked(github, monkeypatch):
    monkeypatch.setattr(github_access, "LOOKUP_SECONDS", 0.01)
    github.gate = asyncio.Event()
    with pytest.raises(GitHubAccessUnchecked):
        await admit(actor(required=True), history=True)


async def test_a_slow_lookup_does_not_hold_up_a_caller_who_can_go_on(github, monkeypatch):
    monkeypatch.setattr(github_access, "PATIENCE_SECONDS", 0.01)
    github.gate = asyncio.Event()
    assert not await ask(actor())
    needed = asyncio.create_task(ask(actor(required=True)))
    await asyncio.sleep(0.05)
    assert not needed.done()
    github.gate.set()
    assert await needed
    assert len(github.calls) == 1
    # An old answer never stands in for a lookup that still runs.
    github.gate.clear()
    github.write = False
    github.now += FRESH_SECONDS
    assert not await ask(actor())
    needed = asyncio.create_task(admit(actor(required=True), history=True))
    await asyncio.sleep(0.05)
    assert not needed.done()
    github.gate.set()
    with pytest.raises(GitHubAccessRefused):
        await needed


async def test_a_failed_lookup_evicts_no_answer(github, monkeypatch):
    monkeypatch.setattr(github_access, "MAX_ANSWERS", 3)
    for account in (1, 2, 3):
        assert await ask(actor(account=account))
    github.down = True
    github.now += FRESH_SECONDS
    for account in (1, 2, 3):
        assert await ask(actor(required=True, account=account))


async def test_remembered_answers_are_bounded(github, monkeypatch):
    monkeypatch.setattr(github_access, "MAX_ANSWERS", 3)
    for account in range(1, 10):
        assert await ask(actor(account=account))
    assert len(github.access._answers) == 3


async def test_a_stream_is_checked_again_when_its_answer_is_due(github):
    now = time.time()
    assert github_access.stream_deadline(actor(), now + 9999) == now + 9999
    marked = actor(required=True)
    await admit(marked, history=False)
    github.now += FRESH_SECONDS - 60
    admitted = await admit(marked, history=False)
    assert github_access.stream_deadline(admitted, now + 9999) == pytest.approx(now + 60, abs=5)
    assert github_access.stream_deadline(admitted, now + 5) == now + 5
    github.down = True
    github.now += 60
    admitted = await admit(marked, history=False)
    retry = pytest.approx(now + RETRY_SECONDS, abs=5)
    assert github_access.stream_deadline(admitted, now + 9999) == retry
    github.now = 1000.0 + STALE_SECONDS - 5
    admitted = await admit(marked, history=False)
    assert admitted.github.recheck_at == admitted.github.write_until


# ── the question GitHub is asked ─────────────────────────────────────


@pytest.fixture
def api(monkeypatch):
    """Answers GitHub's API from ``routes``, by path."""
    routes: dict[str, httpx.Response] = {}
    real = httpx.AsyncClient

    def handle(request: httpx.Request) -> httpx.Response:
        return routes.get(request.url.path, httpx.Response(404, json={}))

    monkeypatch.setattr(
        "mira.providers.github.httpx.AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handle), **kw),
    )
    return routes


PERMISSION = f"/repos/{REPO}/collaborators/octo-writer/permission"


def answer(account_id, permission) -> httpx.Response:
    return httpx.Response(200, json={"permission": permission, "user": {"id": account_id}})


@pytest.mark.parametrize(
    ("account_id", "permission", "write"),
    [(42, "admin", True), (42, "write", True), (42, "read", False), (7, "admin", False)],
)
async def test_the_lookup_needs_write_and_the_signed_id(
    api, monkeypatch, account_id, permission, write
):
    class App:
        async def get_installation_token(self, installation):
            assert installation == 5
            return "token"

    monkeypatch.setattr(github_access, "_app_auth", App())
    monkeypatch.setattr(github_access, "_installation_id", lambda owner, repo: 5)
    api[PERMISSION] = answer(account_id, permission)
    key = github_access._Key(REPO, 42, "octo-writer")
    assert await github_access._ask_github(key) is write


async def test_startup_gives_the_lookup_the_app_credentials(monkeypatch):
    from mira.review_api import service

    monkeypatch.setattr(github_access, "_app_auth", None)
    monkeypatch.setattr(service, "ReviewJobStore", lambda db: None)
    monkeypatch.setattr(service, "_service", None)
    app = object()
    await service.start(app, settings=SimpleNamespace(enabled=False))
    assert github_access._app_auth is app


async def test_a_missing_account_is_none_but_a_hidden_repository_is_an_error(api):
    provider = GitHubProvider("token")
    with pytest.raises(ProviderError):
        await provider.get_account_permission("example", "service", "octo-writer")
    api[f"/repos/{REPO}"] = httpx.Response(200, json={})
    assert await provider.get_account_permission("example", "service", "octo-writer") == (0, "none")


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(500),
        httpx.Response(403, json={}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={"permission": "write"}),
        answer(42, "unexpected"),
        answer("42", "write"),
        answer(0, "write"),
        answer(-42, "write"),
    ],
)
async def test_an_unusable_reply_is_an_error(api, reply):
    api[PERMISSION] = reply
    with pytest.raises(ProviderError):
        await GitHubProvider("token").get_account_permission("example", "service", "octo-writer")


async def test_a_moved_repository_does_not_answer_for_the_configured_one(api):
    moved = "/repos/example/moved/collaborators/octo-writer/permission"
    api[moved] = answer(42, "write")
    api[PERMISSION] = httpx.Response(301, headers={"Location": f"https://api.github.com{moved}"})
    with pytest.raises(ProviderError):
        await GitHubProvider("token").get_account_permission("example", "service", "octo-writer")


# ── the policy and the token ─────────────────────────────────────────


def test_a_policy_without_the_setting_is_unchanged():
    data = rp.manifest()
    policy = parse_policy(data)
    assert policy.github_write_access_repository == ""
    assert policy.manifest_sha256 == access.canonical_sha256(data)


@pytest.mark.parametrize("value", ["", "service", "a/b/c", "example/..", "*", None, True, ["a/b"]])
def test_a_malformed_setting_is_refused(value):
    with pytest.raises(PolicyError, match="github_write_access_repository"):
        parse_policy(rp.manifest(github_write_access_repository=value))


def test_the_gateway_token_names_the_account(signed):
    assert auth.verify_token(signed())[0].github is None
    assert auth.verify_token(signed(**MARKED))[0].github == GitHubCaller(42, "octo-writer", True)
    only_mark = auth.verify_token(signed(github_access_required=True))[0]
    assert only_mark.github == GitHubCaller(required=True)


@pytest.mark.parametrize(
    "claims",
    [
        {"github_id": 42},
        {"github_login": "octo-writer"},
        {**WRITER, "github_id": "42"},
        {**WRITER, "github_id": True},
        {**WRITER, "github_id": 0},
        {**WRITER, "github_login": "../octo"},
        {"github_access_required": "yes"},
    ],
)
def test_malformed_account_claims_are_refused(signed, claims):
    with pytest.raises(auth.AuthError, match="github"):
        auth.verify_token(signed(**claims))


def test_a_shared_secret_token_cannot_carry_the_claims(source):  # noqa: F811
    who, claims = auth.verify_token(source.token("agent", "caller-1", **MARKED))
    assert who.github is None
    assert not [name for name in claims if name.startswith("github")]


def test_a_retried_write_keeps_its_key():
    fields, record = {"quote": "Use the example"}, {"kind": "decision"}
    plain = _write_key(fields, record, Actor("agent", "caller-1", "m"), None)
    assert _write_key(fields, record, actor(), None) == plain


# ── every entry point ────────────────────────────────────────────────


def test_every_tool_refuses_a_marked_caller_before_any_work(
    source,  # noqa: F811
    github,
    signed,
    monkeypatch,
):
    async def no_work(*args, **kwargs):
        raise AssertionError("work ran for a refused caller")

    monkeypatch.setattr("mira.registry.mcp._bounded_tool_reply", no_work)
    monkeypatch.setattr("mira.registry.mcp._heavy_tool_reply", no_work)
    github.write = False
    token = signed(**MARKED)
    for tool in TOOLS:
        assert source.err(token, tool["name"]) == no_write("octo-writer")
    # A tool argument is not a claim.
    unconnected = signed(github_access_required=True)
    assert source.err(unconnected, "search_decisions", **WRITER) == NO_ACCOUNT


def test_the_tools_answer_with_write_access(source, github, signed):  # noqa: F811
    assert "items" in source.ok(signed(**MARKED), "search_decisions", query="example")
    github.write = False
    assert "items" in source.ok(signed(sub="b", **WRITER), "search_decisions", query="example")


@pytest.mark.parametrize(
    "path",
    [
        "/api/registry/observe-merge",
        "/api/registry/observe-deploy",
        "/api/registry/roadmap-proof",
        "/api/registry/roadmap-values",
    ],
)
def test_the_report_routes_refuse_a_marked_caller(source, github, signed, path):  # noqa: F811
    headers = {"Authorization": f"Bearer {signed(**MARKED)}"}
    github.write = False
    reply = source.client.post(path, json={}, headers=headers)
    assert (reply.status_code, reply.json()["error"]) == (403, no_write("octo-writer"))
    github.down = True
    github.now += STALE_SECONDS
    reply = source.client.post(path, json={}, headers=headers)
    assert (reply.status_code, reply.json()["error"]) == (503, UNCHECKED)


@pytest.mark.parametrize("stream", ["/mcp/agent-stream", workstation_stream.STREAM_PATH])
def test_the_streams_say_why_and_close(source, github, signed, stream):  # noqa: F811
    headers = {"Authorization": f"Bearer {signed(**MARKED)}"}

    def refused() -> tuple[dict, int]:
        with source.client.websocket_connect(stream, headers=headers) as ws:
            frame = ws.receive_json()
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
        return frame, closed.value.code

    github.write = False
    said = {"type": "error", "error": no_write("octo-writer"), "code": "forbidden"}
    assert refused() == (said, 4403)
    github.down = True
    github.now += STALE_SECONDS
    assert refused() == ({"type": "error", "error": UNCHECKED, "code": "busy"}, 1013)


@pytest.mark.parametrize(
    ("exc", "code"), [(GitHubAccessRefused("no"), 4403), (GitHubAccessUnchecked("later"), 1013)]
)
async def test_a_refused_stream_closes_when_its_message_cannot_be_sent(exc, code):
    closed = []

    class Stuck:
        async def accept(self):
            pass

        async def send_json(self, frame):
            await asyncio.Event().wait()

        async def close(self, code, reason):
            closed.append(code)

    await github_access.refuse_stream(Stuck(), exc, 0.01)
    assert closed == [code]


def test_scoped_gateway_tokens_accept_the_claims(signed):
    now = int(time.time())
    messaging = signed(
        aud=auth.AGENT_MESSAGING_AUDIENCE,
        owner="person@example.com",
        session="s-1",
        verified_workstation=True,
        iat=now,
        **MARKED,
    )
    assert auth.verify_mcp_header(f"Bearer {messaging}")[0].github.required
    box = "w-" + "0" * 32
    stream = signed(
        aud=auth.WORKSTATION_STREAM_AUDIENCE, owner="person@example.com", workstation=box, **MARKED
    )
    assert auth.verify_workstation_header(f"Bearer {stream}", box)[0].github.required


def test_every_module_that_verifies_a_registry_token_also_checks_access():
    root = Path(auth.__file__).parents[1]
    users = {
        path.name
        for path in root.rglob("*.py")
        if path.name != "auth.py" and re.search(r"\bverify_\w*header\(", path.read_text())
    }
    assert users == {
        "mcp.py",
        "agent_stream.py",
        "workstation_stream.py",
        "merge_api.py",
        "roadmap_feed.py",
    }
    for name in users:
        assert "github_access.admit(" in (root / "registry" / name).read_text()
