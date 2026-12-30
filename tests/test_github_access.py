"""Registry access from live GitHub write permission."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.websockets import WebSocketDisconnect

from mira.exceptions import ProviderError, RepositoryMismatch
from mira.providers.github import GitHubProvider
from mira.registry import access, auth, github_access, workstation_stream
from mira.registry.access import PolicyError, context_for_actor, parse_policy
from mira.registry.github_access import (
    FRESH_SECONDS,
    MAX_LOOKUPS,
    NO_ACCOUNT,
    NO_POLICY,
    RENEW_SECONDS,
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
from tests.test_agent_network import frames_until, register, source  # noqa: F401 - fixture

REPO = "example/service"
OTHER = "example/other"
WRITER = {"github_id": 42, "github_login": "octo-writer"}
MARKED = {**WRITER, "github_access_required": True}


def policy(*names: str, **overrides) -> dict:
    """A corpus policy that lists ``names``."""
    listed = [{"id": f"R_{i}", "full_name": name} for i, name in enumerate(names or (REPO,))]
    return rp.manifest(repositories=listed, **overrides)


class GitHub:
    """A scripted GitHub, with the clock its answers age by."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.write = True
        self.down = False
        # Per repository: an answer, an error or an event to wait for first.
        self.only: dict[str, object] = {}
        self.calls: list = []
        self.gate: asyncio.Event | None = None
        self.access = WriteAccess(self.lookup, clock=lambda: self.now)

    async def lookup(self, key) -> bool:
        self.calls.append(key)
        if self.gate is not None:
            await self.gate.wait()
        said = self.only.get(key.repository[1], self.write)
        if isinstance(said, asyncio.Event):
            await said.wait()
            said = self.write
        if self.down or isinstance(said, Exception):
            raise said if isinstance(said, Exception) else ProviderError("GitHub is down")
        return said


@pytest.fixture
def github():
    fake = GitHub()
    github_access.set_write_access(fake.access)
    with rp.policy(policy()):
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


async def test_a_caller_with_write_access_reads_only_their_own_personal_records(github):
    who = replace(actor(required=True), owner="writer@example.com")
    ctx = context_for_actor(await admit(who, history=True))
    assert ctx.has_corpus and ctx.people == {"writer@example.com"} and not ctx.all_personal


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


@pytest.mark.parametrize("state", ["empty", "missing", "disabled", "expired"])
async def test_a_marked_caller_is_refused_without_an_active_policy(github, state):
    assert await ask(actor(required=True))
    data = policy()
    if state == "empty":
        data["repositories"] = []
    elif state == "disabled":
        data["enabled"] = False
    elif state == "expired":
        data["approval"]["expires_at"] = "2020-01-01T00:00:00Z"
    rp.install(None if state == "missing" else data)
    with pytest.raises(GitHubAccessRefused, match=re.escape(NO_POLICY)):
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
    rp.install(policy(OTHER))
    assert not context_for_actor(admitted).has_corpus


async def test_a_policy_change_during_the_lookup_grants_nothing(github):
    github.gate = asyncio.Event()
    waiting = asyncio.create_task(admit(actor(required=True), history=True))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    rp.install(policy(OTHER))
    github.gate.set()
    with pytest.raises(GitHubAccessRefused):
        await waiting


# ── several repositories ─────────────────────────────────────────────


async def test_write_access_to_any_listed_repository_admits(github):
    rp.install(policy(REPO, OTHER))
    github.only = {REPO: False}
    admitted = await admit(actor(required=True), history=True)
    assert admitted.github.write_repository == ("R_1", OTHER)
    assert context_for_actor(admitted).has_corpus
    # The grant belongs to that repository, and ends when the policy drops it.
    rp.install(policy(REPO))
    assert not context_for_actor(admitted).has_corpus


async def test_no_write_access_needs_a_no_from_every_repository(github):
    rp.install(policy(REPO, OTHER))
    github.only = {REPO: False, OTHER: ProviderError("no app")}
    for _ in range(2):  # asked, then remembered
        with pytest.raises(GitHubAccessUnchecked):
            await admit(actor(required=True), history=True)
    github.only = {REPO: False, OTHER: False}
    github.now += RETRY_SECONDS
    with pytest.raises(GitHubAccessRefused) as refused:
        await admit(actor(required=True), history=True)
    assert str(refused.value) == no_write("octo-writer")
    assert [key.repository[1] for key in github.calls].count(REPO) == 1


