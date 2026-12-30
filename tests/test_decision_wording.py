"""HAI-15390: a decision's hand-typed wording reaches only the person who typed it.

Every person, session, repository and phrase here is synthetic.
"""

from __future__ import annotations

import asyncio
import gc
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import jwt
import pytest

from mira.registry import Actor, set_registry, wording
from mira.registry.db import RegistryDB
from mira.registry.pair_comparisons import comparison_revision
from mira.registry.provenance import ProvenanceStore, SourceRevision
from mira.registry.service import Registry
from mira.registry.wording import (
    BOT_STEERING,
    HAND_TYPED,
    HIDDEN,
    NOBODY,
    PLACEHOLDER_SUMMARY,
    PROMPT_ANSWER,
    Viewer,
    classify,
    classify_pending,
    hand_index,
    placeholder_title,
    present,
    public_records,
    scrub,
    viewer_for_actor,
    viewer_for_user,
)
from tests.screening_steps import LARGE
from tests.server_db import BACKENDS, fresh_database

REPO = "example/widget"
SECRET = "test-secret-of-adequate-length-123"
TYPIST = "pat@example.com"
OTHER = "sam@example.com"
# The canary: a person's exact words. No reader but the typist may ever see it.
CANARY = "violet harbor lantern protocol"
KEY = "harbor lantern"
TYPED = f"Keep the {CANARY} for every release cycle from now on."
AGENT = Actor("agent", "agent-session-1", "model-x")
PERSON = Actor("human", TYPIST)


class Clock:
    now = 1_800_000_000.0

    def __call__(self) -> float:
        self.now += 1
        return self.now


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("REGISTRY_JWT_SECRET", SECRET)
    yield _build_world(RegistryDB(path=str(tmp_path / "r.db")))
    set_registry(None)


@pytest.fixture(params=BACKENDS)
def any_world(request, tmp_path, monkeypatch):
    """``world`` on SQLite and on each configured database server."""
    monkeypatch.setenv("REGISTRY_JWT_SECRET", SECRET)
    if request.param == "sqlite":
        yield _build_world(RegistryDB(path=str(tmp_path / "r.db")))
        set_registry(None)
        return
    with fresh_database(request.param) as url:
        db = RegistryDB(url=url)
        try:
            yield _build_world(db)
        finally:
            set_registry(None)
            db.close()


def _build_world(db: RegistryDB) -> dict:
    reg = Registry(db, judge=None, clock=Clock())
    set_registry(reg)

    def put(fields: dict, actor: Actor) -> dict:
        base = {
            "kind": "decision",
            "repo": REPO,
            "session": "sess-1",
            "branch": "feat/cycle",
            "anchors": [{"path": "src/app.py", "qualified_name": "run"}],
        }
        return asyncio.run(reg.put_object({**base, **fields}, actor))["object"]

    hand = put({"title": TYPED, "body": TYPED}, PERSON)
    spare = put({"title": f"Retire the {CANARY} later", "body": TYPED}, PERSON)
    bot = put(
        {
            "title": "Release cycle policy",
            "body": f'Pat asked us to "{TYPED}" so the cycle stays fixed. We will '
            f"keep the {CANARY} for every release cycle.",
            "rationale": f"Because {TYPED}",
        },
        AGENT,
    )
    reg._add_rel(bot["id"], hand["id"], "derived_from", AGENT)
    reg._add_rel(
        bot["id"],
        hand["id"],
        "conflicts_with",
        AGENT,
        relation="narrows",
        new_clause="the cycle stays fixed",
        existing_clause=f"Keep the {CANARY}",
    )
    store = ProvenanceStore(reg)
    owner_words, _ = store.record_revision(
        SourceRevision(
            "registry",
            "owner_message",
            "sess-1#7",
            f"Yes. {TYPED}",
            source_labels={"subject": TYPIST, "session": "sess-1", "event": "7"},
        ),
        corpus=("", ""),
    )
    store.add_decision_version(
        bot["id"],
        revision=50,
        claim_text=bot["body"],
        corpus_id="",
        authority_tier="explicit_human",
        authority_reasons=["owner approved"],
        approval_evidence=[owner_words],
    )
    asyncio.run(reg.put_work({"ticket": "ABC-1", "title": "Ship the cycle", "repo": REPO}, PERSON))
    reg.link_work("abc-1", hand["id"], "records", PERSON)
    reg.link_work("abc-1", bot["id"], "records", PERSON)
    return {
        "reg": reg,
        "hand": hand["id"],
        "spare": spare["id"],
        "bot": bot["id"],
        "owner_words": owner_words,
    }


def leaks(value) -> bool:
    return KEY in json.dumps(value, default=str).lower()


# ── units ───────────────────────────────────────────────────────────────


def test_scrub_hides_quotes_and_copied_runs_but_keeps_the_rest():
    text = f'Pat said "{TYPED}" and we will keep the {CANARY} for every release.'
    out = scrub(text, [TYPED])
    assert KEY not in out.lower()
    assert out.startswith("Pat said ") and HIDDEN in out
    assert scrub("Use the 'COMMENT' event only.", []) == "Use the 'COMMENT' event only."
    assert scrub("Nothing to hide here at all", ["Something else entirely, said once"]) == (
        "Nothing to hide here at all"
    )
    # A short answer is still found, word for word.
    assert HIDDEN in scrub("We will use the short title now", ["Use the short title"])


def test_viewers_come_from_the_session_or_the_verified_token():
    assert viewer_for_user(type("U", (), {"username": "Pat@Example.com"})()).typed(TYPIST)
    assert viewer_for_actor(Actor("agent", "a", "m", owner=TYPIST)).typed(TYPIST)
    assert viewer_for_actor(Actor("agent", TYPIST, "m")).identities == frozenset()
    assert viewer_for_actor(Actor("human", TYPIST)).typed(TYPIST)
    assert not NOBODY.typed("")
    assert not Viewer(frozenset({""})).typed("")


def test_placeholder_title_names_only_the_date():
    assert placeholder_title({"decided_at": 1_800_000_000}) == (
        "A decision recorded on January 15, 2027"
    )
    assert placeholder_title({}) == "A recorded decision"


@pytest.mark.parametrize(
    ("row", "kw", "expected"),
    [
        # An agent's record is the agent's words, even when it quotes a person.
        ({"author_kind": "agent", "model": "m"}, {}, (BOT_STEERING, "")),
        (
            {"author_kind": "human", "model": "m", "body": "Paraphrase."},
            {"quotes": ["What she said."]},
            (BOT_STEERING, ""),
        ),
        # A person's own session quote, stored word for word.
        (
            {"author_kind": "human", "model": "", "body": "x"},
            {"typist": TYPIST},
            (HAND_TYPED, TYPIST),
        ),
        # An importer's verbatim quote of a person's source text.
        (
            {"author_kind": "human", "model": "importer/1", "body": "Keep  it."},
            {"quotes": ["Keep it."], "typist": "Pat@Example.com"},
            (HAND_TYPED, TYPIST),
        ),
        # The extractor's restatement, and its linked summary record.
        ({"author_kind": "human", "model": "", "basis": "migration"}, {}, (BOT_STEERING, "")),
        (
            {"author_kind": "human", "model": "", "source_id": "x:agent-summary"},
            {},
            (BOT_STEERING, ""),
        ),
        # A structured answer: an offered option, a typed one, an automated one.
        ({"author_kind": "human"}, {"answer": "option"}, (PROMPT_ANSWER, "")),
        ({"author_kind": "human"}, {"answer": "typed", "typist": TYPIST}, (HAND_TYPED, TYPIST)),
        ({"author_kind": "agent"}, {"answer": "option"}, (BOT_STEERING, "")),
        # No known typist: hidden from everyone.
        ({"author_kind": "human", "model": ""}, {}, (HAND_TYPED, "")),
    ],
)
def test_classify(row, kw, expected):
    assert classify(row, **kw) == expected


def test_writes_say_whose_words_and_unclassified_rows_are_classified(world):
    reg = world["reg"]
    assert reg.get(world["hand"])["wording_source"] == HAND_TYPED
    assert reg.get(world["hand"])["typed_by"] == TYPIST
    assert reg.get(world["bot"])["wording_source"] == BOT_STEERING
    reg.db.execute("UPDATE registry_decisions SET wording_source = '', typed_by = ''")
    counts = classify_pending(reg.db, batch=1)
    assert counts == {HAND_TYPED: 2, PROMPT_ANSWER: 0, BOT_STEERING: 1}
    assert reg.get(world["hand"])["typed_by"] == TYPIST
    assert reg.get(world["bot"])["wording_source"] == BOT_STEERING


def test_an_unclassified_record_is_nobodys_to_read(world):
    reg = world["reg"]
    reg.db.execute(
        "UPDATE registry_decisions SET wording_source = '' WHERE id = ?", (world["hand"],)
    )
    [row] = present(
        reg.db, [reg.get(world["hand"])], viewer_for_user(type("U", (), {"username": TYPIST})())
    )
    assert row["wording"] == {"source": HAND_TYPED, "visible": False, "text": ""}
    assert not leaks(row)


def test_each_record_shows_a_plain_title_summary_and_one_wording(world):
    reg = world["reg"]
    other = Viewer(frozenset({OTHER}))
    mine = Viewer(frozenset({TYPIST}))
    hand, bot = reg.get(world["hand"]), reg.get(world["bot"])
    [seen] = present(reg.db, [dict(hand)], other)
    assert seen["plain_title"].startswith("A decision recorded on ")
    assert seen["plain_summary"] == seen["summary"] == PLACEHOLDER_SUMMARY
    assert seen["wording"] == {"source": HAND_TYPED, "visible": False, "text": ""}
    assert seen["body"] == "" and seen["typed_by"] == ""
    [own] = present(reg.db, [dict(hand)], mine)
    assert own["wording"] == {"source": HAND_TYPED, "visible": True, "text": TYPED}
    assert own["body"] == TYPED and own["typed_by"] == TYPIST
    [steer] = present(reg.db, [dict(bot)], other)
    assert steer["wording"]["source"] == BOT_STEERING and steer["wording"]["visible"]
    assert "the cycle stays fixed" in steer["wording"]["text"] and not leaks(steer)
    # The typist reads a bot's quote of their own words.
    [steer_mine] = present(reg.db, [dict(bot)], mine)
    assert CANARY in steer_mine["body"]
    # Written plain text replaces the placeholder for everyone.
    reg.db.execute(
        "UPDATE registry_decisions SET plain_title = ?, plain_summary = ? WHERE id = ?",
        ("Fixed release cycle", "Releases keep one fixed cycle.", world["hand"]),
    )
    [seen] = present(reg.db, [reg.get(world["hand"])], other)
    assert (seen["title"], seen["summary"]) == (
        "Fixed release cycle",
        "Releases keep one fixed cycle.",
    )


# ── every output ────────────────────────────────────────────────────────


