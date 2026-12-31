"""The review worker asks a relay to take tickets. The relay here is a fake one that
claims from the real dispatcher, as the real relay does."""

import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest

from mira.auto_review import tickets
from mira.auto_review import worker as seat_worker
from mira.auto_review.tickets import TICKET_PATH, SourceSeen, is_loopback, tickets_on
from mira.auto_review.worker import ASSOCIATION_HEADER
from tests.test_ticket_dispatch import (
    Evidence,
    authorize,
    checkin,
    connect,
    dispatch,
    network,  # noqa: F401
    queue,
    start,
)

BEARER = "review-bearer"
IDS = [f"{number:032x}" for number in range(1, 9)]


class Relay:
    """Answers the worker as Source's review queue and as the local relay."""

    def __init__(self, service=None, box=None, ids=()):
        self.service, self.box = service, box
        self.ids = list(ids)
        self.sessions = {}  # What the relay's journal holds, by assignment ID.
        self.claims = 0
        self.lists = 0
        self.reviews = 0
        self.review_status = 204
        self.work = []
        self.answered = []
        self.requests = []
        self.asked = []
        self.open = []
        self.most_open = 0
        self.hang = {}  # Assignment ID to the event that ends its wait.
        self.lose = set()  # Answers that never reach the worker.
        self.reply = None

    async def handle(self, request):
        path = request.url.path
        if path == "/api/auto-review/work":
            self.reviews += 1
            if self.work:
                return httpx.Response(200, json=self.work.pop())
            return httpx.Response(self.review_status)
        if path.startswith("/api/auto-review/work/"):
            self.answered.append(path.rsplit("/", 1)[1])
            return httpx.Response(200, json={})
        if path == "/api/agent/llm-complete":
            return httpx.Response(200, json={"text": "ok", "actual_model": "example"})
        assert path == TICKET_PATH, "the worker called another route"
        self.requests.append(request)
        if self.reply:
            return self.reply()
        body = json.loads(request.content)
        if body == {}:
            self.lists += 1
            return httpx.Response(200, json={"assignments": self.listed()})
        assert list(body) == ["assignment_id"]
        return await self.take(body["assignment_id"])

    def listed(self):
        if self.service is None:
            return self.ids
        found = self.service.poll(self.box["workstation_id"])
        ids = [each["id"] for each in (*found["unconfirmed"], *found["offers"])]
        return list(dict.fromkeys([*self.sessions, *ids]))

    async def take(self, key):
        self.asked.append(key)
        self.open.append(key)
        self.most_open = max(self.most_open, len(self.open))
        try:
            if self.service is not None:
                self.launch(key)
            if key in self.hang:
                await self.hang[key].wait()
            if key in self.lose:
                self.lose.remove(key)
                raise httpx.ReadError("the answer was lost", request=None)
            return httpx.Response(
                200, json={"assignment_id": key, "session_id": "s", "status": "started"}
            )
        finally:
            self.open.remove(key)

    def launch(self, key):
        if key in self.sessions:
            return
        box_id = self.box["workstation_id"]
        claim = self.service.claim(key, box_id)
        if claim["launch_allowed"]:
            self.claims += 1
        self.sessions[key] = f"session-{len(self.sessions) + 1}"
        start(self.service, claim, self.box, self.sessions[key])


@pytest.fixture
def seat(tmp_path, monkeypatch):
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW", "1")
    monkeypatch.setenv("KORY_SOURCE_URL", "https://source.test")
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", BEARER)
    monkeypatch.setenv("KORY_CODE_ROOT", str(tmp_path))
    monkeypatch.setenv("MIRA_KORY_TOKEN", BEARER)
    monkeypatch.delenv("KORY_SOURCE_WORKER_TICKETS", raising=False)
    monkeypatch.setattr(seat_worker, "POLL_SECONDS", 0.005)
    monkeypatch.setattr(seat_worker, "PICKUP_POLL_SECONDS", 0.005)
    monkeypatch.setattr(tickets, "ROUND_SECONDS", 0.01)
    monkeypatch.setattr(tickets, "NOT_READY_SECONDS", 0.01)
    path = tmp_path / "workstation" / "association.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"token": "box-token", "expires_at": time.time() + 900}))

    async def run(relay, until):
        """Run the worker until the condition holds."""
        transport = httpx.MockTransport(relay.handle)
        async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
            task = asyncio.create_task(seat_worker.run_worker(client=client))
            try:
                async with asyncio.timeout(5):
                    while not until():
                        assert not task.done()
                        await asyncio.sleep(0.002)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        assert relay.open == [], "a request outlived the worker"

    return SimpleNamespace(path=path, run=run)