async def test_one_repository_that_fails_or_hangs_hides_no_yes(github):
    rp.install(policy(REPO, OTHER))
    github.only = {REPO: ProviderError("no app")}
    assert await ask(actor(required=True))
    github.only = {REPO: asyncio.Event()}
    assert await asyncio.wait_for(ask(actor(required=True, account=43)), 1)


async def test_a_new_repository_under_the_same_name_is_checked_anew(github):
    admitted = await admit(actor(required=True), history=True)
    data = policy()
    data["repositories"][0]["id"] = "R_replacement"
    rp.install(data)
    assert not context_for_actor(admitted).has_corpus
    github.write = False
    with pytest.raises(GitHubAccessRefused):
        await admit(actor(required=True), history=True)
    assert len(github.calls) == 2


async def test_a_repository_added_during_the_lookup_makes_a_no_retryable(github):
    github.only = {REPO: False}
    github.gate = asyncio.Event()
    waiting = asyncio.create_task(admit(actor(required=True), history=True))
    await asyncio.sleep(0.01)
    rp.install(policy(REPO, OTHER))
    github.gate.set()
    with pytest.raises(GitHubAccessUnchecked):
        await waiting
    assert await ask(actor(required=True))


async def test_no_lookup_starts_after_the_caller_stops_waiting(github, monkeypatch):
    monkeypatch.setattr(github_access, "MAX_LOOKUPS", 1)
    monkeypatch.setattr(github_access, "PATIENCE_SECONDS", 0.01)
    rp.install(policy(REPO, OTHER))
    assert await ask(actor())
    await asyncio.sleep(0.01)
    assert [key.repository[1] for key in github.calls] == [REPO]
    # A wait that ends lets the running lookup finish and starts no other.
    github.gate = asyncio.Event()
    assert not await ask(actor(account=43))
    github.gate.set()
    await asyncio.sleep(0.01)
    assert [key.repository[1] for key in github.calls] == [REPO, REPO]
    assert await ask(actor(account=43))
    assert len(github.calls) == 2


async def test_a_no_after_the_deadline_starts_no_other_lookup(github, monkeypatch):
    monkeypatch.setattr(github_access, "MAX_LOOKUPS", 1)
    monkeypatch.setattr(github_access, "NEEDED_SECONDS", 0.05)
    rp.install(policy(REPO, OTHER))

    async def late(key) -> bool:
        github.calls.append(key)
        time.sleep(0.1)  # the loop is busy past the deadline, then the answer is there
        return False

    monkeypatch.setattr(github.access, "_lookup", late)
    with pytest.raises(GitHubAccessUnchecked):
        await admit(actor(required=True), history=True)
    await asyncio.sleep(0.01)
    assert [key.repository[1] for key in github.calls] == [REPO]


async def test_a_failed_lookup_still_reuses_the_old_answer(github):
    assert await ask(actor(required=True))
    github.only = {REPO: ProviderError("Repository lookup answered HTTP 502")}
    github.now += FRESH_SECONDS
    assert await ask(actor(required=True))
    assert len(github.calls) == 2
    github.now += STALE_SECONDS - FRESH_SECONDS
    with pytest.raises(GitHubAccessUnchecked):
        await admit(actor(required=True), history=True)


async def test_a_replaced_repository_ends_every_accounts_yes_about_it(github):
    rp.install(policy(REPO, OTHER))
    github.only = {OTHER: False}
    assert await ask(actor(required=True))
    github.now += FRESH_SECONDS - 1
    assert await ask(actor(required=True, account=43))
    github.only = {REPO: RepositoryMismatch("replaced"), OTHER: False}
    github.now += 1
    with pytest.raises(GitHubAccessUnchecked):
        await admit(actor(required=True), history=True)
    github.down, github.only = True, {}
    with pytest.raises(GitHubAccessUnchecked):
        await admit(actor(required=True, account=43), history=True)


