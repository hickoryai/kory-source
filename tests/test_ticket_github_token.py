"""The ticket dispatcher's GitHub token from Settings. Use only synthetic tokens."""

from __future__ import annotations

from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mira.dashboard.api import router
from mira.registry import jev_settings, sealed_setting
from mira.registry import ticket_github_token as tgt
from mira.registry.db import RegistryDB
from mira.registry.ticket_evidence import EvidenceUnavailable, TicketEvidence
from tests.server_db import BACKENDS, fresh_database

pytestmark = pytest.mark.usefixtures("jev_wrapping_secret")

PATH = "/api/settings/ticket-github-token"
# Written by the release before the shared module, for revision 3.
OLD_JEV_KEY = "v1:NYqGa8h6hwnveXXaTsTOB0ZLAd8eCUxA2FZ6Z3lVwtMl44shZmv/fSdXQd1m+V7C"


@pytest.fixture(params=BACKENDS)
def db(request, tmp_path, monkeypatch):
    monkeypatch.delenv(tgt.TOKEN_ENV, raising=False)
    if request.param == "sqlite":
        with closing(RegistryDB(path=str(tmp_path / "registry.db"))) as opened:
            monkeypatch.setattr(tgt, "database", lambda: opened)
            yield opened
        return
    with fresh_database(request.param) as url, closing(RegistryDB(url=url)) as opened:
        monkeypatch.setattr(tgt, "database", lambda: opened)
        yield opened


@pytest.fixture
def github(monkeypatch):
    """GitHub's answer to the check made before a save."""
    seen = SimpleNamespace(status=200, tokens=[])

    def get(url, *, headers, **kwargs):
        seen.tokens.append(headers["Authorization"])
        return httpx.Response(seen.status, request=httpx.Request("GET", url), json={})

    monkeypatch.setattr(tgt.httpx, "get", get)
    return seen


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(router)

    @app.middleware("http")
    async def user(request, call_next):
        request.state.user = SimpleNamespace(is_admin=request.headers.get("test-role") == "admin")
        return await call_next(request)

    return TestClient(app, headers={"test-role": "admin"})


def used_token() -> str:
    """The token a new dispatcher's GitHub client sends."""
    with TicketEvidence() as evidence:
        return evidence._github_client()._token()


def test_an_admin_sets_and_replaces_the_token_without_a_restart(db, github, client, caplog):
    assert client.get(PATH).json()["set"] is False
    for token in ("first-example", "second-example"):
        response = client.put(PATH, json={"token": f" {token} "})
        assert response.json() == {"set": True} == client.get(PATH).json()
        assert used_token() == token
        assert token not in response.text + caplog.text
        [(stored,)] = db.execute("SELECT encrypted_token FROM registry_ticket_github_token")
        assert stored.startswith("v1:") and token not in stored
    assert github.tokens == ["Bearer first-example", "Bearer second-example"]


def test_a_token_replaced_between_two_requests_is_not_sent_again(db, monkeypatch):
    sent = []

    def request(self, method, url, *, headers, params):
        sent.append(headers["Authorization"])
        return httpx.Response(404, request=httpx.Request(method, url))

    monkeypatch.setattr(httpx.Client, "request", request)
    with TicketEvidence() as evidence:

        def pull(match):
            with pytest.raises(EvidenceUnavailable, match=match):
                evidence.pull("example/service", 1)

        tgt.save(db, "first-example", None)
        pull("HTTP 404")
        tgt.save(db, "second-example", 1)
        pull("HTTP 404")
        db.execute("UPDATE registry_ticket_github_token SET revision = 7 WHERE id = 1")
        pull("could not be decrypted")
        assert len(evidence._owned) == 1
    assert sent == ["Bearer first-example", "Bearer second-example"]


def test_a_token_replaced_during_a_retry_wait_is_not_sent_again(db, monkeypatch):
    sent = []

    def request(self, method, url, *, headers, params):
        sent.append(headers["Authorization"])
        return httpx.Response(503 if len(sent) == 1 else 404, request=httpx.Request(method, url))

    monkeypatch.setattr(httpx.Client, "request", request)
    tgt.save(db, "first-example", None)
    replace = lambda seconds: tgt.save(db, "second-example", 1)  # noqa: E731
    with (
        TicketEvidence(sleep=replace) as evidence,
        pytest.raises(EvidenceUnavailable, match="HTTP 404"),
    ):
        evidence.pull("example/service", 1)
    assert sent == ["Bearer first-example", "Bearer second-example"]


def test_a_committed_save_succeeds_when_the_next_read_fails(db, github, client, monkeypatch):
    def fail(db):
        raise RuntimeError("synthetic read failure")

    monkeypatch.setattr(tgt, "status", fail)
    response = client.put(PATH, json={"token": "replacement-example"})
    assert (response.status_code, response.json()) == (200, {"set": True})
    assert used_token() == "replacement-example"