@pytest.fixture
def source(network):  # noqa: F811
    net, _ = network
    box = connect(net)
    service = dispatch(net, Evidence(), box)
    authorize(service, box)
    return SimpleNamespace(net=net, box=box, service=service)


def status(source, row):
    return source.service.view(source.service._get(row["id"]))["status"]


async def test_an_offered_ticket_is_claimed_once_and_started_once(seat, source):
    row = queue(source.service)
    relay = Relay(source.service, source.box)
    await seat.run(relay, lambda: len(relay.asked) >= 3)
    assert set(relay.asked) == {row["id"]}
    assert (relay.claims, len(relay.sessions)) == (1, 1)
    assert status(source, row) == "started"
    assert {request.headers[ASSOCIATION_HEADER] for request in relay.requests} == {"box-token"}


async def test_only_the_association_goes_to_the_relay(seat):
    relay = Relay(ids=IDS[:1])
    await seat.run(relay, lambda: relay.asked)
    for request in relay.requests:
        assert "authorization" not in request.headers
        assert BEARER not in str(request.headers) + request.content.decode()
        assert request.url.host == "127.0.0.1"


@pytest.mark.parametrize("fault", ["lost", "slow"])
async def test_an_answer_that_never_arrives_makes_no_second_session(
    seat, source, monkeypatch, fault
):
    row = queue(source.service)
    relay = Relay(source.service, source.box)
    if fault == "lost":
        relay.lose.add(row["id"])
    else:
        monkeypatch.setattr(tickets, "ASSIGNMENT_TIMEOUT", 0.03)
        relay.hang[row["id"]] = asyncio.Event()
    await seat.run(relay, lambda: len(relay.asked) >= 3)
    assert (relay.claims, len(relay.sessions)) == (1, 1)
    assert relay.most_open == 1
    assert status(source, row) == "started"


async def test_a_hung_assignment_delays_neither_the_next_poll_nor_the_others(seat):
    relay = Relay(ids=IDS[:3])
    hung, *others = IDS[:3]
    relay.hang[hung] = asyncio.Event()
    await seat.run(
        relay, lambda: relay.lists >= 5 and min(relay.asked.count(key) for key in others) >= 3
    )
    assert relay.asked.count(hung) == 1
    assert relay.most_open <= tickets.MAX_OPEN


async def test_at_most_four_requests_are_open_and_the_longest_waiting_is_next(seat):
    relay = Relay(ids=IDS[:7])
    relay.hang = {key: asyncio.Event() for key in relay.ids}

    def step():
        if relay.lists < 5:
            return False
        if len(relay.asked) == 4:
            assert relay.asked == IDS[:4]
            relay.hang[IDS[1]].set()
        # The answered one is listed again, but goes behind those still waiting.
        return len(relay.asked) == 5 and relay.lists >= 10

    await seat.run(relay, step)
    assert relay.asked == IDS[:5]
    assert relay.most_open == 4


async def test_one_round_asks_for_every_listed_ticket(seat, monkeypatch):
    relay = Relay(ids=[f"{number:032x}" for number in range(1, 26)])

    def listed():
        monkeypatch.setattr(tickets, "ROUND_SECONDS", 60)  # No second round.
        return relay.ids

    monkeypatch.setattr(relay, "listed", listed)
    await seat.run(relay, lambda: len(relay.asked) >= 25)
    assert relay.asked == relay.ids
    assert relay.lists == 1
    assert relay.most_open <= tickets.MAX_OPEN


async def test_a_free_place_is_not_filled_during_an_outage_of_source(seat, monkeypatch):
    relay = Relay(ids=IDS[:7])
    relay.hang = {key: asyncio.Event() for key in relay.ids}
    polls = []

    def step():
        if len(relay.asked) == 4 and not polls:
            monkeypatch.setattr(SourceSeen, "recent", lambda self: False)
            relay.hang[IDS[0]].set()
            polls.append(relay.reviews)
        return bool(polls) and relay.reviews >= polls[0] + 5

    await seat.run(relay, step)
    assert relay.asked == IDS[:4]


async def test_reviews_go_on_while_the_relay_hangs(seat):
    relay = Relay(ids=IDS[:4])
    relay.hang = {key: asyncio.Event() for key in relay.ids}

    def step():
        if len(relay.open) == 4 and not relay.answered and not relay.work:
            relay.work.append({"work_id": "work-1", "body": {}, "timeout_seconds": 5})
        return bool(relay.answered)

    await seat.run(relay, step)
    assert set(relay.answered) == {"work-1"}