def _client(reg):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from mira.registry import install

    app = FastAPI()

    @app.middleware("http")
    async def user(request: Request, call_next):
        name = request.headers.get("x-test-user", OTHER)
        uid = int(request.headers.get("x-test-user-id", "1"))
        request.state.user = type("U", (), {"id": uid, "username": name, "is_admin": True})()
        return await call_next(request)

    install(app)
    return app, TestClient(app)


# Routes that return no decision text: agent network, settings, tokens, hooks.
NO_DECISION_TEXT = {
    ("POST", "/api/registry/token"),
    ("POST", "/api/registry/observe-merge"),
    ("POST", "/api/registry/observe-deploy"),
    ("GET", "/api/registry/agents"),
    ("GET", "/api/registry/agents/{session_id}"),
    ("POST", "/api/registry/agents/{session_id}/messages"),
    ("GET", "/api/registry/agents/{session_id}/messages"),
    ("GET", "/api/registry/agent-settings"),
    ("PUT", "/api/registry/agent-settings/personal"),
    ("PUT", "/api/registry/agent-settings/organization"),
    ("GET", "/api/registry/workstations/{workstation_id}/pool"),
    ("PUT", "/api/registry/workstations/{workstation_id}/reserve"),
    ("POST", "/api/registry/notices/seen"),
    # An answer to a preview returns the id of the approval, or nothing.
    ("POST", "/api/registry/scope-review/approve"),
    ("POST", "/api/registry/scope-review/decline"),
    ("GET", "/api/registry/github-logins"),
    ("PUT", "/api/registry/github-logins/{person}"),
    ("POST", "/api/registry/workstations/{workstation_id}/starts"),
    ("POST", "/api/registry/workstations/{workstation_id}/starts/dismiss-missing"),
    ("GET", "/api/registry/workstation-starts/{request_id}"),
    ("POST", "/api/registry/learned-rules/sync"),
    ("POST", "/api/registry/agent-rules/sync"),
    ("POST", "/api/registry/slack/events"),
    ("GET", "/api/registry/maps"),
    ("GET", "/api/registry/maps/{key}"),
    ("POST", "/api/registry/maps/import"),
    # Return ids and states only, never a decision's words.
    ("PUT", "/api/registry/work/{work_id}/job"),
    ("POST", "/api/registry/maps/{key}/jobs/{job_id}/confirm"),
}


def _place_a_decision_on_a_job(w) -> None:
    """A map with one job holding a ticket that a person's and an agent's decision belong to."""
    from mira.registry import process_map

    reg = w["reg"]
    asyncio.run(reg.put_work({"title": "Fix the cycle", "scope": "org", "ticket": "ACM-1"}, PERSON))
    for key in ("hand", "bot"):
        reg.db.execute("UPDATE registry_decisions SET ticket = 'ACM-1' WHERE id = ?", (w[key],))
    process_map.import_map(
        reg.db,
        {
            "map": {"key": "acme"},
            "roles": [{"name": "Manager"}],
            "jobs": [
                {
                    "id": "j1",
                    "process": "Sales",
                    "title": "Send the Quote",
                    "raci": [{"role": "Manager", "letter": "A"}],
                    "work": ["ACM-1"],
                }
            ],
        },
        actor="admin@example.com",
        dry_run=False,
    )
    _roadmap_on_the_same_ticket(reg)


def _roadmap_on_the_same_ticket(reg) -> None:
    """A roadmap whose one deliverable is worked on by that ticket."""
    from mira.registry import roadmap_import

    item = {
        "key": "dl-shelf",
        "kind": "deliverable",
        "title": "Shared shelf list",
        "date": "2031-05-16",
        "milestone": "M1",
        "work": ["ACM-1"],
    }
    roadmap = {
        "format": roadmap_import.FORMAT,
        "roadmap": {"key": "library", "name": "River Libraries"},
        "initiatives": [
            {"key": "desk", "name": "Quick front desk", "owner": "pat@example.com", "items": [item]}
        ],
        "milestones": [{"key": "M1", "name": "Borrow at any branch", "date": "2031-05-16"}],
    }
    roadmap_import.load(reg.db, [roadmap], actor="operator:test", dry_run=False)


def _rest_cases(w) -> dict[tuple[str, str], list[tuple[str, dict | None]]]:
    h, b, s = w["hand"], w["bot"], w["spare"]
    obj = "/api/registry/objects"
    return {
        ("GET", "/api/registry/queue"): [("/api/registry/queue", None)],
        ("GET", obj): [(f"{obj}?q={CANARY}", None), (f"{obj}?q=release", None), (obj, None)],
        ("GET", "/api/registry/roadmaps"): [("/api/registry/roadmaps", None)],
        ("GET", "/api/registry/roadmaps/{key}/today"): [
            ("/api/registry/roadmaps/library/today", None)
        ],
        ("GET", "/api/registry/roadmaps/{key}/overview"): [
            ("/api/registry/roadmaps/library/overview", None)
        ],
        ("GET", "/api/registry/roadmaps/{key}/initiatives"): [
            ("/api/registry/roadmaps/library/initiatives", None)
        ],
        ("GET", "/api/registry/roadmaps/{key}/initiatives/{initiative}"): [
            ("/api/registry/roadmaps/library/initiatives/desk", None)
        ],
        ("GET", "/api/registry/roadmaps/{key}/milestones"): [
            ("/api/registry/roadmaps/library/milestones", None)
        ],
        ("GET", "/api/registry/roadmaps/{key}/milestones/{milestone}"): [
            ("/api/registry/roadmaps/library/milestones/M1", None)
        ],
        ("GET", "/api/registry/roadmaps/{key}/items/{item}/packet"): [
            ("/api/registry/roadmaps/library/items/dl-shelf/packet", None)
        ],
        ("GET", "/api/registry/roadmaps/{key}/decisions/{ticket}/context"): [
            ("/api/registry/roadmaps/library/decisions/LIB-1/context", None)
        ],
        ("GET", "/api/registry/roadmaps/{key}/decision-contexts"): [
            ("/api/registry/roadmaps/library/decision-contexts?ticket=LIB-1", None)
        ],
        ("GET", "/api/registry/roadmaps/{key}/calendar"): [
            ("/api/registry/roadmaps/library/calendar", None)
        ],
        ("GET", "/api/registry/roadmaps/{key}/graph"): [
            ("/api/registry/roadmaps/library/graph", None)
        ],
        ("GET", "/api/registry/roadmaps/{key}/team"): [
            ("/api/registry/roadmaps/library/team", None)
        ],
        ("GET", "/api/registry/roadmaps/{key}/people/{person}"): [
            ("/api/registry/roadmaps/library/people/pat@example.com", None)
        ],
        ("GET", "/api/registry/decision-counts"): [("/api/registry/decision-counts", None)],
        ("GET", "/api/registry/decision-jobs"): [("/api/registry/decision-jobs?ids=x", None)],
        ("GET", obj + "/{object_id}"): [(f"{obj}/{h}", None), (f"{obj}/{b}", None)],
        ("GET", obj + "/{object_id}/chain"): [
            (f"{obj}/{h}/chain", None),
            (f"{obj}/{b}/chain", None),
        ],
        ("GET", obj + "/{object_id}/history"): [(f"{obj}/{b}/history", None)],
        ("GET", obj + "/{object_id}/evidence"): [
            (f"{obj}/{h}/evidence", None),
            (f"{obj}/{b}/evidence", None),
        ],
        ("GET", "/api/registry/evidence/{evidence_id}"): [
            (f"/api/registry/evidence/{w['owner_words']}", None)
        ],
        ("GET", "/api/registry/coverage"): [("/api/registry/coverage", None)],
        ("GET", "/api/registry/maps/{key}/jobs/{job_id}"): [
            ("/api/registry/maps/acme/jobs/j1", None)
        ],
        ("GET", "/api/registry/maps/{key}/gaps"): [("/api/registry/maps/acme/gaps", None)],
        ("GET", "/api/registry/plan/graph"): [("/api/registry/plan/graph?window=all", None)],
        ("POST", "/api/registry/questions"): [
            (
                "/api/registry/questions",
                {"question": "release cycle", "repo": REPO, "paths": ["src/app.py"]},
            )
        ],
        ("GET", "/api/registry/prs/{owner}/{repo}/{number}/decisions"): [
            ("/api/registry/prs/example/widget/7/decisions", None)
        ],
        ("POST", obj + "/{object_id}/approve"): [
            (f"{obj}/{h}/approve", {}),
            (f"{obj}/{b}/approve", {}),
        ],
        ("POST", obj + "/{object_id}/reject"): [(f"{obj}/{h}/reject", {})],
        ("POST", obj + "/{object_id}/confirm"): [(f"{obj}/{b}/confirm", {})],
        ("POST", obj + "/{object_id}/scope"): [(f"{obj}/{b}/scope", {"scope": "org"})],
        ("GET", obj + "/{object_id}/scope-question"): [(f"{obj}/{b}/scope-question", None)],
        ("POST", obj + "/{object_id}/scope-question"): [
            (f"{obj}/{b}/scope-question", {"id": "chl_none", "choice": "keep"})
        ],
        ("POST", obj + "/{object_id}/resolve"): [(f"{obj}/{b}/resolve", {"choice": "defer"})],
        ("POST", obj + "/batch-decision"): [
            (f"{obj}/batch-decision", {"ids": [s], "action": "confirm"})
        ],
        ("POST", obj + "/{object_id}/retire"): [(f"{obj}/{s}/retire", {"reason": "done"})],
        ("GET", "/api/registry/session-conflicts"): [
            ("/api/registry/session-conflicts?session=sess-1", None)
        ],
        ("GET", "/api/registry/notices"): [("/api/registry/notices", None)],
        ("GET", "/api/registry/scope-review"): [("/api/registry/scope-review", None)],
        ("GET", "/api/registry/conflict-prompts"): [("/api/registry/conflict-prompts", None)],
        ("GET", "/api/registry/expiry-recovery"): [("/api/registry/expiry-recovery", None)],
        ("GET", "/api/registry/concepts"): [("/api/registry/concepts", None)],
        ("GET", "/api/registry/anchors"): [
            ("/api/registry/anchors", None),
            ("/api/registry/anchors?limit=200", None),
        ],
        ("GET", "/api/registry/work"): [("/api/registry/work", None)],
        ("GET", "/api/registry/work-counts"): [("/api/registry/work-counts", None)],
        ("POST", "/api/registry/work"): [
            ("/api/registry/work", {"ticket": "ABC-3", "title": "More", "repo": REPO})
        ],
        ("GET", "/api/registry/work/{work_id}"): [("/api/registry/work/abc-1", None)],
        ("PATCH", "/api/registry/work/{work_id}"): [("/api/registry/work/abc-1", {"plan": "Ship"})],
        ("PUT", "/api/registry/work/{work_id}/text"): [
            (
                "/api/registry/work/abc-1/text",
                {"text": "Plan", "base_title": "Ship the cycle", "base_text": ""},
            )
        ],
        ("POST", "/api/registry/work/{work_id}/links"): [
            ("/api/registry/work/abc-1/links", {"target_id": h, "type": "records"})
        ],
        ("POST", "/api/registry/evidence"): [
            (
                "/api/registry/evidence",
                {"decision_ids": [h], "tested_revision": "abc", "method": "unit", "result": "pass"},
            )
        ],
        ("POST", "/api/registry/import"): [
            ("/api/registry/import", {"source_system": "manual", "items": []})
        ],
        ("GET", "/api/registry/import/{source_system}"): [("/api/registry/import/manual", None)],
        ("GET", "/api/registry/agent-rules/report"): [("/api/registry/agent-rules/report", None)],
        ("POST", "/api/registry/ticket-dispatch/intake"): [
            (
                "/api/registry/ticket-dispatch/intake",
                {
                    "repository": REPO,
                    "issue_id": "00000000-0000-0000-0000-000000000001",
                    "legacy_started": False,
                },
            )
        ],
        ("POST", "/api/registry/ticket-dispatch/pause"): [
            ("/api/registry/ticket-dispatch/pause", {"paused": True})
        ],
        ("POST", "/api/registry/roadmap-proof"): [
            ("/api/registry/roadmap-proof", {"roadmap": "library", "repo": REPO, "records": []})
        ],
        ("POST", "/api/registry/roadmap-values"): [
            ("/api/registry/roadmap-values", {"roadmap": "library", "repo": REPO, "records": []})
        ],
        ("PUT", "/api/registry/workstations/{workstation_id}/ticket-execution"): [
            (
                "/api/registry/workstations/w-unknown/ticket-execution",
                {"repository": REPO, "enabled": True},
            )
        ],
    }