async def test_a_lookup_from_before_the_replacement_gives_no_access(github, monkeypatch):
    asked, replaced = asyncio.Event(), asyncio.Event()
    calls = []

    async def lookup(key) -> bool:
        calls.append(key.account_id)
        if key.account_id == 43:
            raise RepositoryMismatch("replaced")
        asked.set()  # it read the old repository's id, and now its permission
        await replaced.wait()
        return True

    monkeypatch.setattr(github.access, "_lookup", lookup)
    waiting = asyncio.create_task(admit(actor(required=True), history=True))
    await asyncio.wait_for(asked.wait(), 1)
    with pytest.raises(GitHubAccessUnchecked):
        await admit(actor(required=True, account=43), history=True)
    replaced.set()
    with pytest.raises(GitHubAccessUnchecked):
        await waiting
    # Nothing was kept and no pause began: GitHub, with the repository back, is asked.
    assert await ask(actor(required=True))
    assert calls == [42, 43, 42]


async def late_reply(github, monkeypatch, replies) -> asyncio.Task:
    """Account 42 asks, 43 sees a replacement and then has a newer yes, 42 hears back.

    ``replies``: what GitHub says to each account, in order. The first one to 42 is
    the late one. Returns the admission of 42 that waited for it.
    """
    asked, go_on = asyncio.Event(), asyncio.Event()
    late = replies[42][0]

    async def lookup(key) -> bool:
        github.calls.append(key.account_id)
        said = replies[key.account_id].pop(0)
        if said is late:
            asked.set()
            await go_on.wait()
        if isinstance(said, Exception):
            raise said
        return said

    monkeypatch.setattr(github.access, "_lookup", lookup)
    waiting = asyncio.create_task(admit(actor(required=True), history=True))
    await asyncio.wait_for(asked.wait(), 1)
    with pytest.raises(GitHubAccessUnchecked):
        await admit(actor(required=True, account=43), history=True)
    github.now += RETRY_SECONDS
    assert await ask(actor(required=True, account=43))
    assert github.calls == [42, 43, 43]
    go_on.set()
    await asyncio.wait([waiting], timeout=1)
    return waiting


async def test_a_late_failure_from_before_the_replacement_changes_nothing(github, monkeypatch):
    replies = {
        42: [ProviderError("HTTP 502"), True],
        43: [RepositoryMismatch("replaced"), True],
    }
    waited = await late_reply(github, monkeypatch, replies)
    with pytest.raises(GitHubAccessUnchecked):
        waited.result()
    # The newer answer is still remembered, and no pause began for the late account.
    assert await ask(actor(required=True, account=43))
    assert github.calls == [42, 43, 43]
    assert await ask(actor(required=True))
    assert github.calls == [42, 43, 43, 42]


async def test_a_late_mismatch_is_asked_again_and_ends_no_newer_answer(github, monkeypatch):
    replies = {42: [RepositoryMismatch("late"), True], 43: [RepositoryMismatch("replaced"), True]}
    waited = await late_reply(github, monkeypatch, replies)
    assert context_for_actor(waited.result()).has_corpus
    assert await ask(actor(required=True, account=43))
    assert github.calls == [42, 43, 43, 42]


async def test_a_second_replacement_first_seen_by_a_late_lookup_ends_newer_answers(
    github, monkeypatch
):
    replies = {
        42: [RepositoryMismatch("late"), RepositoryMismatch("replaced again")],
        43: [RepositoryMismatch("replaced"), True, RepositoryMismatch("replaced again")],
    }
    waited = await late_reply(github, monkeypatch, replies)
    with pytest.raises(GitHubAccessUnchecked):
        waited.result()
    with pytest.raises(GitHubAccessUnchecked):
        await admit(actor(required=True, account=43), history=True)
    assert github.calls == [42, 43, 43, 42, 43]