@pytest.mark.parametrize("code", [400, 403, 404, 500, 503])
async def test_a_relay_that_refuses_starts_nothing_and_is_logged_once(seat, caplog, code):
    caplog.set_level("INFO")
    relay = Relay()
    relay.reply = lambda: httpx.Response(code, json={"error": "no"})
    await seat.run(relay, lambda: len(relay.requests) >= 4 and relay.reviews >= 4)
    assert {request.content for request in relay.requests} == {b"{}"}
    said = [r for r in caplog.records if r.name == tickets.__name__]
    assert len(said) == 1
    assert str(code) in said[0].getMessage()


@pytest.mark.parametrize(
    "body", [b"", b"[]", b'{"assignments": 5}', b'{"assignments": ["../x", 5, null, "ABC"]}']
)
async def test_an_unusable_list_starts_nothing(seat, body):
    relay = Relay()
    relay.reply = lambda: httpx.Response(200, content=body)
    await seat.run(relay, lambda: len(relay.requests) >= 3)
    assert {request.content for request in relay.requests} == {b"{}"}


async def test_a_redirect_is_not_followed(seat):
    relay = Relay()
    relay.reply = lambda: httpx.Response(307, headers={"location": "https://elsewhere.test/"})
    await seat.run(relay, lambda: len(relay.requests) >= 3)
    assert {request.url.host for request in relay.requests} == {"127.0.0.1"}


async def test_a_relay_that_is_not_set_up_is_asked_less_often(seat, monkeypatch):
    monkeypatch.setattr(tickets, "NOT_READY_SECONDS", 60)
    relay = Relay()
    relay.reply = lambda: httpx.Response(503, json={})
    await seat.run(relay, lambda: relay.requests and relay.reviews >= 20)
    assert len(relay.requests) == 1


@pytest.mark.parametrize("problem", ["missing", "expired"])
async def test_without_a_usable_association_the_relay_is_not_asked(seat, problem):
    if problem == "missing":
        seat.path.unlink()
    else:
        seat.path.write_text(json.dumps({"token": "box-token", "expires_at": 1}))
    relay = Relay(ids=IDS)
    await seat.run(relay, lambda: relay.reviews >= 20)
    assert relay.requests == []


async def test_a_pause_starts_nothing_new_and_a_held_claim_still_settles(seat, source):
    held = queue(source.service)
    source.service.claim(held["id"], source.box["workstation_id"])
    checkin(source.net, source.box, free=3)
    waiting = queue(source.service, 2)
    source.service.switch(True)
    relay = Relay(source.service, source.box)
    await seat.run(relay, lambda: len(relay.asked) >= 3)
    assert set(relay.asked) == {held["id"]}
    assert relay.claims == 0
    assert (status(source, held), status(source, waiting)) == ("started", "queued")


async def test_an_outage_of_source_asks_the_relay_nothing(seat):
    relay = Relay(ids=IDS)
    relay.review_status = 500
    await seat.run(relay, lambda: relay.reviews >= 20)
    assert relay.requests == []


def test_source_counts_as_answering_for_two_minutes(monkeypatch):
    now = 1000.0
    monkeypatch.setattr(tickets.time, "monotonic", lambda: now)
    seen = SourceSeen()
    assert not seen.recent()
    seen.note()
    now += 120
    assert seen.recent()
    now += 1
    assert not seen.recent()


@pytest.mark.parametrize("value", ["0", "", "false", "off"])
async def test_the_switch_stops_the_loop(seat, monkeypatch, value):
    monkeypatch.setenv("KORY_SOURCE_WORKER_TICKETS", value)
    assert not tickets_on()
    relay = Relay(ids=IDS)
    await seat.run(relay, lambda: relay.reviews >= 20)
    assert relay.requests == []


async def test_without_a_relay_folder_there_is_no_ticket_loop(seat, monkeypatch):
    monkeypatch.delenv("KORY_CODE_ROOT")
    relay = Relay(ids=IDS)
    await seat.run(relay, lambda: relay.reviews >= 20)
    assert relay.requests == []


async def test_a_relay_on_another_machine_gets_no_association(seat, monkeypatch, caplog):
    monkeypatch.setenv("MIRA_KORY_URL", "https://relay.test")
    relay = Relay(ids=IDS)
    await seat.run(relay, lambda: relay.reviews >= 20)
    assert relay.requests == []
    assert "not on this machine" in caplog.text


@pytest.mark.parametrize(
    ("url", "local"),
    [
        ("http://127.0.0.1:8790", True),
        ("http://localhost:8790", True),
        ("http://[::1]:8790", True),
        ("http://10.0.0.5:8790", False),
        ("https://127.0.0.1.relay.test", False),
        ("", False),
    ],
)
def test_loopback_addresses(url, local):
    assert is_loopback(url) is local