def _preview_a_hand_typed_decision(w) -> None:
    """A preview that asks the typist about the decision they typed (``scope_review``)."""
    from mira.registry.scope_report import shown_digest, words_digest
    from mira.registry.scope_review import PREVIEW, WAITING, ScopeReviews

    reg = w["reg"]
    obj = reg.get(w["hand"])
    row = {
        "decision_id": obj["id"],
        "revision": obj["decision_revision"],
        "words": words_digest(obj),
        "shown": shown_digest(public_records(reg.db, [obj])[0]),
        "outcome": "candidate",
        "reason": "clear_preference",
        "owner": TYPIST,
        "scope_before": obj["scope"],
        "confidence": 1.0,
    }
    ScopeReviews(reg)._insert("run_1", PREVIEW, row, WAITING)


def _call(client, method: str, url: str, body: dict | None, user: str):
    headers = {"x-test-user": user}
    if method == "GET":
        return client.get(url, headers=headers)
    return client.request(method, url, json=body, headers=headers)


def _leaf_routes(routes):
    """Every route with a path, including those inside FastAPI's pathless
    include_router wrapper (newer FastAPI keeps them on ``original_router``)."""
    for route in routes:
        if isinstance(getattr(route, "path", None), str):
            yield route
            continue
        inner = getattr(route, "routes", None)
        if inner is None:
            inner = getattr(getattr(route, "original_router", None), "routes", None)
        yield from _leaf_routes(inner or ())


def test_no_rest_route_shows_a_persons_words_to_anyone_else(world):
    app, client = _client(world["reg"])
    _place_a_decision_on_a_job(world)
    _preview_a_hand_typed_decision(world)
    url = "/api/registry/scope-review"
    assert _call(client, "GET", url, None, OTHER).json() == {"items": []}
    assert world["hand"] in _call(client, "GET", url, None, TYPIST).text
    cases = _rest_cases(world)
    routes = {
        (method, route.path)
        for route in _leaf_routes(app.routes)
        if route.path.startswith("/api/registry")
        for method in getattr(route, "methods", ()) or ()
        if method != "HEAD"
    }
    # A walk that misses nested routes would pass on an empty set.
    assert len(routes) >= len(cases)
    missing = routes - set(cases) - NO_DECISION_TEXT
    assert not missing, f"add a privacy case for each new route: {sorted(missing)}"
    answered = 0
    for (method, _), calls in cases.items():
        for url, body in calls:
            res = _call(client, method, url, body, OTHER)
            assert not leaks(res.text), f"{method} {url} showed a person's words: {res.text[:400]}"
            answered += res.status_code < 400
    assert answered >= 25


def test_the_typist_reads_their_own_words_in_the_api(world):
    _, client = _client(world["reg"])
    h = world["hand"]
    seen = client.get(f"/api/registry/objects/{h}", headers={"x-test-user": TYPIST}).json()
    assert seen["wording"] == {"source": HAND_TYPED, "visible": True, "text": TYPED}
    found = client.get(f"/api/registry/objects?q={CANARY}", headers={"x-test-user": TYPIST}).json()
    assert h in {row["id"] for row in found}
    owner = client.get(
        f"/api/registry/evidence/{world['owner_words']}", headers={"x-test-user": TYPIST}
    ).json()
    assert CANARY in owner["original_text"]
    other = client.get(
        f"/api/registry/evidence/{world['owner_words']}", headers={"x-test-user": OTHER}
    ).json()
    assert other["original_text"] == "" and other["original_text_hidden"] is True


def _token(owner: str = "", **extra) -> str:
    claims = {
        "kind": "agent",
        "sub": "agent-x",
        "model": "model-x",
        "exp": int(time.time() + 600),
        **extra,
    }
    if owner:
        claims["owner"] = owner
    return jwt.encode(claims, SECRET, algorithm="HS256")


def _tool(client, tok: str, name: str, args: dict) -> dict:
    res = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        },
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert res.status_code == 200, res.text
    return res.json()["result"]


AGENT_NETWORK = {
    "register_agent_session",
    "renew_agent_session",
    "close_agent_session",
    "find_agent_sessions",
    "send_agent_message",
    "receive_agent_messages",
    "ack_agent_message",
    "get_agent_message_status",
    # Registers a machine; it reads and returns no decision text.
    "register_workstation",
}

DISPATCH_ASSIGNMENT = {"assignment_id": "0" * 32}
DISPATCH_CLAIM = {**DISPATCH_ASSIGNMENT, "claim_id": "1" * 32}
DISPATCH_CASES = {
    "poll_ticket_dispatch": [{}],
    "claim_ticket_dispatch": [DISPATCH_ASSIGNMENT],
    "check_ticket_dispatch_policy": [{**DISPATCH_CLAIM, "operation": "first_prompt"}],
    "report_ticket_dispatch_receipt": [{**DISPATCH_CLAIM, "outcome": "unknown"}],
    "report_ticket_dispatch_progress": [
        {**DISPATCH_CLAIM, "sequence": 1, "progress": 0, "state": "working"}
    ],
}


def _tool_cases(w) -> dict[str, list[dict]]:
    reg, h, b = w["reg"], w["hand"], w["bot"]
    pair = {
        "first_id": h,
        "first_revision": comparison_revision(reg.get(h)),
        "second_id": b,
        "second_revision": comparison_revision(reg.get(b)),
    }
    return {
        "put_decision": [
            {
                "kind": "decision",
                "title": "Release monthly",
                "body": "Release once a month.",
                "repo": REPO,
                "session": "sess-9",
                "branch": "feat/monthly",
            }
        ],
        "check_text_decisions": [{"session": "sess-1", "text": "Release once a month."}],
        "complete_text_decision_check": [{"job_id": "txt_missing"}],
        "read_text_filing_findings": [
            {"texts": [{"kind": "ticket", "ticket": "ABC-1", "text_hash": "a" * 64}]}
        ],
        "search_decisions": [{"query": CANARY}, {"query": "release cycle"}, {}],
        "list_missing_plain_summaries": [{}],
        "set_area_owners": [
            {"source": "page", "repo": REPO, "owners": [{"path": "a.py", "person": OTHER}]}
        ],
        "set_decision_plain_summary": [
            {
                "decision_id": h,
                "plain_title": "Regular releases",
                "plain_summary": "Keep the schedule.",
            }
        ],
        "get_live_decisions": [{"query": "release"}, {"ids": [h, b]}],
        "save_pair_comparison": [
            {**pair, "subject_id": h, "verdict": "same", "reason": f'Both say "{TYPED}"'}
        ],
        "get_pair_comparisons": [{"pairs": [pair]}],
        "supersede_decision": [{"new_id": b, "old_id": w["spare"]}],
        "retire_decision": [{"id": w["spare"]}],
        "get_decision_chain": [{"id": h}, {"id": b}],
        "link_anchor": [{"id": b, "path": "src/other.py"}],
        "get_context": [{"repo": REPO, "paths": ["src/app.py"]}, {"ticket": "ABC-1"}],
        "ask_source_question": [
            {"question": "release cycle", "repo": REPO, "paths": ["src/app.py"]}
        ],
        "request_review": [{"repo": REPO, "pr_number": 7}],
        "get_review_status": [{"repo": REPO, "pr_numbers": [7]}],
        "explain_pr_decisions": [{"repo": REPO, "pr_number": 7}],
        "resolve_conflict": [{"id": b, "choice": "defer"}],
        "session_conflicts": [{"session": "sess-1"}],
        "conflict_prompt_counts": [{}],
        "put_work": [{"ticket": "ABC-2", "title": "Other work", "repo": REPO}],
        "link_work": [{"work_id": "abc-1", "target_id": b, "type": "records"}],
        "put_evidence": [
            {"decision_ids": [h], "tested_revision": "abc", "method": "unit", "result": "pass"}
        ],
        **DISPATCH_CASES,
        "get_map_job": [{"map": "acme", "job": "j1"}],
        "search_map": [{"query": "quote"}],
        "get_roadmap": [{}, {"roadmap": "library"}],
        "get_roadmap_decision_contexts": [{"roadmap": "library", "tickets": ["LIB-1"]}],
        "get_roadmap_milestone": [{"roadmap": "library", "milestone": "M1"}],
        "get_work_packet": [{"roadmap": "library", "item": "cp-cards"}],
        "set_roadmap_owner": [{"roadmap": "library"}],
        "move_roadmap_date": [{"roadmap": "library"}],
        "edit_work_packet": [{"roadmap": "library"}],
        "review_work_brief": [{"roadmap": "library"}],
        "review_new_system": [{"roadmap": "library"}],
        "record_user_test": [{"roadmap": "library"}],
        "record_milestone_decision": [{"roadmap": "library"}],
        "set_roadmap_measure": [{"roadmap": "library"}],
        "record_roadmap_proof": [{"roadmap": "library", "repo": REPO, "records": []}],
        "record_roadmap_value": [{"roadmap": "library", "repo": REPO, "records": []}],
        "place_work": [
            {"ticket": "ABC-2", "map": "acme", "job": "j1", "state": "suggested", "reason": "r"}
        ],
    }