async def test_a_mismatch_overtaken_twice_still_ends_newer_answers(github, monkeypatch):
    """The second question of account 42 is overtaken as well, by what 44 sees."""
    gates = [asyncio.Event(), asyncio.Event()]
    asked = [asyncio.Event(), asyncio.Event()]
    back = False

    async def lookup(key) -> bool:
        github.calls.append(key.account_id)
        nth = github.calls.count(42) - 1
        if key.account_id == 42 and nth < len(gates):
            asked[nth].set()
            await gates[nth].wait()
        if back:
            return True
        raise RepositoryMismatch("replaced")

    monkeypatch.setattr(github.access, "_lookup", lookup)
    waiting = asyncio.create_task(admit(actor(required=True), history=True))
    for nth, other in enumerate((43, 44)):
        await asyncio.wait_for(asked[nth].wait(), 1)
        with pytest.raises(GitHubAccessUnchecked):
            await admit(actor(required=True, account=other), history=True)
        if nth == 0:
            gates[0].set()
    github.now += RETRY_SECONDS
    back = True
    assert await ask(actor(required=True, account=43))
    back = False
    gates[1].set()
    with pytest.raises(GitHubAccessUnchecked):
        await asyncio.wait_for(waiting, 1)
    with pytest.raises(GitHubAccessUnchecked):
        await admit(actor(required=True, account=43), history=True)
    assert github.calls == [42, 43, 42, 44, 43, 42, 43]


@pytest.mark.parametrize(("back", "lookups"), [(False, 11), (True, 20)])
async def test_late_mismatches_share_one_confirming_lookup(github, monkeypatch, back, lookups):
    """Ten accounts hear of a replacement together. Then it holds, or the repository is back."""
    go_on = asyncio.Event()

    async def lookup(key) -> bool:
        github.calls.append(key.account_id)
        first = github.calls.count(key.account_id) == 1
        await go_on.wait()
        await asyncio.sleep(0)  # so that replies of one round arrive together
        if back and not first:
            return True
        raise RepositoryMismatch("replaced")

    monkeypatch.setattr(github.access, "_lookup", lookup)
    keys = [github_access._Key(("R_0", REPO), account, "octo-writer") for account in range(1, 11)]
    waiting = [asyncio.create_task(github.access.check([key], needed=True)) for key in keys]
    while len(github.calls) < len(keys):
        await asyncio.sleep(0)
    if back:
        github.access._forget(("R_0", REPO))
    go_on.set()
    found = await asyncio.wait_for(asyncio.gather(*waiting), 1)
    assert [one.key for one in found] == (keys if back else [None] * 10)
    assert len(github.calls) == lookups


async def test_the_time_limit_during_a_second_question_begins_no_pause(github, monkeypatch):
    monkeypatch.setattr(github_access, "LOOKUP_SECONDS", 1)
    go_on = asyncio.Event()

    async def lookup(key) -> bool:
        github.calls.append(key.account_id)
        nth = github.calls.count(key.account_id)
        if key.account_id == 42 and nth == 1:
            await go_on.wait()
        elif key.account_id == 42 and nth == 2:
            await asyncio.Event().wait()  # until the limit ends it
        elif key.account_id == 42:
            return True
        raise RepositoryMismatch("replaced")

    monkeypatch.setattr(github.access, "_lookup", lookup)
    waiting = asyncio.create_task(admit(actor(required=True), history=True))
    while not github.calls:
        await asyncio.sleep(0)
    with pytest.raises(GitHubAccessUnchecked):
        await admit(actor(required=True, account=43), history=True)
    go_on.set()
    with pytest.raises(GitHubAccessUnchecked):
        await waiting
    assert await ask(actor(required=True))
    assert github.calls == [42, 43, 42, 42]


@pytest.mark.parametrize("remembered", [True, False])
async def test_a_no_overtaken_by_a_replacement_is_no_refusal(github, monkeypatch, remembered):
    # One at a time: OTHER is asked only after the no about REPO was taken in.
    monkeypatch.setattr(github_access, "MAX_LOOKUPS", 1)
    rp.install(policy(REPO, OTHER))
    asked, go_on = asyncio.Event(), asyncio.Event()

    async def lookup(key) -> bool:
        if key.repository[1] == OTHER:
            asked.set()
            await go_on.wait()
        return False

    monkeypatch.setattr(github.access, "_lookup", lookup)
    if remembered:
        first = github_access._Key(("R_0", REPO), 42, "octo-writer")
        assert not (await github.access.check([first], needed=True)).unchecked
    waiting = asyncio.create_task(admit(actor(required=True), history=True))
    await asyncio.wait_for(asked.wait(), 1)
    github.access._forget(("R_0", REPO))
    go_on.set()
    with pytest.raises(GitHubAccessUnchecked):
        await waiting