def test_only_an_admin_reads_or_sets_it(db, github, client):
    member = {"test-role": "member"}
    assert client.get(PATH, headers=member).status_code == 403
    assert client.put(PATH, headers=member, json={"token": "example"}).status_code == 403
    assert not github.tokens
    assert tgt.revision(db) is None


def test_the_environment_is_used_only_while_no_token_is_saved(db, monkeypatch, client):
    monkeypatch.setenv(tgt.TOKEN_ENV, "environment-example")
    assert used_token() == "environment-example"
    assert client.get(PATH).json() == {"set": True}
    tgt.save(db, "saved-example", None)
    assert used_token() == "saved-example"


def test_a_missing_token_fails_at_use_and_the_page_says_so(db, client, caplog):
    evidence = TicketEvidence()
    with pytest.raises(EvidenceUnavailable, match="no GitHub token is saved"):
        evidence.pull("example/service", 1)
    assert "no GitHub token is saved" in caplog.text
    assert "until a token is set" in client.get(PATH).json()["warning"]


@pytest.mark.parametrize("damage", ["rotated", "no-secret", "null", "revision"])
def test_an_unreadable_token_fails_at_use_and_can_be_replaced(
    db, github, client, monkeypatch, caplog, damage
):
    tgt.save(db, "saved-example", None)
    monkeypatch.setenv(tgt.TOKEN_ENV, "environment-example")
    if damage == "rotated":
        monkeypatch.setenv("MIRA_WEBHOOK_SECRET", "synthetic-rotated-wrapper")
    elif damage == "no-secret":
        monkeypatch.delenv("MIRA_WEBHOOK_SECRET")
    elif damage == "null":
        db.execute("UPDATE registry_ticket_github_token SET encrypted_token = NULL WHERE id = 1")
    else:
        db.execute("UPDATE registry_ticket_github_token SET revision = 7 WHERE id = 1")
    with pytest.raises(EvidenceUnavailable, match="could not be decrypted"):
        used_token()
    assert "could not be decrypted" in caplog.text
    answer = client.get(PATH).json()
    assert answer["set"] is False and "Enter the token again" in answer["warning"]
    monkeypatch.setenv("MIRA_WEBHOOK_SECRET", "synthetic-new-wrapper")
    assert client.put(PATH, json={"token": "replacement-example"}).json() == {"set": True}
    assert used_token() == "replacement-example"
    assert "saved-example" not in caplog.text


def test_a_database_failure_fails_at_use_and_hides_its_details(monkeypatch, client, caplog):
    def unavailable():
        raise RuntimeError("sensitive synthetic value")

    monkeypatch.setattr(tgt, "database", unavailable)
    monkeypatch.setenv(tgt.TOKEN_ENV, "environment-example")
    with pytest.raises(EvidenceUnavailable, match="could not be read"):
        used_token()
    response = client.get(PATH)
    assert response.status_code == 500
    assert "sensitive synthetic value" not in response.text + caplog.text


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, {"token": ""}, 422),
        (200, {"token": "two words"}, 422),
        (200, {"token": 5}, 422),
        (200, [], 422),
        (401, {"token": "refused-example"}, 400),
        (503, {"token": "unchecked-example"}, 502),
    ],
)
def test_a_refused_save_keeps_the_token(db, github, client, caplog, status, body, expected):
    tgt.save(db, "saved-example", None)
    github.status = status
    response = client.put(PATH, json=body)
    assert response.status_code == expected
    assert "-example" not in response.text + caplog.text
    assert used_token() == "saved-example"


def test_a_failed_write_and_a_lost_race_keep_the_token(db, github, client, monkeypatch, caplog):
    tgt.save(db, "saved-example", None)

    def fail(sql, params):
        raise RuntimeError("Sensitive parameter: synthetic-new-token")

    with monkeypatch.context() as patch:
        patch.setattr(db, "execute_rowcount", fail)
        response = client.put(PATH, json={"token": "synthetic-new-token"})
    assert response.status_code == 500
    assert "synthetic-new-token" not in response.text + caplog.text

    def replaced_meanwhile(token):
        tgt.save(db, "winner-example", 1)
        return True

    monkeypatch.setattr(tgt, "accepted", replaced_meanwhile)
    assert client.put(PATH, json={"token": "loser-example"}).status_code == 409
    assert used_token() == "winner-example"


def test_no_webhook_secret_stores_nothing(db, github, client, monkeypatch):
    monkeypatch.delenv("MIRA_WEBHOOK_SECRET")
    assert client.put(PATH, json={"token": "example"}).status_code == 503
    assert tgt.revision(db) is None and not github.tokens


def test_a_jev_key_saved_before_this_change_still_opens_and_stays_separate(db):
    db.execute("INSERT INTO registry_jev_settings VALUES (1, ?, 3)", (OLD_JEV_KEY,))
    assert jev_settings._read(db) == sealed_setting.Setting(3, "saved-before-example")
    db.execute("INSERT INTO registry_ticket_github_token VALUES (1, ?, 3)", (OLD_JEV_KEY,))
    with pytest.raises(tgt.TokenUnavailable, match="could not be decrypted"):
        tgt.resolve()