def test_no_mcp_tool_shows_a_persons_words_to_anyone_else(world):
    from mira.registry.mcp import TOOLS

    _, client = _client(world["reg"])
    cases = _tool_cases(world)
    missing = {t["name"] for t in TOOLS} - set(cases) - AGENT_NETWORK
    assert not missing, f"add a privacy case for each new tool: {sorted(missing)}"
    answered = 0
    for tok in (_token(OTHER), _token()):
        for name, calls in cases.items():
            for args in calls:
                result = _tool(client, tok, name, args)
                if name == "check_text_decisions":
                    assert result["structuredContent"]["reason"] == "unverified_session"
                if name in DISPATCH_CASES:
                    assert result["isError"]
                    assert json.loads(result["content"][0]["text"])["code"] == "forbidden"
                assert not leaks(result), (
                    f"{name} showed a person's words: {json.dumps(result)[:400]}"
                )
                answered += not result["isError"]
    assert answered >= 25


def test_a_persons_own_agent_reads_their_words(world):
    _, client = _client(world["reg"])
    mine = _tool(client, _token(TYPIST), "get_decision_chain", {"id": world["hand"]})
    assert leaks(mine)
    found = _tool(client, _token(TYPIST), "search_decisions", {"query": CANARY})
    assert world["hand"] in {row["id"] for row in found["structuredContent"]["items"]}
    other = _tool(client, _token(OTHER), "search_decisions", {"query": CANARY})
    assert other["structuredContent"]["items"] == []


def test_explicit_decision_ids_present_plain_wording_to_other_readers(world):
    reg = world["reg"]
    object_id = world["hand"]
    reg.db.execute(
        "UPDATE registry_decisions SET plain_title = ? WHERE id = ?",
        ("Fixed release cycle", object_id),
    )
    _, client = _client(reg)
    args = {"ids": [object_id]}
    other = _tool(client, _token(OTHER), "get_live_decisions", args)
    assert not other["isError"]
    assert "Fixed release cycle" in json.dumps(other["structuredContent"])
    assert "Fixed release cycle" in other["content"][0]["text"]
    assert not leaks(other)
    own = _tool(client, _token(TYPIST), "get_live_decisions", args)
    assert not own["isError"] and leaks(own)


# ── text that leaves the service ────────────────────────────────────────


def test_the_review_prompt_and_its_search_tool_carry_only_public_text(world):
    from mira.registry.prompt import registry_rule, search_approved

    reg = world["reg"]
    pr = type(
        "PR", (), {"owner": "example", "repo": "widget", "title": "Cycle", "description": ""}
    )()
    block = registry_rule(pr, ["src/app.py"])
    assert block is not None and "Release cycle policy" in block["content"]
    assert not leaks(block)
    assert not leaks(search_approved(reg, REPO, {"query": "release"}))
    assert search_approved(reg, REPO, {"query": CANARY}) == "[no registry entries match]"


def test_judges_outside_the_service_see_only_public_text(world):
    from mira.registry.conflicts import public_judge

    reg = world["reg"]
    seen: list[dict] = []

    async def judge(new: dict, existing: dict) -> dict:
        seen.extend([new, existing])
        return {"relation": "none", "new_clause": "", "existing_clause": ""}

    asyncio.run(public_judge(judge, reg.db)(reg.get(world["bot"]), reg.get(world["hand"])))
    assert seen and not leaks(seen)
    assert seen[1]["title"].startswith("A decision recorded on ")


def test_a_review_hit_never_quotes_a_persons_words(world):
    reg = world["reg"]

    async def judge(new: dict, existing: dict) -> dict:
        return {
            "relation": "reverses",
            "new_clause": "drop it",
            "existing_clause": f"Keep the {CANARY}",
            "screening": LARGE,
        }

    reg.judge = judge
    hunks = {"src/app.py": {"text": "def run():\n    return None\n", "line": 1}}
    out = asyncio.run(reg.decision_check(repo=REPO, hunks=hunks, pr_title="Drop the cycle"))
    hit = next(h for h in out["hits"] if h["approved_id"] == world["hand"])
    assert hit["existing_clause"] == HIDDEN
    assert not leaks(out)


def test_public_records_keep_the_originals_untouched(world):
    reg = world["reg"]
    row = reg.get(world["hand"])
    [public] = public_records(reg.db, [row])
    assert row["body"] == TYPED and not leaks(public)


def test_written_plain_text_never_repeats_a_persons_words(world):
    reg = world["reg"]
    reg.db.execute(
        "UPDATE registry_decisions SET plain_summary = ? WHERE id = ?",
        (f"They want to keep the {CANARY} for every release cycle.", world["hand"]),
    )
    [seen] = present(reg.db, [reg.get(world["hand"])], Viewer(frozenset({OTHER})))
    assert not leaks(seen) and HIDDEN in seen["plain_summary"]


def test_scrub_hides_quotations_that_wrap_and_short_line_block_quotes():
    assert HIDDEN in scrub('She said "one two\nthree four five".', [])
    assert "three" not in scrub('She said "one two\nthree four five".', [])
    block = scrub("Notes:\n> one\n> two\n> three\nDone.", [])
    assert block == f"Notes:\n{HIDDEN}\nDone."


def test_creating_session_writes_plain_text_and_keeps_original_private(world):
    reg = world["reg"]
    _, client = _client(reg)
    tok = _token(sub=TYPIST, kind="human")
    args = {
        "title": TYPED,
        "body": TYPED,
        "repo": REPO,
        "session": "sess-2",
        "branch": "feat/note",
    }
    ids = reg.db.execute("SELECT id FROM registry_decisions")
    for bad in (
        {"plain_summary": "Only one field."},
        {"plain_title": "Two\nlines", "plain_summary": "Keep the current schedule."},
        {"plain_title": "a" * 71, "plain_summary": "Keep the current schedule."},
        {"plain_title": "Release schedule", "plain_summary": "a" * 321},
        {"plain_title": "VIOLET—harbor lantern", "plain_summary": "Protocol. Keep the schedule."},
    ):
        error = _tool(client, tok, "put_decision", args | bad)
        assert error["isError"] and "plain_" in error["content"][0]["text"]
        assert not leaks(error)
        assert reg.db.execute("SELECT id FROM registry_decisions") == ids
    result = _tool(
        client,
        tok,
        "put_decision",
        args
        | {
            "plain_title": "Release schedule",
            "plain_summary": "Keep releasing on the same schedule.",
        },
    )
    assert not result["isError"]
    row = result["structuredContent"]["object"]
    assert row["plain_title"] == "Release schedule"
    assert row["plain_summary"] == "Keep releasing on the same schedule."
    assert reg.get(row["id"])["body"] == TYPED
    assert not leaks(present(reg.db, reg.get(row["id"]), NOBODY))


def test_only_the_verified_operator_can_page_and_fill_missing_plain_text(world, monkeypatch):
    from tests import registry_policy as rp

    reg = world["reg"]
    _, client = _client(reg)
    operator = _token(sub=rp.OPERATOR)
    args = {
        "decision_id": world["hand"],
        "plain_title": "Schedule for releases",
        "plain_summary": "Keep the same timing each time.",
    }
    before = reg.get(world["hand"])
    with rp.policy():
        monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", rp.OPERATOR)
        for outsider in (_token(rp.OPERATOR), _token(sub=rp.OPERATOR, repos=[REPO])):
            assert _tool(client, outsider, "list_missing_plain_summaries", {})["isError"]
            assert _tool(client, outsider, "set_decision_plain_summary", args)["isError"]
        cursor = ""
        items = []
        while cursor is not None:
            result = _tool(
                client, operator, "list_missing_plain_summaries", {"limit": 1, "after": cursor}
            )
            assert not result["isError"]
            page = result["structuredContent"]
            assert len(page["items"]) <= 1
            items.extend(page["items"])
            cursor = page["next_cursor"]
        assert [row["id"] for row in items] == sorted({row["id"] for row in items})
        row = next(row for row in items if row["id"] == world["hand"])
        assert row["wording_source"] == HAND_TYPED
        assert row["original_wording"]["body"] == before["body"]
        invalid = args | {"plain_summary": CANARY}
        assert _tool(client, operator, "set_decision_plain_summary", invalid)["isError"]
        assert not _tool(client, operator, "set_decision_plain_summary", args)["isError"]
        assert not _tool(client, operator, "set_decision_plain_summary", args)["isError"]
        assert _tool(
            client,
            operator,
            "set_decision_plain_summary",
            args | {"plain_title": "Different title"},
        )["isError"]
    after = reg.get(world["hand"])
    assert after == before | {
        "plain_title": args["plain_title"],
        "plain_summary": args["plain_summary"],
    }


def test_an_unlinked_copy_of_a_persons_words_is_hidden(world):
    reg = world["reg"]
    other = Viewer(frozenset({OTHER}))
    copy = asyncio.run(
        reg.put_object(
            {
                "kind": "decision",
                "title": "Unlinked copy",
                "body": f"Rule: keep the {CANARY} for every release cycle.",
                "repo": REPO,
                "session": "sess-3",
                "branch": "feat/copy",
            },
            Actor("agent", "a", "m", owner=TYPIST),
        )
    )["object"]
    [seen] = present(reg.db, [reg.get(copy["id"])], other)
    assert HIDDEN in seen["body"] and not leaks(seen)
    [mine] = present(reg.db, [reg.get(copy["id"])], Viewer(frozenset({TYPIST})))
    assert CANARY in mine["body"]
    # Words found only in a hand-typed record's alternatives, copied into plain text.
    alt = "ship the amber gauge rollout on fridays only"
    reg.db.execute(
        "UPDATE registry_decisions SET alternatives = ?, updated_at = updated_at + 1 WHERE id = ?",
        (json.dumps([alt]), world["spare"]),
    )
    reg.db.execute(
        "UPDATE registry_decisions SET plain_summary = ? WHERE id = ?",
        (f"Option: {alt}.", copy["id"]),
    )
    [seen] = present(reg.db, [reg.get(copy["id"])], other)
    assert "amber gauge" not in json.dumps(seen) and HIDDEN in seen["plain_summary"]


def test_search_counts_and_pages_only_what_the_reader_can_see(world):
    reg = world["reg"]
    other = Viewer(frozenset({OTHER}))
    # "harbor" appears only in the person's words and the bot's copies of them.
    assert reg.search_count("harbor", viewer=other) == 0
    assert reg.search_page("harbor", viewer=other, limit=1) == ([], False)
    assert reg.search_count("harbor", viewer=Viewer(frozenset({TYPIST}))) >= 2
    # The bot record is still found by its own public words.
    page, more = reg.search_page("stays fixed", viewer=other, limit=1)
    assert [row["id"] for row in page] == [world["bot"]] and more is False
    assert reg.search_count("stays fixed", viewer=other) == 1