async def test_a_finished_lookup_does_not_count_after_a_replacement(github, monkeypatch):
    """The replacement is seen after the lookup ended and before its caller goes on."""
    refresh = github.access._refresh

    async def then_replaced(key, **kwargs):
        answer = await refresh(key, **kwargs)
        github.access._forget(key.repository)
        return answer

    monkeypatch.setattr(github.access, "_refresh", then_replaced)
    with pytest.raises(GitHubAccessUnchecked):
        await admit(actor(required=True), history=True)


async def test_a_replaced_repository_ends_a_remembered_yes(github):
    assert await ask(actor(required=True))
    github.only = {REPO: RepositoryMismatch("replaced")}
    github.now += FRESH_SECONDS
    for _ in range(2):  # asked, then during the pause before the next lookup
        with pytest.raises(GitHubAccessUnchecked):
            await admit(actor(required=True), history=True)
    assert len(github.calls) == 2


async def test_a_remembered_yes_asks_nothing_more(github):
    rp.install(policy(OTHER, REPO))
    github.only = {OTHER: False}
    assert await ask(actor())
    github.calls.clear()
    github.now += 1
    assert await ask(actor())
    assert github.calls == []


async def test_the_setting_narrows_the_list_to_one_repository(github):
    rp.install(policy(REPO, OTHER, github_write_access_repository=OTHER.upper()))
    github.only = {OTHER: False}
    with pytest.raises(GitHubAccessRefused):
        await admit(actor(required=True), history=True)
    assert [key.repository[1] for key in github.calls] == [OTHER]


async def test_repositories_are_asked_together_up_to_a_limit(github, monkeypatch):
    monkeypatch.setattr(github_access, "MAX_LOOKUPS", 3)
    rp.install(policy(*(f"example/r{n}" for n in range(7))))
    github.write, github.gate = False, asyncio.Event()
    waiting = asyncio.create_task(admit(actor(required=True), history=True))
    await asyncio.sleep(0.01)
    assert len(github.calls) == 3
    github.gate.set()
    with pytest.raises(GitHubAccessRefused):
        await waiting
    assert len(github.calls) == 7


@pytest.mark.parametrize("wait", ["PATIENCE_SECONDS", "NEEDED_SECONDS"])
async def test_each_wait_is_a_total_for_all_repositories(github, monkeypatch, wait):
    monkeypatch.setattr(github_access, "MAX_LOOKUPS", 1)
    monkeypatch.setattr(github_access, "LOOKUP_SECONDS", 0.1)
    monkeypatch.setattr(github_access, wait, 0.15)
    rp.install(policy(*(f"example/r{n}" for n in range(20))))
    github.gate = asyncio.Event()
    started = time.monotonic()
    if wait == "PATIENCE_SECONDS":
        assert not await ask(actor())
    else:
        with pytest.raises(GitHubAccessUnchecked):
            await admit(actor(required=True), history=True)
    assert time.monotonic() - started < 1


# ── existing access is the fallback ──────────────────────────────────


@pytest.mark.parametrize("trouble", ["no", "error", "slow", "one without the app"])
async def test_trouble_with_github_takes_nothing_from_existing_access(
    source,  # noqa: F811
    github,
    monkeypatch,
    trouble,
):
    from mira.registry.mcp import handle_message

    monkeypatch.setattr(github_access, "PATIENCE_SECONDS", 0.01)
    rp.install(policy(REPO, OTHER))
    if trouble == "no":
        github.write = False
    elif trouble == "error":
        github.down = True
    elif trouble == "slow":
        github.gate = asyncio.Event()
    else:
        github.only = {REPO: ProviderError("no app"), OTHER: False}

    async def reply(who: Actor) -> dict:
        params = {"name": "search_decisions", "arguments": {"query": "example"}}
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        return (await handle_message(call, who, {}))["result"]

    # An unmarked caller: the same tools and the same answer as with no account.
    assert not await ask(actor())
    assert await reply(actor()) == await reply(Actor("agent", "caller-1", "m"))
    assert not (await reply(actor()))["isError"]
    # A listed reader: the corpus, without asking GitHub.
    asked = len(github.calls)
    assert await ask(actor(rp.READER_SUB))
    assert not (await reply(actor(rp.READER_SUB)))["isError"]
    assert len(github.calls) == asked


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


async def _renewed(github) -> None:
    """Let the lookups that run in the background end."""
    await asyncio.gather(*github.access._running.values())


async def test_a_session_at_work_keeps_its_answer_so_no_later_call_waits(github):
    # HAI-16947: the lookup beside a save waited up to a second for GitHub, whenever the
    # caller's last answer was over ten minutes old.
    assert await ask(actor())
    for _ in range(4):
        github.now += RENEW_SECONDS
        # A call that reads no history, such as a session renewal, does not wait either.
        github.gate = asyncio.Event()
        await asyncio.wait_for(admit(actor(), history=False), 1)
        assert await asyncio.wait_for(ask(actor()), 1)
        github.gate.set()
        await _renewed(github)
    assert len(github.calls) == 5
    github.gate = asyncio.Event()  # GitHub hangs from here
    github.now += RENEW_SECONDS - 1
    assert await asyncio.wait_for(ask(actor()), 1)
    assert len(github.calls) == 5


async def test_a_renewal_takes_back_access_and_never_lengthens_an_answer(github):
    assert await ask(actor())
    github.write = False
    github.now += RENEW_SECONDS
    await admit(actor(), history=False)
    await _renewed(github)
    assert not await ask(actor())
    # A renewal that fails leaves the answer its own ten minutes, and the next one waits.
    github.write = True
    github.now += FRESH_SECONDS
    assert await ask(actor())
    github.now += RENEW_SECONDS
    github.down = True
    await admit(actor(), history=False)
    await _renewed(github)
    asked = len(github.calls)
    await admit(actor(), history=False)
    assert await ask(actor()) and len(github.calls) == asked
    github.down, github.write = False, False
    github.now += FRESH_SECONDS - RENEW_SECONDS
    assert not await ask(actor())


async def test_a_renewal_asks_only_about_an_answer_that_decides(github):
    with rp.policy(policy(REPO, OTHER)):
        github.only = {REPO: False}
        await admit(actor(), history=False)
        assert github.calls == []
        assert await ask(actor())
        github.calls.clear()
        github.now += RENEW_SECONDS
        await admit(actor(), history=False)
        await _renewed(github)
        assert [key.repository[1] for key in github.calls] == [OTHER]


@pytest.mark.parametrize("still_runs", [False, True])
async def test_a_failed_early_renewal_keeps_no_expired_access(github, still_runs):
    """Access lost while the renewal failed ends at ten minutes, not after its pause."""
    assert await ask(actor(required=True))
    github.now += FRESH_SECONDS - 1
    github.down, github.gate = True, asyncio.Event()
    assert await ask(actor(required=True))
    await asyncio.sleep(0)
    gate, github.gate = github.gate, None
    if not still_runs:
        gate.set()
        await _renewed(github)
    github.now += 1
    refused = asyncio.create_task(admit(actor(required=True), history=True))
    await asyncio.sleep(0)
    if still_runs:  # the call waits for the renewal, then asks by itself
        github.only = {REPO: ProviderError("GitHub is down")}
        gate.set()
        while len(github.calls) < 2 or github.access._early:
            await asyncio.sleep(0)
    github.down, github.write, github.only = False, False, {}
    with pytest.raises(GitHubAccessRefused, match="does not have the write access"):
        await refused
    assert len(github.calls) == 3


async def test_an_outage_that_began_with_a_renewal_still_reuses_the_answer(github):
    assert await ask(actor(required=True))
    github.down = True
    github.now += FRESH_SECONDS - 1
    assert await ask(actor(required=True))
    await _renewed(github)
    github.now += 1
    assert await ask(actor(required=True))
    assert len(github.calls) == 3