def test_decision_cursor_never_spends_a_page_on_hidden_matches(world, monkeypatch):
    reg = world["reg"]
    with reg.db.transaction():
        for index in range(405):
            row = reg._blank("decision", AGENT)
            row.update(
                title=f"Release note {index}",
                body=f'Pat said "{TYPED}".',
                wording_source=BOT_STEERING,
            )
            reg._write(row, insert=True)
        for index in range(3):
            row = reg._blank("decision", AGENT)
            row.update(
                title=f"Public release note {index}",
                body="The harbor schedule stays fixed.",
                wording_source=BOT_STEERING,
                created_at=1,
            )
            reg._write(row, insert=True)

    # One word, so every match qualifies. The hidden ones are newer and far more.
    query = "harbor"
    viewer = Viewer(frozenset({OTHER}))
    expected, _ = reg.search_page(query, match="any", viewer=viewer)
    assert len(expected) == 3
    selections = []
    select = Registry._select

    def track(reader, where, params, *, kind):
        if reader.db.search_deadline is not None and "id IN (" in where:
            selections.append([value for value in params if str(value).startswith("dec_")])
        return select(reader, where, params, kind=kind)

    monkeypatch.setattr(Registry, "_select", track)
    _, client = _client(reg)
    arguments = {"query": query, "limit": 2}
    seen = []
    for page_number, expected_count in enumerate((2, 1)):
        selections.clear()
        result = _tool(client, _token(OTHER), "search_decisions", arguments)
        assert result["isError"] is False and not leaks(result)
        page = result["structuredContent"]
        assert len(page["items"]) == expected_count
        seen.extend(row["id"] for row in page["items"])
        assert page["has_more"] is (page_number < 1)
        assert bool(page["next_cursor"]) is page["has_more"]
        arguments["cursor"] = page["next_cursor"]
        # Only the rows of this page are read: no hidden match fills or lengthens it.
        assert [sorted(batch) for batch in selections] == [
            sorted(row["id"] for row in page["items"])
        ]
    assert seen == [row["id"] for row in expected]


def test_odd_stored_alternatives_never_break_presentation(world):
    reg = world["reg"]
    for raw in ("5", "true", '{"a": "b"}', "plain text"):
        reg.db.execute(
            "UPDATE registry_decisions SET alternatives = ?, updated_at = updated_at + 1 "
            "WHERE id = ?",
            (raw, world["spare"]),
        )
        [seen] = present(reg.db, [dict(reg.get(world["bot"]))], Viewer(frozenset({OTHER})))
        assert not leaks(seen)


def test_the_index_sees_a_change_that_keeps_count_and_time(world):
    reg = world["reg"]
    other = Viewer(frozenset({OTHER}))
    present(reg.db, [reg.get(world["bot"])], other)  # builds the index
    words = "the copper kettle schedule runs every tuesday night"
    reg.db.execute(
        "UPDATE registry_decisions SET rationale = ? WHERE id = ?", (words, world["spare"])
    )
    reg.db.execute(
        "UPDATE registry_decisions SET body = ? WHERE id = ?",
        (f"We noted {words}.", world["bot"]),
    )
    [seen] = present(reg.db, [reg.get(world["bot"])], other)
    assert "copper kettle" not in seen["body"]


def _run(text):
    words = [w for w in (wording._norm(t) for t in text.split()) if w]
    return tuple(words[: wording.COPIED_RUN])


def test_a_slow_full_rebuild_never_hides_a_newer_write(world, monkeypatch):
    """A full read that started before a write cannot leave the write's words out."""
    reg = world["reg"]
    viewer = Viewer(frozenset({OTHER}))
    hand_index(reg.db, viewer)
    started, resume = threading.Event(), threading.Event()
    execute = reg.db.execute

    def delay_full_read(sql, params=()):
        rows = execute(sql, params)
        if "AND 1 = 1" in sql and not started.is_set():
            started.set()
            assert resume.wait(timeout=5)
        return rows

    monkeypatch.setattr(reg.db, "execute", delay_full_read)
    words = "The copper kettle schedule runs every Tuesday night."
    with ThreadPoolExecutor(max_workers=1) as pool:
        older = pool.submit(wording._full_build, reg.db)
        try:
            assert started.wait(timeout=5)
            reg.db.execute(
                "UPDATE registry_decisions SET rationale = ? WHERE id = ?", (words, world["spare"])
            )
            assert _run(words) in hand_index(reg.db, viewer)
        finally:
            resume.set()
        wording._install(reg.db, older.result(timeout=5))
    # The older read is installed, but the next reader catches it up first.
    assert _run(words) in hand_index(reg.db, viewer)
    assert _run(words) not in hand_index(reg.db, Viewer(frozenset({TYPIST})))


def test_the_index_reads_only_changed_rows_after_a_write(world, monkeypatch):
    reg = world["reg"]
    viewer = Viewer(frozenset({OTHER}))
    hand_index(reg.db, viewer)
    reads = []
    execute = reg.db.execute

    def track(sql, params=()):
        if "LENGTH(alternatives), title" in sql:
            reads.append(list(params))
        return execute(sql, params)

    monkeypatch.setattr(reg.db, "execute", track)
    assert hand_index(reg.db, viewer) is not None and reads == []
    words = "A brand new hand typed rule about amber lighthouse keys."
    reg.db.execute(
        "UPDATE registry_decisions SET body = ?, updated_at = updated_at + 1 WHERE id = ?",
        (words, world["spare"]),
    )
    index = hand_index(reg.db, viewer)
    assert reads == [[world["spare"]]]
    assert _run(words) in index
    # Reclassified as a bot's words: its runs leave the index.
    reg.db.execute(
        "UPDATE registry_decisions SET wording_source = 'bot_steering' WHERE id = ?",
        (world["spare"],),
    )
    assert _run(words) not in hand_index(reg.db, viewer)


def _unsigned_change(reg, oid) -> tuple:
    """Swap two words of a hand row's text: no signature and no stamp sees it."""
    body = reg.get(oid)["body"]
    first, second, *rest = body.split(" ")
    swapped = " ".join([second, first, *rest])
    before = wording._signatures(reg.db), wording._stamp(reg.db)
    reg.db.execute("UPDATE registry_decisions SET body = ? WHERE id = ?", (swapped, oid))
    assert (wording._signatures(reg.db), wording._stamp(reg.db)) == before
    assert _run(swapped) != _run(body)
    return _run(body), _run(swapped)


LONG = "Amber lighthouse keys stay with the keeper on watch."


def _hand_body(reg, oid, body) -> None:
    reg.db.execute(
        "UPDATE registry_decisions SET body = ?, updated_at = updated_at + 1 WHERE id = ?",
        (body, oid),
    )


def test_an_old_index_is_read_again_in_the_background_before_it_expires(world, monkeypatch):
    reg = world["reg"]
    viewer = Viewer(frozenset({OTHER}))
    _hand_body(reg, world["spare"], LONG)
    hand_index(reg.db, viewer)
    old, new = _unsigned_change(reg, world["spare"])
    assert new not in hand_index(reg.db, viewer)
    monkeypatch.setattr(wording, "_INDEX_REFRESH", 0.0)
    deadline = time.monotonic() + 5
    while new not in (index := hand_index(reg.db, viewer)) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert new in index and old not in index


def test_the_index_gives_the_garbage_collector_nothing_to_visit_for_each_run(world):
    """HAI-16787: visiting millions of runs stopped the whole server for half a second."""
    reg = world["reg"]
    _hand_body(reg, world["spare"], LONG)
    hand_index(reg.db, Viewer())
    # Also after a row changed, which counts its runs again.
    _hand_body(reg, world["spare"], f"{LONG} And a few more words of the same person.")
    assert _run(LONG) in hand_index(reg.db, Viewer())
    for state in (wording._INDEX[reg.db], wording._full_build(reg.db)):
        assert len(state.runs) > 10
        assert {type(n) for item in state.runs.items() for n in item} == {int}
        assert {type(row[2]) for row in state.rows.values()} == {bytes}
        if sys.version_info < (3, 14):  # Later versions visit every dict.
            assert not gc.is_tracked(state.runs)


def test_two_word_runs_with_one_hash_hide_too_much_and_never_too_little(world, monkeypatch):
    reg = world["reg"]
    nobody = Viewer()
    other = "Seven quiet harbors open before the northern lights return again."
    monkeypatch.setattr(
        wording,
        "hash",
        lambda v: 7 if _run(LONG) == v or _run(other) == v else hash(v),
        raising=False,
    )
    _hand_body(reg, world["spare"], LONG)
    index = hand_index(reg.db, nobody)
    assert _run(LONG) in index and _run(other) in index
    row = reg._blank("decision", PERSON)
    row.update(title="Harbors", body=other, wording_source=HAND_TYPED, typed_by=TYPIST)
    reg._write(row, insert=True)
    hand_index(reg.db, nobody)
    reg.db.execute("DELETE FROM registry_decisions WHERE id = ?", (row["id"],))
    # The run that is left is still counted, so it stays hidden.
    assert _run(LONG) in hand_index(reg.db, nobody)


@pytest.mark.parametrize(
    ("old", "new"),
    [(1, 1 + sys.hash_info.modulus), (-0xFFFFFFFF, -0x1FFFFFFFF)],
    ids=["folded-integer", "signed-high-half"],
)
def test_a_run_that_takes_the_place_of_another_always_changes_the_mark(old, new):
    """Change history distinguishes both whole integers and signed halves that hash alike."""

    def row(run):
        return ("dec_1", (run,), TYPIST, wording._pack([run]), b"")

    state, fresh = wording._HandState(), wording._HandState()
    state.apply([row(old)], [])
    before = state.mark
    state.apply([row(new)], [])
    fresh.apply([row(new)], [])
    assert state.mark == fresh.mark != before
    marks, changes = state.changed(state.mark)
    assert before in marks
    assert {old, new} <= wording.ChangedRuns(changes).runs


def test_a_run_of_many_typists_leaves_no_half_made_counts_behind(world):
    reg = world["reg"]
    people = [f"person{i}@example.com" for i in range(12)]
    for who in [*people, people[0]]:
        row = reg._blank("decision", PERSON)
        row.update(title="Shared", body=LONG, wording_source=HAND_TYPED, typed_by=who)
        reg._write(row, insert=True)
    state = wording._full_build(reg.db)
    assert state.held(hash(_run(LONG))) == dict.fromkeys(people, 1) | {people[0]: 2}
    used = set(state.runs.values())
    assert all(key in used for key, held in state.holders.items() if len(held) > 1)
    # Counting one row at a time comes to the same.
    slow = wording._HandState()
    for row_id, (sig, who, runs, digest) in state.rows.items():
        slow.apply([(row_id, sig, who, runs, digest)], [])
    assert (slow.runs, slow.rows, slow.mark) == (state.runs, state.rows, state.mark)


def test_an_expired_index_works_out_only_the_rows_that_changed(world, monkeypatch):
    """HAI-16538: working out every row again stalled each search on the server."""
    reg = world["reg"]
    viewer = Viewer(frozenset({OTHER}))
    _hand_body(reg, world["spare"], LONG)
    hand_index(reg.db, viewer)
    parsed = []
    hand_runs = wording._hand_runs
    monkeypatch.setattr(
        wording, "_hand_runs", lambda *row: parsed.append(row[2][2]) or hand_runs(*row)
    )

    def expire():
        wording._INDEX[reg.db].built = time.monotonic() - wording._INDEX_TTL
        return hand_index(reg.db, viewer)

    expire()
    assert parsed == []
    assert time.monotonic() - wording._INDEX[reg.db].built < wording._INDEX_TTL / 2
    old, new = _unsigned_change(reg, world["spare"])
    index = expire()
    assert parsed == [reg.get(world["spare"])["body"]]
    assert new in index and old not in index
    # A row that left the table takes its runs with it, as a full build would.
    reg.db.execute("DELETE FROM registry_decisions WHERE id = ?", (world["spare"],))
    assert new not in expire()
    kept_index, full = wording._INDEX[reg.db], wording._full_build(reg.db)
    assert (kept_index.runs, kept_index.rows, kept_index.mark) == (full.runs, full.rows, full.mark)