@pytest.mark.parametrize("uncached", [3, MAX_LOOKUPS])
async def test_checks_and_renewals_of_one_call_share_the_lookup_limit(
    github, monkeypatch, uncached
):
    monkeypatch.setattr(github_access, "PATIENCE_SECONDS", 0.05)
    old = [f"example/old{n}" for n in range(MAX_LOOKUPS)]
    new = [f"example/new{n}" for n in range(uncached)]
    github.write = False
    with rp.policy(policy(*old)):
        assert not await ask(actor())
    github.now += RENEW_SECONDS
    github.calls.clear()
    github.gate = asyncio.Event()
    with rp.policy(policy(*old, *new)):
        # The checks still run when the caller stops waiting and the renewals begin.
        assert not await ask(actor())
        await asyncio.sleep(0)
        asked = [key.repository[1] for key in github.calls]
        assert set(asked[:uncached]) == set(new)
        assert len(asked) == len(github.access._running) == MAX_LOOKUPS
        github.gate.set()
        await _renewed(github)


async def test_the_oldest_due_answers_are_renewed_first(github):
    names = [f"example/repo{n}" for n in range(MAX_LOOKUPS + 1)]
    github.write = False
    with rp.policy(policy(*names)):
        assert not await ask(actor())
        github.now += RENEW_SECONDS
        github.calls.clear()
        for expected in (MAX_LOOKUPS, MAX_LOOKUPS + 1, MAX_LOOKUPS + 1):
            await admit(actor(), history=False)
            await _renewed(github)
            assert len(github.calls) == expected
        assert {key.repository[1] for key in github.calls} == set(names)


@pytest.mark.parametrize("required", [False, True])
@pytest.mark.parametrize("times_out", [False, True])
async def test_a_yes_renewed_while_a_call_waits_admits_it(github, monkeypatch, required, times_out):
    if times_out:
        for name in ("PATIENCE_SECONDS", "NEEDED_SECONDS"):
            monkeypatch.setattr(github_access, name, 0.1)
    github.write = False
    with rp.policy(policy(REPO)):
        assert not await ask(actor())
    github.now += RENEW_SECONDS
    slow = asyncio.Event()
    github.only = {REPO: True, OTHER: slow}
    with rp.policy(policy(REPO, OTHER)):
        call = asyncio.create_task(ask(actor(required=required)))
        await asyncio.sleep(0)
        await admit(actor("caller-2"), history=False)
        while github.access._early:
            await asyncio.sleep(0)
        assert not call.done()
        if not times_out:
            slow.set()
        assert await call
        slow.set()
        await _renewed(github)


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


PERMISSION = "/repositories/7/collaborators/octo-writer/permission"
FOUND = httpx.Response(200, json={"id": 7, "node_id": "R_0"})
ASKED = ("example", "service", "octo-writer", "R_0")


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
    api[f"/repos/{REPO}"] = FOUND
    key = github_access._Key(("R_0", REPO), 42, "octo-writer")
    assert await github_access._ask_github(key) is write


async def test_another_repository_under_the_configured_name_opens_nothing(api, monkeypatch):
    """The policy still lists the first repository, and nothing is remembered yet."""

    class App:
        async def get_installation_token(self, installation):
            return "token"

    monkeypatch.setattr(github_access, "_app_auth", App())
    monkeypatch.setattr(github_access, "_installation_id", lambda owner, repo: 5)
    github_access.set_write_access(None)
    api[PERMISSION] = answer(42, "write")
    api[f"/repos/{REPO}"] = httpx.Response(200, json={"id": 8, "node_id": "R_other"})
    with rp.policy(policy()):
        with pytest.raises(GitHubAccessUnchecked):
            await admit(actor(required=True), history=True)
        assert not await ask(actor("caller-2"))
        github_access.set_write_access(None)
        api[f"/repos/{REPO}"] = FOUND
        assert await ask(actor(required=True))
    github_access.set_write_access(None)


@pytest.mark.parametrize("listed", ["R_0", "7", "MDEwOlJlcG9zaXRvcnk3"])
async def test_each_form_of_a_repository_id_is_known(api, listed):
    api[PERMISSION] = answer(42, "write")
    api[f"/repos/{REPO}"] = FOUND
    asked = await GitHubProvider("token").get_account_permission(*ASKED[:3], listed)
    assert asked == (42, "write")