def test_an_older_snapshot_never_takes_newer_private_words_out(world):
    """Readers share the index, so one with an older view must not undo a newer write."""
    reg = world["reg"]
    viewer = Viewer(frozenset({OTHER}))
    hand_index(reg.db, viewer)

    class Snapshot:
        wording_cache_key, in_transaction, search_deadline = reg.db, True, None
        postgres = reg.db.postgres
        stored = {
            sql: reg.db.execute(sql)
            for sql in (
                wording._stamp_sql(reg.db),
                f"SELECT id, {wording._SIGNATURE}, {wording._TEXTS} FROM registry_decisions "
                f"WHERE {wording._HAND_ROWS} AND 1 = 1",
            )
        }

        def execute(self, sql, params=()):
            return self.stored[sql]

    _hand_body(reg, world["spare"], LONG)
    in_use = hand_index(reg.db, viewer)
    assert _run(LONG) in in_use
    wording._INDEX[reg.db].built = time.monotonic() - wording._INDEX_TTL
    wording._build_once(Snapshot())
    assert _run(LONG) in in_use
    assert _run(LONG) in hand_index(reg.db, viewer)


def test_a_placeholder_or_original_wording_is_never_marked_as_a_written_summary(world):
    """HAI-15470: the dashboard tells a written plain text from a stand-in for one."""
    reg = world["reg"]
    other, typist = Viewer(frozenset({OTHER})), Viewer(frozenset({TYPIST}))
    [bot] = present(reg.db, [dict(reg.get(world["bot"]))], other)
    # No plain text yet: the bot's own title stands in, and says so.
    assert bot["plain_title_written"] is False and bot["plain_summary_written"] is False
    [mine] = present(reg.db, [dict(reg.get(world["hand"]))], typist)
    assert mine["plain_title_written"] is False  # their own words are not a summary
    reg.db.execute(
        "UPDATE registry_decisions SET plain_title = ?, plain_summary = ? WHERE id = ?",
        ("Releases keep one schedule", TYPED, world["bot"]),
    )
    [bot] = present(reg.db, [dict(reg.get(world["bot"]))], other)
    assert bot["plain_title_written"] is True
    # A written summary that is nothing but a person's hidden words is no summary.
    assert bot["plain_summary"] == PLACEHOLDER_SUMMARY
    assert bot["plain_summary_written"] is False


def _bot_row(reg, **fields) -> str:
    row = reg._blank("decision", AGENT)
    row.update(wording_source=BOT_STEERING, decided_at=1_800_000_000, **fields)
    with reg.db.transaction():
        reg._write(row, insert=True)
    return row["id"]


def test_a_bot_record_with_no_readable_words_shows_neutral_text(world):
    """HAI-16459: a bare hidden marker is not a title, a summary or visible text."""
    reg = world["reg"]
    other, typist = Viewer(frozenset({OTHER})), Viewer(frozenset({TYPIST}))
    oid = _bot_row(reg, title=TYPED, body=TYPED)
    [seen] = present(reg.db, [dict(reg.get(oid))], other)
    assert seen["plain_title"] == "A decision recorded on January 15, 2027"
    assert seen["plain_summary"] == PLACEHOLDER_SUMMARY
    # The placeholders are stand-ins, never written plain text.
    assert seen["plain_title_written"] is False and seen["plain_summary_written"] is False
    assert seen["wording"] == {"source": BOT_STEERING, "visible": False, "text": HIDDEN}
    assert seen["title"] == seen["body"] == HIDDEN and not leaks(seen)
    assert wording.public_titles(reg.db, [oid]) == {oid: seen["plain_title"]}
    # The typist reads the copy of their own words, as before.
    [mine] = present(reg.db, [dict(reg.get(oid))], typist)
    assert mine["plain_title"] == mine["plain_summary"] == TYPED
    assert mine["wording"] == {"source": BOT_STEERING, "visible": True, "text": TYPED}


def test_each_partly_readable_field_stays_as_it_is(world):
    reg = world["reg"]
    other = Viewer(frozenset({OTHER}))
    partly = _bot_row(reg, title=TYPED, body=f"Weekly: {TYPED}")
    [seen] = present(reg.db, [dict(reg.get(partly))], other)
    assert seen["plain_title"].startswith("A decision recorded on ")
    assert seen["plain_summary"] == seen["wording"]["text"] == f"Weekly: {HIDDEN}"
    assert seen["wording"]["visible"] is True
    # Nothing was hidden in an empty text, so nothing changes for it.
    empty = _bot_row(reg, title="", body="")
    [seen] = present(reg.db, [dict(reg.get(empty))], other)
    assert seen["plain_title"] == seen["plain_summary"] == ""
    assert seen["wording"] == {"source": BOT_STEERING, "visible": True, "text": ""}


def test_a_title_cut_inside_a_word_of_a_hidden_text_is_neutral(world):
    reg = world["reg"]
    other = Viewer(frozenset({OTHER}))
    cut = TYPED[:-2]
    assert cut.endswith(" o")

    def seen(**fields) -> dict:
        return present(reg.db, [dict(reg.get(_bot_row(reg, **fields)))], other)[0]

    hidden = seen(title=cut, body=TYPED)
    assert hidden["title"] == HIDDEN  # no scrap of the cut word in any field
    assert hidden["plain_title"] == "A decision recorded on January 15, 2027"
    assert hidden["plain_title_written"] is False
    assert hidden["plain_summary"] == PLACEHOLDER_SUMMARY
    assert hidden["wording"]["visible"] is False
    # Punctuation alone in the other field is nothing to read.
    assert seen(title=cut, summary="...", body=TYPED)["title"] == HIDDEN
    # One readable word in the text keeps the text, but not the scrap in the title.
    partly = seen(title=cut, body=f"{TYPED} Weekly.")
    assert partly["title"] == HIDDEN
    assert partly["plain_title"] == "A decision recorded on January 15, 2027"
    assert partly["plain_summary"] == partly["wording"]["text"] == f"{HIDDEN} Weekly."
    assert partly["wording"]["visible"] is True
    # The same when only the summary is readable.
    assert seen(title=cut, summary="Weekly.", body=TYPED)["title"] == HIDDEN
    # A title with words of its own is no scrap, and neither is a written plain title.
    own = seen(title=f"Release rule: {TYPED}", body=TYPED)
    assert own["plain_title"] == f"Release rule: {HIDDEN}"
    assert seen(title=cut, body=TYPED, plain_title="Release rule")["plain_title"] == "Release rule"


SAID = "Always store amber gauges beside thermoregulators near the northern window"
NOTE = f"Release note: {SAID}. Weekly checks follow."


def _said_by_the_typist(world) -> None:
    world["reg"].db.execute(
        "UPDATE registry_decisions SET body = ?, updated_at = updated_at + 1 WHERE id = ?",
        (SAID, world["spare"]),
    )


@pytest.mark.parametrize(
    ("last", "shown"),
    [
        ("near the nor", f"Release note: {HIDDEN}"),  # inside a private word
        ("amber gauges", f"Release note: {HIDDEN}"),  # too few private words to match
        ("Alw", f"Release note: {HIDDEN}"),
        ("northern window", f"Release note: {HIDDEN}"),  # exactly at the end
        ("window. Weekly che", f"Release note: {HIDDEN} Weekly che"),  # inside a readable word
        ("Release no", "Release no"),  # before any private word
    ],
)
@pytest.mark.parametrize("field", ["body", "summary"])
def test_a_cut_title_hides_what_its_text_hides(world, last, shown, field):
    """HAI-16469: the start of a text shows no private word the text itself hides."""
    reg = world["reg"]
    _said_by_the_typist(world)
    title = NOTE[: NOTE.index(last) + len(last)]
    # The text may wrap where the title has a space.
    oid = _bot_row(reg, title=title, **{field: NOTE.replace(" ", "\n ", 3)})
    [seen] = present(reg.db, [dict(reg.get(oid))], Viewer(frozenset({OTHER})))
    assert seen["title"] == seen["plain_title"] == shown
    assert wording.public_titles(reg.db, [oid]) == {oid: shown}
    assert seen["wording"]["visible"] is True and "Weekly checks" in seen[field]
    [mine] = present(reg.db, [dict(reg.get(oid))], Viewer(frozenset({TYPIST})))
    assert mine["title"] == mine["plain_title"] == title


@pytest.mark.parametrize("title", ["Release note: Always store amber gau", "Gauge storage"])
def test_a_stored_plain_title_hides_what_its_text_hides(world, title):
    """A stored plain title is shown before the title, so it follows the same rule."""
    reg = world["reg"]
    _said_by_the_typist(world)
    cut = "Release note: Always store"
    oid = _bot_row(reg, title=title, plain_title=cut, body=NOTE)
    other, typist = Viewer(frozenset({OTHER})), Viewer(frozenset({TYPIST}))
    [seen] = present(reg.db, [dict(reg.get(oid))], other)
    assert seen["plain_title"] == f"Release note: {HIDDEN}"
    assert seen["plain_title_written"] is True
    assert wording.public_titles(reg.db, [oid]) == {oid: seen["plain_title"]}
    assert reg.search_count("always", viewer=other) == 0
    [mine] = present(reg.db, [dict(reg.get(oid))], typist)
    assert mine["plain_title"] == cut
    # With nothing readable left, the usual stand-in shows.
    bare = _bot_row(reg, title=title, plain_title="Always store", body=SAID)
    [seen] = present(reg.db, [dict(reg.get(bare))], other)
    assert seen["plain_title"] == "A decision recorded on January 15, 2027"
    assert seen["plain_title_written"] is False


def test_hidden_parts_past_the_title_are_not_searched():
    words = wording._start_of("Release note: Always sto", NOTE)
    start = NOTE.index(SAID)

    def spans():
        yield start, start + len(SAID)
        yield len(NOTE), len(NOTE) + 5
        raise AssertionError("read past the first hidden part beyond the title")

    assert wording._spans_in_start(words, spans()) == [(start, len("Release note: Always sto"))]
    assert wording._spans_in_start([], spans()) == []


def test_a_title_cut_inside_a_quotation_hides_its_start(world):
    reg = world["reg"]
    text = 'The note says "keep all of the copper kettles warm" and more.'
    oid = _bot_row(reg, title=text[: text.index("copp") + 4], body=text)
    [seen] = present(reg.db, [dict(reg.get(oid))], Viewer(frozenset({OTHER})))
    assert seen["title"] == f"The note says {HIDDEN}"


def test_a_title_starting_both_texts_hides_what_either_hides(world):
    reg = world["reg"]
    _said_by_the_typist(world)
    title = "Release note: Always store amber"
    oid = _bot_row(reg, title=title, summary=f"{title} paint.", body=NOTE)
    [seen] = present(reg.db, [dict(reg.get(oid))], Viewer(frozenset({OTHER})))
    assert seen["title"] == f"Release note: {HIDDEN}"


def test_other_titles_do_not_change(world):
    reg = world["reg"]
    _said_by_the_typist(world)
    other = Viewer(frozenset({OTHER}))
    for title, body in (
        ("Store amber gauges", NOTE),  # not the start of its text
        ("Release notes: Always store", NOTE),
        ("Weekly checks fol", "Weekly checks follow the usual list."),  # nothing hidden
        ("Weekly  checks\nfol", "Weekly checks follow the usual list."),
    ):
        [seen] = present(reg.db, [dict(reg.get(_bot_row(reg, title=title, body=body)))], other)
        assert seen["title"] == seen["plain_title"] == title


def test_search_never_matches_the_scrap_of_a_cut_title(world):
    reg = world["reg"]
    _said_by_the_typist(world)
    other, typist = Viewer(frozenset({OTHER})), Viewer(frozenset({TYPIST}))
    oid = _bot_row(reg, title="Release note: Always store amber gau", body=NOTE)
    for word in ("gau", "amber"):
        assert reg.search_count(word, viewer=other) == 0
        assert reg.search_page(word, viewer=other) == ([], False)
        found, _ = reg.search_page(word, viewer=typist)
        assert oid in {row["id"] for row in found}
    found, _ = reg.search_page("release", viewer=other)
    assert oid in {row["id"] for row in found}


def test_a_cut_title_adds_no_second_scrub_of_a_text(world, monkeypatch):
    reg = world["reg"]
    _said_by_the_typist(world)
    title = "Release note: Always store amber gau"
    oid = _bot_row(reg, title=title, body=NOTE)
    calls = []
    spans = wording._hidden_spans
    monkeypatch.setattr(
        wording, "_hidden_spans", lambda text, *a, **k: calls.append(text) or spans(text, *a, **k)
    )
    present(reg.db, [dict(reg.get(oid))], Viewer(frozenset({OTHER})))
    assert sorted(filter(None, calls)) == sorted([title, NOTE])


def test_a_cut_title_too_short_to_match_is_neutral_and_not_searchable(world):
    """Six words match as one run. Cut inside the sixth, the title matches nothing."""
    reg = world["reg"]
    other, typist = Viewer(frozenset({OTHER})), Viewer(frozenset({TYPIST}))
    said = "Always store amber gauges beside thermoregulators"
    reg.db.execute(
        "UPDATE registry_decisions SET body = ?, updated_at = updated_at + 1 WHERE id = ?",
        (said, world["spare"]),
    )
    cut = said.removesuffix("regulators")
    oid = _bot_row(reg, title=cut, body=said)
    [seen] = present(reg.db, [dict(reg.get(oid))], other)
    assert seen["title"] == seen["body"] == HIDDEN
    assert seen["plain_title"].startswith("A decision recorded on ")
    assert "amber" not in json.dumps(seen) and "thermo" not in json.dumps(seen)
    [mine] = present(reg.db, [dict(reg.get(oid))], typist)
    assert mine["title"] == mine["plain_title"] == cut
    for word in ("thermo", "amber"):
        assert reg.search_count(word, viewer=other) == 0
        assert reg.search_page(word, viewer=other) == ([], False)
        found, _ = reg.search_page(word, viewer=typist)
        assert oid in {row["id"] for row in found}


def test_each_written_plain_field_is_scrubbed_once(world, monkeypatch):
    reg = world["reg"]
    oid = _bot_row(
        reg, title="Rule", body="Weekly.", plain_title="Release rule", plain_summary=TYPED
    )
    calls = []
    spans = wording._hidden_spans
    monkeypatch.setattr(
        wording, "_hidden_spans", lambda text, *a, **k: calls.append(text) or spans(text, *a, **k)
    )
    [seen] = present(reg.db, [dict(reg.get(oid))], Viewer(frozenset({OTHER})))
    assert [calls.count(text) for text in ("Release rule", TYPED)] == [1, 1]
    assert (seen["plain_title_written"], seen["plain_summary_written"]) == (True, False)
    assert seen["plain_summary"] == PLACEHOLDER_SUMMARY


def _linked(object_id: str, **fields) -> wording._Info:
    """A bot's record with every text filled in, and people's texts it may repeat."""
    texts = {
        "title": "Release note on gauges",
        "summary": f"So {CANARY} it is.",
        "body": f"Ship it. {TYPED} Done.",
        "plain_title": "Gauges stay",
        "plain_summary": f"We {CANARY} always.",
    }
    info = wording._Info(id=object_id, source=BOT_STEERING, **{**texts, **fields})
    info.hidden = [
        (text, wording._Words(True, TYPIST))
        for text in (CANARY, TYPED, *(f"other words number {i} said here" for i in range(40)))
    ]
    return info


def _redactor(viewer: Viewer = wording.NOBODY) -> wording.Redactor:
    return wording.Redactor(None, viewer, index=wording.HandRuns(wording._HandState(), viewer))


def test_texts_linked_to_a_record_are_split_into_runs_once(monkeypatch):
    """Each text of a record was searched after splitting every linked text again."""
    split = []
    grams = wording.grams_of
    monkeypatch.setattr(
        wording, "grams_of", lambda texts, **k: split.extend(texts := list(texts)) or grams(texts)
    )
    info = _linked("dec_a")
    titles, texts = _redactor().searchable(info)
    assert "harbor" not in " ".join([*titles, *texts]) and HIDDEN in texts[0]
    assert sorted(split) == sorted(text for text, _ in info.hidden)


def test_hidden_texts_may_be_the_keys_of_a_mapping():
    assert scrub("alpha beta gamma", {"alpha beta gamma": None}) == HIDDEN


def test_runs_kept_for_one_record_or_text_never_serve_another():
    """Same reader, one redactor: other linked texts, or another record, are split afresh."""
    redactor = _redactor()
    first, second = _linked("dec_a"), _linked("dec_b")
    second.hidden = [("Release note on gauges", wording._Words(True, TYPIST))]
    for info in (first, second, first):
        assert redactor.searchable(info) == _redactor().searchable(info)
    before = redactor.searchable(first)
    first.hidden = second.hidden
    redactor._spans, redactor._titles = {}, {}
    assert redactor.searchable(first) == _redactor().searchable(first) != before
    # The typist still reads their own words in a record someone else's reader does not.
    typist = _redactor(Viewer(frozenset({TYPIST})))
    assert CANARY in " ".join(typist.searchable(_linked("dec_a"))[1])


@pytest.mark.parametrize(
    "text",
    [
        "It's a well-known (rule): \u201cKeep\u201d it \u2014 always!",
        "Stra\u00dfe \ufb01x \u0130stanbul na\u00efve e\u0301t\u00e9 \u03a3\u03c2 \uff11\uff12",
        "one\u00a0two\u2028three\x1cfour\x85five\u200bsix",
        "... -- !? \u2026",
        "_a_ b_c\n> quoted\ttext",
        "",
    ],
)
def test_the_quick_word_split_finds_the_words_that_are_placed(text):
    """Linked texts are split the quick way and matched against words with places."""
    assert wording._norms(text) == [norm for _, _, norm in wording._tokens(text)]


@pytest.mark.parametrize("match", ["all", "any"])
def test_search_never_matches_a_placeholder(world, match):
    """A placeholder word that a hidden text also holds must not confirm it."""
    reg = world["reg"]
    other = Viewer(frozenset({OTHER}))
    said = "Every decision recorded about the amber gauge stays with pat"
    reg.db.execute(
        "UPDATE registry_decisions SET body = ?, updated_at = updated_at + 1 WHERE id = ?",
        (said, world["spare"]),
    )
    copied = _bot_row(reg, title=said, body=said)
    # The same words, repeated by the written plain text of a hand-typed record.
    reg.db.execute(
        "UPDATE registry_decisions SET plain_title = ?, plain_summary = ? WHERE id = ?",
        (said, said, world["hand"]),
    )
    for word in ("decision", "recorded"):
        assert reg.search_count(word, match=match, viewer=other) == 0
        assert reg.search_page(word, match=match, viewer=other) == ([], False)
    found, _ = reg.search_page("recorded", match=match, viewer=Viewer(frozenset({TYPIST})))
    assert copied in {row["id"] for row in found}
    # Written plain text that says something is still searchable.
    reg.db.execute(
        "UPDATE registry_decisions SET plain_title = ? WHERE id = ?",
        ("Gauge decision kept", world["hand"]),
    )
    found, _ = reg.search_page("decision", match=match, viewer=other)
    assert [row["id"] for row in found] == [world["hand"]]


@pytest.mark.parametrize("match", ["all", "any"])
def test_search_never_matches_the_hidden_marker(world, match):
    """HAI-16479: a marker word that the hidden quote also holds must not confirm it."""
    reg = world["reg"]
    other, typist = Viewer(frozenset({OTHER})), Viewer(frozenset({TYPIST}))
    said = "Always store the exact amber gauge beside hidden thermoregulators"
    reg.db.execute(
        "UPDATE registry_decisions SET body = ?, updated_at = updated_at + 1 WHERE id = ?",
        (said, world["spare"]),
    )
    quoted = f'Pat said "{said}". Review placement weekly.'
    oid = _bot_row(
        reg, title="Gauge rule", body=quoted, plain_title="Gauge rule", plain_summary=quoted
    )
    [seen] = present(reg.db, [dict(reg.get(oid))], other)
    assert HIDDEN in seen["body"] and HIDDEN in seen["plain_summary"]
    assert seen["plain_summary_written"] is True
    _, client = _client(reg)

    def ranked(word: str) -> list[str]:
        result = _tool(client, _token(OTHER), "search_decisions", {"query": word})
        assert result["isError"] is False
        return [row["id"] for row in result["structuredContent"]["items"]]

    for word in ("exact", "hidden"):
        assert reg.search_count(word, match=match, viewer=other) == 0
        assert reg.search_page(word, match=match, viewer=other) == ([], False)
        assert ranked(word) == []
        # The person still finds their own record.
        found, _ = reg.search_page(word, match=match, viewer=typist)
        assert world["spare"] in {row["id"] for row in found}
    # A readable word next to the marker still matches.
    assert reg.search_count("placement", match=match, viewer=other) == 1
    found, _ = reg.search_page("placement", match=match, viewer=other)
    assert [row["id"] for row in found] == ranked("placement") == [oid]


def test_written_ignores_hidden_markers_and_punctuation():
    from mira.registry.wording import written

    assert written("", "") is False
    assert written("x", HIDDEN) is False
    assert written("x", f" {HIDDEN}. ") is False
    assert written("x", f"Keep {HIDDEN} weekly") is True