@pytest.mark.parametrize(
    "found",
    [
        {"id": "8", "node_id": "R_x"},
        {"id": 0, "node_id": "R_x"},
        {"id": -8, "node_id": "R_x"},
        {"id": 8, "node_id": None},
        {"id": 8, "node_id": " "},
        {"id": 7, "node_id": " R_0 "},
        {},
    ],
)
async def test_a_malformed_repository_reply_confirms_no_replacement(api, found):
    api[f"/repos/{REPO}"] = httpx.Response(200, json=found)
    with pytest.raises(ProviderError) as failed:
        await GitHubProvider("token").get_account_permission(*ASKED)
    assert not isinstance(failed.value, RepositoryMismatch)


async def test_a_repository_replaced_during_the_lookup_does_not_answer(api):
    """The name passes to another repository after its id was read."""
    api[f"/repos/{REPO}"] = FOUND
    api[f"/repos/{REPO}/collaborators/octo-writer/permission"] = answer(42, "write")
    api[PERMISSION] = answer(42, "read")
    asked = await GitHubProvider("token").get_account_permission(*ASKED)
    assert asked == (42, "read")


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
        await provider.get_account_permission(*ASKED)
    api[f"/repos/{REPO}"] = FOUND
    with pytest.raises(ProviderError):  # hidden after its id was read
        await provider.get_account_permission(*ASKED)
    api["/repositories/7"] = FOUND
    assert await provider.get_account_permission(*ASKED) == (0, "none")


@pytest.mark.parametrize(
    "found",
    [
        httpx.Response(200),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={}),
        httpx.Response(200, json={"id": 8, "node_id": "R_other"}),
        httpx.Response(200, json={"id": 8, "node_id": "R_0"}),
    ],
)
async def test_a_missing_account_needs_a_reply_that_names_the_repository(api, found):
    """An unknown answer, like a failed call. It confirms no replacement either."""
    api[f"/repos/{REPO}"] = FOUND
    api["/repositories/7"] = found
    with pytest.raises(ProviderError) as failed:
        await GitHubProvider("token").get_account_permission(*ASKED)
    assert not isinstance(failed.value, RepositoryMismatch)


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
    api[f"/repos/{REPO}"] = FOUND
    with pytest.raises(ProviderError):
        await GitHubProvider("token").get_account_permission(*ASKED)


async def test_a_moved_repository_does_not_answer_for_the_configured_one(api):
    moved = "https://api.github.com/repositories/7"
    api["/repositories/7"] = FOUND
    api[PERMISSION] = answer(42, "write")
    api[f"/repos/{REPO}"] = httpx.Response(301, headers={"Location": moved})
    with pytest.raises(ProviderError):
        await GitHubProvider("token").get_account_permission(*ASKED)


# ── the policy and the token ─────────────────────────────────────────


def test_every_listed_repository_counts_without_any_setting():
    data = policy("Example/Service", OTHER, REPO)
    parsed = parse_policy(data)
    assert parsed.github_access_repositories == (("R_0", REPO), ("R_1", OTHER), ("R_2", REPO))
    assert parsed.manifest_sha256 == access.canonical_sha256(data)


@pytest.mark.parametrize(
    "value", ["", "off", "none", "*", None, False, True, [], [REPO], "example/unlisted"]
)
def test_no_value_turns_the_check_off(value):
    with pytest.raises(PolicyError, match="github_write_access_repository"):
        parse_policy(policy(github_write_access_repository=value))


def test_the_setting_must_name_one_repository_only():
    data = policy("Example/Service", REPO, github_write_access_repository=REPO)
    with pytest.raises(PolicyError, match="exactly one"):
        parse_policy(data)
    data["repositories"][1] = data["repositories"][0]  # the same entry twice
    with pytest.raises(PolicyError, match="exactly one"):
        parse_policy(data)
    del data["repositories"][1]
    assert parse_policy(data).github_access_repositories == (("R_0", REPO),)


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


def test_an_open_stream_lasts_until_its_token_expires(source, github, signed):  # noqa: F811
    token = signed(owner="person@example.com", **MARKED)
    box = register(source, token, session_id="session-a")
    with source.stream(token, box["session_id"], box["lease"]) as ws:
        assert frames_until(ws, "ready")
        github.write = False
        github.now += FRESH_SECONDS
        assert source.err(token, "find_agent_sessions") == no_write("octo-writer")
        ws.send_json({"type": "ping"})
        assert frames_until(ws, "pong")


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