class _WatchedRuns(dict):
    """The index's run map, calling ``hook`` after every change a writer makes."""

    hook = staticmethod(lambda: None)

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self.hook()

    def pop(self, *args):
        out = super().pop(*args)
        self.hook()
        return out


def test_an_index_update_never_lets_a_reader_see_private_words_mid_change(world):
    """A reader scrubbing while a writer updates a row still hides that row's words.

    Every intermediate state of the shared index is checked: the private quote
    is hidden before, during (after each single change) and after the update.
    """
    reg = world["reg"]
    private = "Only the typist may read the saffron gateway rollout order here."
    row = reg._blank("decision", PERSON)
    row.update(title="Rollout order", body=private, wording_source=HAND_TYPED, typed_by=TYPIST)
    reg._write(row, insert=True)
    bot_text = f"The agent noted that {private.lower()}"
    nobody = Viewer()
    assert CANARY not in scrub(bot_text, index=hand_index(reg.db, nobody))
    assert "saffron gateway" not in scrub(bot_text, index=hand_index(reg.db, nobody))

    state = wording._INDEX[reg.db]
    watched = _WatchedRuns(state.runs)
    state.runs = watched
    seen = []

    def check():
        shown = scrub(bot_text, index=wording.HandRuns(state, nobody))
        seen.append(shown)
        assert "saffron gateway" not in shown, "private words shown mid-update"

    watched.hook = check
    # The row changes (same private body, a new rationale): every run is re-counted.
    reg.db.execute(
        "UPDATE registry_decisions SET rationale = ?, updated_at = updated_at + 1 WHERE id = ?",
        ("Picked after the incident review in the spring.", row["id"]),
    )
    hand_index(reg.db, nobody)
    assert seen, "the update changed no runs, so nothing was checked"
    assert "saffron gateway" not in scrub(bot_text, index=hand_index(reg.db, nobody))
    # The typist still reads their own words.
    assert "saffron gateway" in scrub(
        bot_text, index=hand_index(reg.db, Viewer(frozenset({TYPIST})))
    )


# ── which source text is read (HAI-16096) ───────────────────────────────

# Said only in an owner message, so nothing but that message's text can hide it.
APPROVED = "amber ridge signal cadence"


def _source_text(world, kind: str, source_id: str, text: str) -> str:
    evidence_id, _ = ProvenanceStore(world["reg"]).record_revision(
        SourceRevision("registry", kind, source_id, text, source_labels={"subject": TYPIST}),
        corpus=("", ""),
    )
    return evidence_id


def _approve_in_words_only_the_message_holds(world) -> None:
    reg = world["reg"]
    message = _source_text(world, "owner_message", "sess-1#8", f"Use the {APPROVED}")
    ProvenanceStore(reg).add_decision_version(
        world["bot"],
        revision=51,
        claim_text="Approved.",
        corpus_id="",
        authority_tier="explicit_human",
        authority_reasons=["owner approved"],
        approval_evidence=[message],
    )
    reg.db.execute(
        "UPDATE registry_decisions SET body = ? WHERE id = ?",
        (f"We will use the {APPROVED} for the release cycle.", world["bot"]),
    )


def test_only_an_owner_messages_text_is_read(any_world, monkeypatch):
    large = _source_text(any_world, "note", "note-1", "synthetic words " * 60_000)
    db = any_world["reg"].db
    execute, sent = db.execute, []

    def recording(sql, params=()):
        rows = list(execute(sql, params))
        if "FROM registry_source_revisions" in sql:
            sent.extend(rows)
        return rows

    monkeypatch.setattr(db, "execute", recording)
    found = wording.Store(db).revisions([large, any_world["owner_words"]])
    # What the database sent, before any Python could blank it.
    by_id = {row[0]: row for row in sent}
    assert set(by_id) == {large, any_world["owner_words"]}
    assert not any("synthetic words" in str(value) for value in by_id[large])
    assert any(TYPED in str(value) for value in by_id[any_world["owner_words"]])
    assert found[any_world["owner_words"]]["original_text"] == f"Yes. {TYPED}"
    assert found[large]["original_text"] == ""
    assert (found[large]["source_type"], found[large]["source_id"]) == ("note", "note-1")
    assert found[large]["source_labels"] == {"subject": TYPIST}


def test_an_approving_messages_words_stay_hidden_from_everyone_else(any_world):
    _approve_in_words_only_the_message_holds(any_world)
    reg = any_world["reg"]
    [seen] = present(reg.db, [reg.get(any_world["bot"])], Viewer(frozenset({OTHER})))
    assert APPROVED not in json.dumps(seen) and HIDDEN in seen["body"]
    [own] = present(reg.db, [reg.get(any_world["bot"])], Viewer(frozenset({TYPIST})))
    assert APPROVED in own["body"]


def _revisions_reading_every_text(store, evidence_ids) -> dict[str, dict]:
    """``Store.revisions`` as it was before HAI-16096, with its own queries.

    It shares no query with the current one, so a row or a field that the current
    query loses shows up as a different answer.
    """
    wanted = sorted({e for e in evidence_ids if e})
    if not wanted:
        return {}
    marks = ", ".join("?" for _ in wanted)
    out = {
        eid: {
            "source_system": system,
            "source_type": kind,
            "source_id": source_id,
            "source_labels": wording._labels(labels),
            "original_text": text or "",
            "corpus_id": corpus,
            "human_author": None,
        }
        for eid, system, kind, source_id, labels, text, corpus in store.db.execute(
            "SELECT evidence_id, source_system, source_type, source_id, source_labels, "
            "original_text, corpus_id FROM registry_source_revisions "
            f"WHERE evidence_id IN ({marks})",
            wanted,
        )
    }
    for eid, kind, normalized, original in store.db.execute(
        "SELECT evidence_id, actor_kind, normalized_identity, original_identity "
        "FROM registry_attributions WHERE role IN ('decision_author', 'source_account') "
        f"AND evidence_id IN ({marks})",
        wanted,
    ):
        if kind == "human" and eid in out and out[eid]["human_author"] is None:
            out[eid]["human_author"] = wording.identity(normalized or original)
    return out


def test_decision_tools_answer_the_same_as_when_every_text_was_read(any_world, monkeypatch):
    _approve_in_words_only_the_message_holds(any_world)
    reg = any_world["reg"]
    _, client = _client(reg)
    ids = [any_world["hand"], any_world["bot"], any_world["spare"]]

    def answers() -> list[dict]:
        reg.clock.now = Clock.now + 10_000
        out, most_pages = [], 0
        for tok in (_token(OTHER), _token(TYPIST)):
            out.append(_tool(client, tok, "get_live_decisions", {"ids": ids}))
            out.append(_tool(client, tok, "get_live_decisions", {"query": "release"}))
            args = {"query": "release cycle", "limit": 1, "detail": "full"}
            pages = 0
            while pages < 10:
                pages += 1
                out.append(_tool(client, tok, "search_decisions", args))
                cursor = out[-1]["structuredContent"].get("next_cursor")
                if not cursor:
                    break
                args = {**args, "cursor": cursor}
            most_pages = max(most_pages, pages)
        assert most_pages > 1
        assert not any(answer["isError"] for answer in out)
        return out

    now = answers()
    monkeypatch.setattr(wording.Store, "revisions", _revisions_reading_every_text)
    assert now == answers()


@pytest.mark.parametrize("save", ["statement", "late clock"])
def test_an_edit_of_equal_bytes_is_hidden_at_once(any_world, save):
    """HAI-16775: "ab" and "\u00e9" both take two bytes, so a check of byte sizes misses the edit."""
    reg, spare, bot = any_world["reg"], any_world["spare"], any_world["bot"]
    if reg.db.mysql:
        pytest.skip("LENGTH counts bytes on MySQL, so it never saw this")
    other = Viewer(frozenset({OTHER}))
    old = "copper ab kettle schedule runs every tuesday night"
    new = old.replace("ab", "\u00e9")
    assert len(old.encode()) == len(new.encode()) and len(old) != len(new)
    _hand_body(reg, spare, old)
    reg.db.execute("UPDATE registry_decisions SET body = ? WHERE id = ?", (f"Note: {new}.", bot))
    # Another private row is the newest, so the edited row's own time does not show.
    reg.db.execute(
        "UPDATE registry_decisions SET updated_at = updated_at + 1000 WHERE id = ?",
        (any_world["hand"],),
    )
    before = hand_index(reg.db, other)
    assert _run(old) in before and _run(new) not in before
    newest_sql = f"SELECT MAX(updated_at) FROM registry_decisions WHERE {wording._HAND_ROWS}"
    newest = reg.db.execute(newest_sql)

    if save == "statement":  # updated_at stays
        reg.db.execute("UPDATE registry_decisions SET body = ? WHERE id = ?", (new, spare))
    else:  # the path of every supported save, on a server whose clock is behind
        record = reg.get(spare)
        reg.clock = lambda: record["updated_at"] - 60
        reg._write({**record, "body": new})
    assert reg.db.execute(newest_sql) == newest

    [shown] = present(reg.db, [reg.get(bot)], other)
    assert "kettle" not in shown["body"]
    after = hand_index(reg.db, other)
    assert _run(new) in after and _run(old) not in after


def test_the_postgres_stamp_moves_with_any_write_and_unpacks_no_text(any_world):
    reg, spare = any_world["reg"], any_world["spare"]
    if not reg.db.postgres:
        pytest.skip("only PostgreSQL has row versions")
    assert "LENGTH" not in wording._stamp_sql(reg.db)
    seen = {wording._stamp(reg.db)}
    for sets in (
        "body = body",
        "body = 'ab'",
        "body = '\u00e9'",
        "typed_by = ''",
        "updated_at = 1",
    ):
        reg.db.execute(f"UPDATE registry_decisions SET {sets} WHERE id = ?", (spare,))
        assert wording._stamp(reg.db) not in seen, sets
        seen.add(wording._stamp(reg.db))
    assert wording._stamp(reg.db) in seen  # and stays without one


def test_the_postgres_index_equals_a_full_read_after_each_kind_of_write(any_world):
    reg = any_world["reg"]
    hand_index(reg.db, NOBODY)
    for oid, sets in (
        (
            any_world["spare"],
            "body = 'one two three four five six seven eight nine', updated_at = 2",
        ),
        (any_world["spare"], "wording_source = 'bot_steering'"),
        (any_world["spare"], "wording_source = 'hand_typed', typed_by = 'x@example.com'"),
        (any_world["hand"], "confidence = 0.1"),
    ):
        reg.db.execute(f"UPDATE registry_decisions SET {sets} WHERE id = ?", (oid,))
        hand_index(reg.db, NOBODY)
        kept, full = wording._INDEX[reg.db], wording._full_build(reg.db)
        assert (kept.runs, kept.rows, kept.mark) == (full.runs, full.rows, full.mark), sets
    reg.db.execute("DELETE FROM registry_decisions WHERE id = ?", (any_world["spare"],))
    hand_index(reg.db, NOBODY)
    assert wording._INDEX[reg.db].runs == wording._full_build(reg.db).runs
