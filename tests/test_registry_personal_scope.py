"""HAI-16644: only a Personal decision's owner, and admins on the page, learn anything about it.

Each read path gets the same test: what a second person reads is the same with and
without somebody else's Personal decision, and asking for it by id reads as asking
for one that does not exist. Every person, repository and phrase here is synthetic.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from contextlib import ExitStack, closing, contextmanager, nullcontext
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace

import pytest

from mira.registry import Actor, access, api, migrations, questions, set_registry
from mira.registry.access import AccessContext, context_for_actor, context_for_dashboard_user
from mira.registry.busy import RegistryBusy
from mira.registry.db import RegistryDB
from mira.registry.mcp import TOOLS
from mira.registry.model import Forbidden, NotFound, RegistryError
from mira.registry.pair_comparisons import get_pair_comparisons, save_pair_comparison
from mira.registry.provenance import ProvenanceStore, SourceRevision
from mira.registry.service import Registry
from tests import registry_policy as rp
from tests import test_decision_wording as dw
from tests.server_db import BACKENDS, fresh_database

REPO, OWNER, OTHER, PERSON, AGENT = dw.REPO, dw.TYPIST, dw.OTHER, dw.PERSON, dw.AGENT
OWNERS_AGENT = Actor("agent", "agent-session-2", "model-x", owner=OWNER)
SECOND = Actor("human", OTHER)
# Words of the Personal decision. Its other words are shared with the public records,
# so that every search and ranking that could count it would.
MARK = "teal compass"
TITLE = f"Release cycle reports open with the {MARK}"


def user(name: str, *, admin: bool = False):
    # 7 is an account the test policy lets read the imported history.
    return type("U", (), {"id": 7, "username": name, "is_admin": admin})()


def mine() -> AccessContext:
    return context_for_actor(PERSON)


def theirs() -> AccessContext:
    return context_for_actor(SECOND)


def put(reg: Registry, title: str, actor: Actor = PERSON, **fields) -> dict:
    base = {
        "kind": "decision",
        "title": title,
        "body": f"{title}.",
        "repo": REPO,
        "session": "sess-1",
        "branch": "feat/cycle",
    }
    asked = {**base, **fields}
    return asyncio.run(reg.put_object(asked, actor, access=context_for_actor(actor)))["object"]


@pytest.fixture(params=BACKENDS)
def world(request, tmp_path, monkeypatch):
    """The wording tests' world, with a ticket on a map job and on a roadmap."""
    monkeypatch.setenv("REGISTRY_JWT_SECRET", dw.SECRET)

    async def snapshot(repo: str, number: int) -> dict:
        return {
            "repo": repo,
            "number": number,
            "url": f"https://github.com/{repo}/pull/{number}",
            "title": "Release cycle",
            "body": "Implements ACM-1.",
            "base_sha": "base7",
            "head_sha": "head7",
            "merge_base_sha": "mb7",
            "files": [{"filename": "src/app.py", "status": "modified"}],
            "unavailable_paths": [],
        }

    monkeypatch.setattr(questions, "default_snapshot", snapshot)

    def build(db: RegistryDB) -> dict:
        w = dw._build_world(db)
        dw._place_a_decision_on_a_job(w)
        w["reg"].concept("Release cycle", PERSON)
        return w

    readable = {**rp.manifest(), "repositories": [{"id": "R_widget", "full_name": REPO}]}
    with rp.policy(readable), ExitStack() as stack:
        stack.callback(set_registry, None)
        connection = (
            {"path": str(tmp_path / "r.db")}
            if request.param == "sqlite"
            else {"url": stack.enter_context(fresh_database(request.param))}
        )
        yield build(stack.enter_context(closing(RegistryDB(**connection))))


@pytest.fixture
def reg(world) -> Registry:
    return world["reg"]


def add_personal(w: dict, **fields) -> str:
    """A Personal decision joined to everything the public records are joined to.

    An agent wrote it, so the hand-typed wording rule hides none of it, and its
    person confirmed it, so every check that reads people's decisions would.
    """
    reg = w["reg"]
    obj = put(
        reg,
        TITLE,
        OWNERS_AGENT,
        scope="personal",
        ticket="ACM-1",
        concepts=["Release cycle"],
        anchors=[{"path": "src/app.py", "qualified_name": "run"}],
        **fields,
    )
    oid = obj["id"]
    reg.confirm(oid, PERSON, mine())
    reg.link_work("abc-1", oid, "records", PERSON, access=mine())
    for source, target in ((w["bot"], oid), (oid, w["hand"])):
        reg._add_rel(source, target, "derived_from", AGENT)
        reg._add_rel(source, target, "conflicts_with", AGENT, relation="reverses", new_clause=MARK)
    reg._record_prompt("sess-1", oid, w["hand"])
    reg._record_prompt("sess-1", w["hand"], oid)
    reg._record_answer(oid, "sess-2", "keep", PERSON)
    reg.put_evidence(
        {"decision_ids": [oid], "tested_revision": "abc", "method": MARK, "result": "pass"},
        PERSON,
        mine(),
    )
    return oid


def client_of(reg: Registry, account_ids: dict[str, int] | None = None):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from mira.registry import install

    app = FastAPI()

    @app.middleware("http")
    async def session(request: Request, call_next):
        request.state.user = user(
            request.headers.get("x-test-user", OTHER), admin="x-test-admin" in request.headers
        )
        if account_ids is not None:
            request.state.user.id = account_ids[request.state.user.username]
        return await call_next(request)

    install(app)
    return TestClient(app)


def rest(client, method: str, url: str, body: dict | None, who: str = OTHER, admin: bool = False):
    headers = {"x-test-user": who, **({"x-test-admin": "1"} if admin else {})}
    return client.request(method, url, json=body, headers=headers)


def answer(res) -> tuple:
    return res.status_code, res.headers.get("X-Total-Count"), res.json()


def steady(value) -> str:
    """An answer without the parts that differ between two identical calls."""
    text = json.dumps(value, sort_keys=True, default=str)
    return re.sub(r'"(as_of|now|generated_at|judging_token|expires_at)": [^,}]+', r'"\1": 0', text)


# ── every REST route and MCP tool ───────────────────────────────────────

_IDS = {"hand": "dec_h", "bot": "dec_b", "spare": "dec_s", "owner_words": "ev_w"}
REST_CASES = dw._rest_cases(_IDS)
READS = sorted(path for method, path in REST_CASES if method == "GET")
READ_POSTS = [("POST", "/api/registry/questions")]
BY_ID = sorted(key for key in REST_CASES if "{object_id}" in key[1])
READ_TOOLS = (
    "check_text_decisions",
    "read_text_filing_findings",
    "search_decisions",
    "get_live_decisions",
    "get_decision_chain",
    "get_pair_comparisons",
    "get_context",
    "ask_source_question",
    "explain_pr_decisions",
    "session_conflicts",
    "conflict_prompt_counts",
    "get_map_job",
    "search_map",
    "get_roadmap",
    "get_roadmap_decision_contexts",
    "get_roadmap_milestone",
    "get_work_packet",
)


@pytest.mark.parametrize("route", [("GET", p) for p in READS] + READ_POSTS, ids=lambda r: r[1])
def test_a_rest_read_is_the_same_with_and_without_a_personal_decision(world, route):
    client = client_of(world["reg"])
    calls = [(route[0], *call) for call in dw._rest_cases(world)[route]]
    if route[1] == "/api/registry/objects":
        base = "/api/registry/objects"
        calls += [
            ("GET", f"{base}?{q}", None)
            for q in (
                "q=compass",
                "scope=personal",
                f"repo={REPO}&path=src/app.py",
                "concept=Release cycle",
                "job=1",
                "on_job=true",
                "who=person",
                "limit=1&offset=3",
            )
        ]
    if route[1] == "/api/registry/work":
        calls += [("GET", f"/api/registry/work?has_decisions={v}", None) for v in ("true", "false")]
    before = [answer(rest(client, *call)) for call in calls]
    admins_only = ("/api/registry/expiry-recovery", "/api/registry/agent-rules/report")
    if route[1] not in admins_only:
        assert all(status == 200 for status, _, _ in before)
    add_personal(world)
    # One on no ticket too: the map's gaps list only what no placed ticket holds.
    put(world["reg"], TITLE, OWNERS_AGENT, scope="personal")
    after = [answer(rest(client, *call)) for call in calls]
    for call, was, now in zip(calls, before, after, strict=True):
        assert steady(now) == steady(was), call


@pytest.mark.parametrize("name", READ_TOOLS)
def test_an_mcp_read_is_the_same_with_and_without_a_personal_decision(world, name):
    client = client_of(world["reg"])
    calls = dw._tool_cases(world)[name]
    if name == "get_work_packet":
        calls = [{"roadmap": "library", "item": "dl-shelf"}]
    if name == "search_decisions":
        calls += [
            {"query": "compass"},
            {"query": "release", "limit": 1},
            {"query": "cycle", "repo": REPO, "path": "src/app.py"},
            {"query": "cycle", "tickets": ["ACM-1"]},
            {"query": "cycle", "session": "sess-1"},
        ]
    tokens = (
        dw._token(OTHER, sub=rp.READER_SUB),
        dw._token(),
        dw._token(sub=OTHER, kind="human"),
    )
    asked = [(token, args) for token in tokens for args in calls]
    before = [dw._tool(client, token, name, args) for token, args in asked]
    if name != "check_text_decisions":
        assert not any(res["isError"] for res in before[: len(calls)])
    add_personal(world)
    after = [dw._tool(client, token, name, args) for token, args in asked]
    for (_, args), was, now in zip(asked, before, after, strict=True):
        assert steady(now) == steady(was), args


@pytest.mark.parametrize("route", BY_ID, ids=lambda r: f"{r[0]} {r[1]}")
def test_a_personal_decision_asked_for_by_id_reads_as_missing(world, route):
    client = client_of(world["reg"])
    oid, absent = add_personal(world), "dec_absent"
    _, body = REST_CASES[route][0]
    # An admin's rights on the page are tested on their own; these need a person.
    asked, missing = (
        rest(client, route[0], route[1].replace("{object_id}", i), body) for i in (oid, absent)
    )
    assert asked.status_code in (403, 404)
    assert asked.text.replace(oid, absent) == missing.text


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("get_live_decisions", {"ids": ["ID"]}),
        ("get_decision_chain", {"id": "ID"}),
        ("supersede_decision", {"new_id": "BOT", "old_id": "ID"}),
        ("supersede_decision", {"new_id": "ID", "old_id": "BOT"}),
        ("retire_decision", {"id": "ID"}),
        ("link_anchor", {"id": "ID", "path": "src/other.py"}),
        ("link_work", {"work_id": "abc-1", "target_id": "ID", "type": "records"}),
        ("resolve_conflict", {"id": "ID", "choice": "keep"}),
        (
            "put_evidence",
            {"decision_ids": ["ID"], "tested_revision": "a", "method": "m", "result": "pass"},
        ),
    ],
)
def test_an_mcp_tool_given_a_personal_id_reads_as_missing(world, name, args):
    client = client_of(world["reg"])
    oid = add_personal(world)
    for token in (dw._token(OTHER), dw._token(sub=OTHER, kind="human")):
        asked, missing = (
            dw._tool(
                client,
                token,
                name,
                json.loads(json.dumps(args).replace("ID", i).replace("BOT", world["bot"])),
            )
            for i in (oid, "dec_absent")
        )
        assert json.dumps(asked).replace(oid, "dec_absent") == json.dumps(missing)


def test_every_route_and_tool_is_accounted_for():
    """A new route or tool fails here until somebody decides how it treats a Personal decision."""
    writes = {
        "put_decision",
        "complete_text_decision_check",
        "list_missing_plain_summaries",
        "set_decision_plain_summary",
        # It stores page and monitor owners only, and reads no decision.
        "set_area_owners",
        "save_pair_comparison",
        "supersede_decision",
        "retire_decision",
        "link_anchor",
        "resolve_conflict",
        "put_work",
        "link_work",
        "put_evidence",
        "place_work",
        # Reviews: ``decision_check`` and the review prompt have their own tests.
        "request_review",
        "get_review_status",
        "set_roadmap_owner",
        "move_roadmap_date",
        "edit_work_packet",
        "review_work_brief",
        "review_new_system",
        "record_user_test",
        "record_milestone_decision",
        "set_roadmap_measure",
        # They store roadmap proof and values only, and read no decision.
        "record_roadmap_proof",
        "record_roadmap_value",
    }
    known = writes | set(READ_TOOLS) | dw.AGENT_NETWORK | set(dw.DISPATCH_CASES)
    assert {t["name"] for t in TOOLS} == known


def test_a_retired_personal_decision_stays_private(world):
    client = client_of(world["reg"])
    urls = ["/api/registry/decision-counts", "/api/registry/objects?status=retired"]
    before = [answer(rest(client, "GET", u, None)) for u in urls]
    oid = add_personal(world)
    world["reg"].retire(oid, PERSON, mine())
    assert [answer(rest(client, "GET", u, None)) for u in urls] == before


def test_the_source_evidence_of_a_personal_decision_is_private(world):
    reg, client = world["reg"], client_of(world["reg"])
    oid = add_personal(world)
    ids = [
        r[0]
        for r in reg.db.execute(
            "SELECT evidence_id FROM registry_attributions WHERE object_id = ?", (oid,)
        )
    ]
    assert ids
    for evidence_id in ids:
        url = f"/api/registry/evidence/{evidence_id}"
        assert rest(client, "GET", url, None).status_code == 404
        assert rest(client, "GET", url, None, OWNER).status_code == 200


def test_evidence_that_began_in_a_personal_decision_is_not_opened_by_a_shared_link(world):
    """No writer links it today. The rule holds for one that would."""
    reg, client = world["reg"], client_of(world["reg"])
    oid = add_personal(world)
    [(evidence_id, *_)] = reg.db.execute(
        "SELECT evidence_id FROM registry_attributions WHERE object_id = ? LIMIT 1", (oid,)
    )
    store = ProvenanceStore(reg)
    began = store.revision(evidence_id)
    assert (began["source_system"], began["source_id"].partition(":")[0]) == ("registry", oid)
    quote = began["original_text"]
    store.add_decision_evidence(
        world["bot"],
        evidence_id,
        role="support",
        quote=quote,
        start=0,
        end=len(quote),
        corpus_id="",
    )
    url = f"/api/registry/evidence/{evidence_id}"
    assert rest(client, "GET", url, None).status_code == 404
    assert rest(client, "GET", url, None, OWNER).status_code == 200


@pytest.mark.parametrize("linked_by", ["quote", "attribution", "earlier id"])
def test_a_source_text_behind_a_personal_decision_is_not_opened_by_a_shared_one(world, linked_by):
    """One transcript states a shared and a Personal decision. Nobody else reads the transcript."""
    from mira.registry.attribution import Attribution

    reg, client = world["reg"], client_of(world["reg"])
    store = ProvenanceStore(reg)
    corpus = rp.CORPUS_TAG
    said, private = "Close the shop at nine.", f"Open mine with the {MARK}."
    source = SourceRevision(
        "github", "github_issue_comment", "c-1", f"{said} {private}", payload={"note": private}
    )
    evidence_id, _ = store.record_revision(source, corpus=corpus)

    def quote(object_id: str, text: str) -> None:
        start = source.original_text.index(text)
        store.add_decision_evidence(
            object_id,
            evidence_id,
            role="statement",
            quote=text,
            start=start,
            end=start + len(text),
            corpus_id=corpus[0],
        )

    shared = put(reg, said, SECOND)["id"]
    quote(shared, said)
    url, bundle = (
        f"/api/registry/evidence/{evidence_id}",
        f"/api/registry/objects/{shared}/evidence",
    )
    before = rest(client, "GET", bundle, None).json()
    assert private in rest(client, "GET", url, None).json()["original_text"]
    assert [r["evidence_id"] for r in before["revisions"]] == [evidence_id]

    oid = put(reg, "Mine", scope="personal")["id"]
    if linked_by == "quote":
        quote(oid, private)
    else:
        named = oid
        if linked_by == "earlier id":
            named = "reg_" + oid.removeprefix("dec_")
            reg.db.execute(
                "INSERT INTO registry_id_aliases (old_id, new_id, kind) VALUES (?, ?, 'decision')",
                (named, oid),
            )
        store.record_attributions(
            [Attribution("approver", evidence_id, named, 1)], corpus_id=corpus[0]
        )

    assert rest(client, "GET", url, None).status_code == 404
    after = rest(client, "GET", bundle, None).json()
    # The shared decision keeps its own quote and everything else it had.
    assert after == {**before, "revisions": []}
    assert [q["quote"] for q in after["quotes"]] == [said]
    assert rest(client, "GET", f"/api/registry/objects/{shared}", None).status_code == 200
    asked = {"question": "Why close the shop at nine?", "decision_id": shared}
    for name, args in (
        ("ask_source_question", asked),
        ("get_decision_chain", {"id": shared}),
        ("get_live_decisions", {"ids": [shared]}),
    ):
        assert MARK not in json.dumps(
            dw._tool(client, dw._token(OTHER, sub=rp.READER_SUB), name, args)
        )

    # Its owner, their agent and an admin on the page read it as before.
    for who, admin in ((OWNER, False), ("boss@example.com", True)):
        assert private in rest(client, "GET", url, None, who, admin).json()["original_text"]
        read = rest(client, "GET", bundle, None, who, admin).json()
        assert [r["evidence_id"] for r in read["revisions"]] == [evidence_id]

    def agent_of(person: str) -> Actor:
        return Actor("agent", rp.READER_SUB, "model-x", owner=person)

    assert store.source_revision(evidence_id, context_for_actor(agent_of(OWNER)))
    with pytest.raises(NotFound):
        store.source_revision(evidence_id, context_for_actor(agent_of("boss@example.com")))


def test_the_check_of_a_source_text_reads_none_of_its_shared_links(world, monkeypatch):
    """One transcript can state very many decisions, so the database answers for all of them."""
    from mira.registry.attribution import Attribution

    reg = world["reg"]
    store = ProvenanceStore(reg)
    source = SourceRevision("registry", "owner_message", "sess-1#8", "Yes to all of them.")
    evidence_id, _ = store.record_revision(source, corpus=("", ""))
    ids = [put(reg, f"Ours {n}")["id"] for n in range(5)]
    ids.append(put(reg, "Mine", scope="personal")["id"])
    store.record_attributions(
        [Attribution("approver", evidence_id, i, 1) for i in ids], corpus_id=""
    )
    rev, read = store.revision(evidence_id), []
    execute = reg.db.execute

    def spy(sql, params=()):
        rows = execute(sql, params)
        read.extend(value for row in rows for value in row)
        return rows

    monkeypatch.setattr(reg.db, "execute", spy)
    assert store._private_texts([rev], theirs()) == {evidence_id}
    assert set(read) == {evidence_id}
    assert store._private_texts([rev], mine()) == set()


def test_an_approval_of_a_shared_and_a_personal_decision_still_proves_the_shared_one(world):
    """Its receipt holds no text, so the shared decision's answer does not change."""
    from mira.registry.attribution import Attribution

    reg = world["reg"]
    store = ProvenanceStore(reg)
    evidence_id, _ = store.record_revision(
        SourceRevision("registry", "owner_message", "sess-1#9", f"Yes to both. {MARK}"),
        corpus=("", ""),
    )
    shared, oid = put(reg, "Ours")["id"], put(reg, "Mine", scope="personal")["id"]
    store.record_attributions(
        [Attribution("approver", evidence_id, i, 1) for i in (shared, oid)], corpus_id=""
    )
    facts = store.source_facts(evidence_id, theirs())
    assert facts["source_type"] == "owner_message"
    assert MARK not in json.dumps(facts)
    with pytest.raises(NotFound):
        store.source_revision(evidence_id, theirs())


def test_two_personal_records_with_no_owner_are_not_one_persons(world):
    """The Python rule and the SQL rule agree, also for a record that names no owner."""
    reg = world["reg"]
    oid = put(reg, "Mine", scope="personal")["id"]
    for owner, same in ((OWNER, True), ("", False)):
        reg.db.execute("UPDATE registry_decisions SET scope_owner = ? WHERE id = ?", (owner, oid))
        obj = {"scope": "personal", "scope_owner": owner}
        where, params = access.comparable_sql(obj)
        found = reg.db.execute(
            f"SELECT 1 FROM registry_decisions WHERE id = ? AND {where}", (oid, *params)
        )
        assert bool(found) is access.comparable(reg.get(oid), obj) is same


def test_the_decision_tool_says_who_reads_a_personal_decision():
    [tool] = [t for t in TOOLS if t["name"] == "put_decision"]
    said = tool["inputSchema"]["properties"]["scope"]["description"]
    assert "their own agents" in said and "admins signed in to the page" in said


def test_a_quote_that_approved_a_personal_change_is_private(world):
    """Its stored source is named by session, not by the decision."""
    from mira.registry.decision_evidence import SignedInSessionQuote

    reg, client = world["reg"], client_of(world["reg"])
    old, new = (put(reg, f"Reports {n}", scope="personal")["id"] for n in "ab")
    quote = SignedInSessionQuote("sess-1", OWNER, "Replace my first reports preference.")
    assert reg.supersede(new, old, PERSON, mine(), owner=quote)["applied"]
    found = {
        row[0]
        for row in reg.db.execute(
            "SELECT evidence_id FROM registry_source_revisions WHERE source_type = ?",
            ("signed_in_session_quote",),
        )
    }
    assert found
    for evidence_id in found:
        url = f"/api/registry/evidence/{evidence_id}"
        assert rest(client, "GET", url, None).status_code == 404
        assert rest(client, "GET", url, None, OWNER).status_code == 200


@pytest.mark.parametrize("personal_first", [False, True])
def test_the_same_quote_on_a_personal_change_leaves_a_shared_approval_alone(world, personal_first):
    """Each call stores its own quote, in either order."""
    from mira.registry.decision_evidence import SignedInSessionQuote

    reg, client = world["reg"], client_of(world["reg"])

    def replace(name: str, **fields) -> str:
        old, new = (put(reg, f"{name} {n}", **fields)["id"] for n in "ab")
        known = quotes()
        quote = SignedInSessionQuote("sess-1", OWNER, "Replace the older one, please.")
        assert reg.supersede(new, old, PERSON, mine(), owner=quote)["applied"]
        [added] = quotes() - known  # both records of one call share it
        return f"/api/registry/evidence/{added}"

    def quotes() -> set[str]:
        rows = reg.db.execute(
            "SELECT evidence_id FROM registry_source_revisions WHERE source_type = ?",
            ("signed_in_session_quote",),
        )
        return {row[0] for row in rows}

    if personal_first:
        private = replace("Mine", scope="personal")
        shared = replace("Shared")
    else:
        shared = replace("Shared")
        before = rest(client, "GET", shared, None)
        private = replace("Mine", scope="personal")
        assert rest(client, "GET", shared, None).text == before.text
    assert rest(client, "GET", shared, None).status_code == 200
    assert rest(client, "GET", private, None).status_code == 404
    assert rest(client, "GET", private, None, OWNER).status_code == 200


def test_a_plan_check_treats_a_cited_personal_decision_as_missing(world):
    from mira.registry import text_checks
    from mira.registry.decision_evidence import Evidence

    reg = world["reg"]
    oid = add_personal(world)
    reg.db.execute(
        "UPDATE registry_decisions SET author_kind = 'agent', authority_tier = 'agent_authored' "
        "WHERE id = ?",
        (oid,),
    )

    def check(cited: str, person: str, ctx: AccessContext) -> str:
        text = f"Open each report with a header, as {cited} requires."
        agent = Actor("agent", "worker", "model-x", owner=person)
        evidence = Evidence("sess-9", person, ())
        out = text_checks.submit(reg, {"session": "sess-9", "text": text}, agent, evidence, ctx)
        return re.sub(r"txt_\w+", "txt", json.dumps(out)).replace(cited, "ID")

    assert check(oid, OTHER, theirs()) == check("dec_absent", OTHER, theirs())
    assert check(oid, OWNER, mine()) != check("dec_absent", OWNER, mine())


def test_a_plan_check_holds_a_plan_against_its_own_authors_personal_decisions_only(world):
    reg = world["reg"]
    oid = add_personal(world)
    assert oid in {o["id"] for o in reg.text_check_candidates(OWNER, mine())}
    for ctx in (theirs(), rp.reader(), access.DENIED):
        assert oid not in {o["id"] for o in reg.text_check_candidates(OWNER, ctx)}


def test_a_finding_against_a_personal_decision_is_read_by_its_owner_only(world, monkeypatch):
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")
    from mira.registry import text_checks
    from mira.registry.decision_evidence import Evidence
    from tests import test_single_text_check as single

    reg = world["reg"]
    text = f"Open the release cycle reports with no {MARK}."
    ask = {"kind": "ticket", "ticket": "", "text_hash": sha256(text.encode()).hexdigest()}
    people = {who: Actor("agent", "worker", "model-x", owner=who) for who in (OWNER, OTHER)}

    def check(who: str) -> dict:
        args = {"session": "sess-9", "text": text, "kind": "ticket"}
        evidence, ctx = Evidence("sess-9", who, ()), context_for_actor(people[who])
        return text_checks.submit(reg, args, people[who], evidence, ctx)

    def read(who: str, **more) -> dict:
        ctx = context_for_actor(people[who])
        evidence = Evidence("sess-9", who, ())
        args = {"texts": [ask | more]}
        return text_checks.filing_findings(reg, args, people[who], evidence, ctx)

    check(OTHER)
    before = read(OTHER)
    oid = add_personal(world)
    page = check(OWNER)
    assert oid in single.shown(page)["decisions"]
    done = single.finish(
        reg,
        page,
        clashes={oid},
        actor=people[OWNER],
        evidence=Evidence("sess-9", OWNER, ()),
        access=context_for_actor(people[OWNER]),
    )
    assert oid in {hit["decision_id"] for hit in done["decision_check"]["contradictions"]}
    assert read(OWNER)["found"] == [True]
    # The other person learns nothing, also with the id of the owner's check.
    assert read(OTHER) == read(OTHER, job_id=page["id"]) == before
    assert before["found"] == [False]
    assert oid not in json.dumps(check(OTHER))


def test_a_saved_comparison_with_a_personal_decision_is_private(world):
    reg = world["reg"]
    oid = add_personal(world)
    others = replace(rp.reader(), people=frozenset({OTHER}))
    owners = replace(rp.reader(), people=frozenset({OWNER}))
    pair = {
        "first_id": oid,
        "first_revision": dw.comparison_revision(reg.get(oid)),
        "second_id": world["bot"],
        "second_revision": dw.comparison_revision(reg.get(world["bot"])),
    }
    said = {**pair, "subject_id": oid, "verdict": "narrows", "reason": "Both set the cycle."}
    save_pair_comparison(reg, said, OWNERS_AGENT, owners)
    assert "Both set" in json.dumps(get_pair_comparisons(reg, [pair], owners))
    answers = []
    for first in (pair, {**pair, "first_id": "dec_absent"}):
        try:
            answers.append(json.dumps(get_pair_comparisons(reg, [first], others)))
        except (NotFound, RegistryError) as exc:
            answers.append(str(exc))
    assert answers[0].replace(oid, "dec_absent") == answers[1]


def test_a_decision_asked_for_by_id_on_the_page_or_a_roadmap_reads_as_missing(world):
    from mira.registry.process_map_decisions import decision_jobs
    from mira.registry.roadmap_read import View

    reg = world["reg"]
    oid = add_personal(world)
    asked, missing = (decision_jobs(reg.db, [i], theirs()) for i in (oid, "dec_absent"))
    assert json.dumps(asked).replace(oid, "dec_absent") == json.dumps(missing)
    assert decision_jobs(reg.db, [oid], mine()) != asked
    view = View.__new__(View)
    view.db = reg.db
    said = f"Build what {oid} says."
    assert view.readable(said, theirs()) == "Build what [hidden] says."
    assert view.readable(said, mine()) == said


# ── who does read it ────────────────────────────────────────────────────


def test_the_owner_their_agent_and_an_admin_on_the_page_read_it(world):
    client, oid = client_of(world["reg"]), add_personal(world)
    url = f"/api/registry/objects/{oid}"
    assert rest(client, "GET", url, None, OWNER).json()["scope"] == "personal"
    assert rest(client, "GET", url, None, "boss@example.com", admin=True).status_code == 200
    for tok in (dw._token(OWNER), dw._token(sub=OWNER, kind="human")):
        chain = dw._tool(client, tok, "get_decision_chain", {"id": oid})
        assert not chain["isError"] and MARK in json.dumps(chain)
        found = dw._tool(client, tok, "search_decisions", {"query": "compass"})
        assert oid in {row["id"] for row in found["structuredContent"]["items"]}
    listed = rest(client, "GET", "/api/registry/objects?scope=personal", None, OWNER)
    assert [row["id"] for row in listed.json()] == [oid]
    assert listed.headers["X-Total-Count"] == "1"


def test_an_admins_token_reads_only_their_own():
    boss = Actor("human", "boss@example.com", "", owner="boss@example.com")
    assert context_for_actor(boss).all_personal is False
    assert context_for_dashboard_user(user("boss@example.com", admin=True)).all_personal is True
    assert context_for_dashboard_user(user(OWNER)).people == {OWNER}
    # Truthy is not enough: only a real admin flag opens everybody's.
    odd = type("U", (), {"id": 1, "username": "x", "is_admin": "no"})()
    assert context_for_dashboard_user(odd).all_personal is False


def test_the_rule_has_one_meaning_in_sql_and_in_python(world):
    reg = world["reg"]
    add_personal(world)
    put(reg, "Mine alone", SECOND, scope="personal")
    rows = reg._select()
    contexts = [
        access.DENIED,
        mine(),
        theirs(),
        AccessContext(people=frozenset({OWNER, OTHER})),
        context_for_dashboard_user(user("boss@example.com", admin=True)),
    ]
    for ctx in contexts:
        for fragment, test in (
            (access.personal_sql(ctx), lambda o, c=ctx: access.personal_visible(o, c)),
            (access.visible_sql(ctx), lambda o, c=ctx: access.visible(o, c)),
        ):
            assert {r["id"] for r in reg._select(*fragment)} == {r["id"] for r in rows if test(r)}
    for obj in rows:
        found = {r["id"] for r in reg._select(*access.comparable_sql(obj))}
        assert found == {r["id"] for r in rows if access.comparable(r, obj)}
    # A personal row with no owner is nobody's.
    assert not access.personal_visible({"scope": "personal", "scope_owner": ""}, mine())


def test_corpus_access_never_opens_a_personal_decision(world):
    """A scoped read returns people's protected records to anybody, but not Personal ones."""
    reg = world["reg"]
    oid = add_personal(world)
    reg.db.execute(
        "UPDATE registry_decisions SET corpus_id = ? WHERE id IN (?, ?)",
        (rp.CORPUS, oid, world["hand"]),
    )
    scoped = {"repo": REPO, "path": "src/app.py"}
    found = {o["id"] for o in reg.search_page(**scoped, access=theirs())[0]}
    assert world["hand"] in found and oid not in found
    assert reg.search_count(**scoped, access=theirs()) == len(found)
    context = {o["id"] for o in reg.context_for_paths(REPO, ["src/app.py"], access=theirs())}
    assert world["hand"] in context and oid not in context
    # A corpus reader is not its owner either, and the owner needs no corpus here.
    assert not reg._visible_id(oid, rp.reader())
    assert oid in {o["id"] for o in reg.search_page(**scoped, access=mine())[0]}


# ── reviews, which answer everybody ─────────────────────────────────────


def _pull_request():
    fields = {"owner": "example", "repo": "widget", "title": "Release cycle", "description": ""}
    return type("PR", (), fields)()


def test_a_review_reads_no_personal_decision(world):
    from mira.registry.prompt import registry_rule, search_approved

    reg = world["reg"]
    seen: list[str] = []

    async def judge(new: dict, existing: dict) -> dict:
        seen.append(existing["id"])
        return {"relation": "reverses", "new_clause": "a", "existing_clause": "b"}

    def review() -> str:
        reg.judge = judge
        seen.clear()
        hunks = {"src/app.py": {"text": "def run():\n    return None\n", "line": 1}}
        check = asyncio.run(
            reg.decision_check(
                repo=REPO, hunks=hunks, pr_title="Release cycle", branch="feat/cycle"
            )
        )
        reg.judge = None
        return steady(
            [
                check,
                sorted(seen),
                registry_rule(_pull_request(), ["src/app.py"]),
                search_approved(reg, REPO, {"query": "release cycle"}),
                search_approved(reg, REPO, {"query": "compass"}),
                sorted(reg.concepts_touched(title="none", paths=["src/app.py"], repo=REPO)),
            ]
        )

    before = review()
    oid = add_personal(world)
    # An open conflict from the Personal record on this branch would otherwise be named.
    reg._add_rel(oid, world["bot"], "conflicts_with", AGENT, relation="reverses")
    assert review() == before


def test_the_review_gates_reads_leave_it_out(world):
    from mira.registry.review_decisions import _DecisionReads

    reg = world["reg"]
    meta = {"owner": "example", "repo": "widget", "number": 7, "head_sha": "a" * 40}
    snapshot = type("S", (), {"meta": type("M", (), meta)()})()

    def read() -> list[str]:
        reads = _DecisionReads(reg, snapshot, changed_paths=("src/app.py",), list_people=True)
        calls = [
            ("get_context", {"concepts": ["Release cycle"]}),
            ("search_decisions", {"query": "release cycle"}),
            ("search_decisions", {"query": "compass"}),
            ("get_decision_chain", {"id": world["bot"]}),
        ]
        out = [asyncio.run(reads.execute(*call)) for call in calls]
        return [*out, str(reads.unlisted())]

    before = read()
    oid = add_personal(world)
    assert read() == before
    reads = _DecisionReads(reg, snapshot)
    chains = [asyncio.run(reads.execute("get_decision_chain", {"id": i})) for i in (oid, "dec_x")]
    assert chains[0].replace(oid, "dec_x") == chains[1]


# ── conflict checks ─────────────────────────────────────────────────────


def _found(reg: Registry, obj: dict, ctx=None) -> set[str]:
    args = (obj,) if ctx is None else (obj, ctx)
    ranked, remainder = reg.conflict_candidates(*args)
    return {c["id"] for c in ranked} | {f"left out {remainder}"}


def test_a_shared_write_is_never_checked_against_a_personal_decision(world):
    reg = world["reg"]
    fields = {"concepts": ["Release cycle"], "anchors": [{"path": "src/app.py"}]}
    shared = put(reg, "Release cycle reports open with the summary", SECOND, **fields)
    # The recheck reads as the record's corpus; a writer reads as themselves.
    contexts = (None, theirs(), reg._recheck_access(shared), mine())
    before = [_found(reg, shared, ctx) for ctx in contexts]
    oid = add_personal(world)
    assert [_found(reg, shared, ctx) for ctx in contexts] == before
    owned = put(reg, "Release cycle reports open with the summary", PERSON, **fields)
    assert oid not in _found(reg, owned, mine())


def test_a_personal_write_is_checked_against_shared_and_its_owners_decisions(world):
    reg = world["reg"]
    first = add_personal(world)
    second = put(reg, "Release cycle reports open with the date", OWNERS_AGENT, scope="personal")
    foreign = put(reg, "Release cycle reports open with the date", SECOND, scope="personal")
    for ctx in (mine(), reg._recheck_access(second)):
        assert {first, world["hand"]} <= _found(reg, second, ctx)
        assert foreign["id"] not in _found(reg, second, ctx)


def test_a_shared_decision_never_shows_a_conflict_with_a_personal_one(world):
    reg = world["reg"]
    bot = put(reg, "Weekly digest", AGENT, session="sess-7", branch="feat/digest")
    oid = add_personal(world)
    reg._add_rel(bot["id"], oid, "conflicts_with", AGENT, relation="reverses")
    reg._set_conflict_check(bot["id"], "done")
    for ctx in (theirs(), mine()):
        assert reg.unresolved(reg.get(bot["id"]), ctx) == []
    assert reg.unresolved(reg.get(bot["id"])) == []
    reg.on_pull_request(REPO, "feat/digest", action="closed", merged=True)
    # ``merged_with_conflict`` would tell every reader that something contradicts it.
    assert reg.get(bot["id"])["realization"] == "merged"


def test_answering_a_shared_conflict_says_nothing_of_a_personal_one(world, monkeypatch):
    """The other side of an open conflict can become Personal after it was found."""
    # An unscreened conflict stops work only with the checks on, which is the default.
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")
    reg = world["reg"]
    first = put(reg, "Weekly digest", AGENT, session="sess-7")["id"]
    rival = put(reg, "Daily digest", session="sess-8")["id"]
    reg._add_rel(first, rival, "conflicts_with", AGENT, relation="reverses")
    reg._set_conflict_check(first, "done")
    boss = Actor("human", "boss@example.com")
    for ctx in (theirs(), mine()):
        assert reg.session_conflicts("sess-7", ctx)["unresolved"]
    counted = reg.decision_counts(mine())["open_conflicts"]
    reg.set_scope(rival, "personal", PERSON, mine())
    for ctx in (theirs(), mine()):
        assert not reg.session_conflicts("sess-7", ctx)["unresolved"]
        with pytest.raises(RegistryError, match="no open conflict to answer"):
            reg.resolve_conflict(first, "keep", boss, ctx)
    assert reg.decision_counts(mine())["open_conflicts"] == counted - 1


def test_a_merge_report_does_not_name_a_personal_decision(world):
    reg = world["reg"]
    oid = add_personal(world)
    out = reg.observe_merge(REPO, merge_sha="abc", session_ids=["sess-1"])
    assert reg.get(oid)["realization"].startswith("merged")
    assert world["bot"] in out["changed"] and oid not in out["changed"]


@pytest.mark.parametrize("by", ["session", "evidence"])
def test_a_merge_matched_only_by_a_personal_decision_reports_nothing(world, by):
    """Not by its match reason, its session's work item or its ticket's decisions either."""
    reg = world["reg"]
    ids = {"ticket": "ACM-7", "session": "only-mine"}
    asyncio.run(reg.put_work({**ids, "title": "Seven", "repo": REPO}, PERSON))
    follower = put(reg, "Seven is shared", SECOND, ticket="ACM-7", session="sess-9")["id"]
    oid = put(reg, TITLE, scope="personal", ticket="ACM-7", session="only-mine")["id"]
    report = {"merge_sha": "abc", "merged_at": 9e9}
    if by == "session":
        # The work item is in the session the job names, so it has its own match.
        reg.db.execute("UPDATE registry_work SET session = '' WHERE ticket = 'ACM-7'")
        nothing = reg.observe_merge(REPO, session_ids=["nobody"], **report)
        out = reg.observe_merge(REPO, session_ids=["only-mine"], **report)
    else:
        nothing = reg.observe_merge(REPO, head_sha="feed01", **report)
        checked = {"tested_revision": "feed01", "method": "unit", "result": "pass"}
        where = {"repo": REPO, "session": "only-mine"}
        reg.put_evidence({**checked, **where, "decision_ids": [oid]}, PERSON, mine())
        out = reg.observe_merge(REPO, head_sha="feed01", **report)
    assert out == nothing
    assert reg.get(oid)["realization"].startswith("merged")
    assert reg.get(follower)["realization"] == "stated"


@pytest.mark.parametrize("elsewhere", [True, False])
def test_a_personal_decision_is_not_judged_on_another_persons_computer(
    world, monkeypatch, elsewhere
):
    from mira.registry import service

    reg = world["reg"]
    seen: list[str] = []

    async def judge(new: dict, existing: dict) -> dict:
        seen.append(new["title"])
        return {"relation": "none", "new_clause": "", "existing_clause": ""}

    reg.judge = judge
    monkeypatch.setattr(service, "judges_on_workstation", lambda _judge: elsewhere)
    obj = put(reg, TITLE, scope="personal")
    assert (TITLE in seen) is not elsewhere
    assert obj["conflict_check"] == ("not_run" if elsewhere else "done")
    assert reg.conflict_check_reason(obj["id"]) == ("personal" if elsewhere else "")
    # An older unfinished check of a Personal decision ends the same way.
    seen.clear()
    reg._set_conflict_check(obj["id"], "pending", "queued")
    asyncio.run(reg.recheck_conflicts())
    assert (TITLE in seen) is not elsewhere
    assert reg.get(obj["id"])["conflict_check"] == ("not_run" if elsewhere else "done")
    assert reg._recheck_waiting() == 0
    if elsewhere:
        # Shared again, it is checked like any other decision.
        shared = reg.set_scope(obj["id"], "org", PERSON, mine())
        assert shared["conflict_check"] == "pending"
        assert reg.conflict_check_reason(obj["id"]) == "queued"


@pytest.mark.parametrize("elsewhere", [True, False])
def test_a_personal_check_that_skipped_its_screen_is_not_saved_as_done(
    world, monkeypatch, elsewhere
):
    from mira.registry import service

    async def judge(new: dict, existing: dict) -> dict:
        raise AssertionError("nothing to compare it with")

    reg = world["reg"]
    reg.judge = judge
    monkeypatch.setattr(service, "judges_on_workstation", lambda _judge: elsewhere)
    monkeypatch.setattr(service, "_wake_recheck", lambda: None)
    monkeypatch.setattr(service.jev, "key", lambda: "example")
    monkeypatch.setattr(service.Registry, "_lexical_conflict_candidates", lambda *_a: ([], 0, None))
    waiting = reg._recheck_waiting()
    obj = put(reg, TITLE, scope="personal")
    saved = (obj["conflict_check"], reg.conflict_check_reason(obj["id"]))
    assert saved == (("not_run", "personal") if elsewhere else ("pending", "queued"))
    assert reg._recheck_waiting() == waiting + (not elsewhere)


def test_a_partly_judged_decision_made_personal_does_not_stay_open(world, monkeypatch):
    from mira.registry import jev_records, service

    assert service._check_status(service.PRIVATE, True, 0) == ("not_run", "personal")
    reg = world["reg"]

    async def judge(new: dict, existing: dict) -> dict:
        return {"relation": "none", "new_clause": "", "existing_clause": ""}

    reg.judge = judge
    # This fixture needs the saved judgment, independent of the telemetry queue.
    monkeypatch.setattr(jev_records, "_later", lambda _reg, write: write())
    oid = put(reg, TITLE)["id"]
    judged = reg.db.execute(
        "SELECT COUNT(*) FROM registry_conflict_judgments WHERE object_id = ?", (oid,)
    )
    assert judged[0][0]
    # One more to compare with, which the first check did not know.
    put(reg, TITLE, SECOND, concepts=["Release cycle"], anchors=[{"path": "src/app.py"}])
    monkeypatch.setattr(service, "judges_on_workstation", lambda _judge: True)
    reg.set_scope(oid, "personal", PERSON, mine())
    reg._set_conflict_check(oid, "pending", "queued")
    asyncio.run(reg.recheck_conflicts())
    assert reg.get(oid)["conflict_check"] == "not_run"
    assert reg.conflict_check_reason(oid) == "personal"


def test_a_decision_that_becomes_shared_is_checked_against_what_it_missed(world):
    reg = world["reg"]
    seen: list[set[str]] = []

    async def judge(new: dict, existing: dict) -> dict:
        seen.append({new["id"], existing["id"]})
        return {"relation": "none", "new_clause": "", "existing_clause": ""}

    reg.judge = judge
    oid = add_personal(world)
    rival = put(reg, TITLE, SECOND, concepts=["Release cycle"])["id"]
    assert {oid, rival} not in seen
    assert reg.set_scope(oid, "org", PERSON, mine())["conflict_check"] == "pending"
    assert reg.conflict_check_reason(oid) == "queued"
    asyncio.run(reg.recheck_conflicts())
    assert {oid, rival} in seen
    assert reg.get(oid)["conflict_check"] == "done"


def test_the_seat_judges_are_known_to_run_elsewhere(monkeypatch):
    from mira.registry import conflicts

    async def in_process(new: dict, existing: dict) -> dict:
        return {}

    assert not conflicts.judges_on_workstation(in_process)
    monkeypatch.setenv(conflicts._WORKER_FLAG, "1")
    assert conflicts.judges_on_workstation(conflicts.requester_judge())
    monkeypatch.delenv(conflicts._WORKER_FLAG)
    assert not conflicts.judges_on_workstation(conflicts.requester_judge())


# ── background readers ──────────────────────────────────────────────────


def test_no_background_reader_gets_a_personal_decision(world, monkeypatch):
    from mira.registry import decision_backfill, owner_corrections

    reg = world["reg"]
    monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", rp.OPERATOR)
    oid = add_personal(world)
    page = decision_backfill.list_missing(reg, rp.operator())
    assert page["items"] and oid not in {row["id"] for row in page["items"]}
    plain = {"plain_title": "Reports", "plain_summary": "How reports open."}
    with pytest.raises(NotFound):
        decision_backfill.set_plain(reg, rp.operator(), oid, plain)
    # The owner-correction pass: the later records it reads, and what it holds them against.
    chunks = reg.live_candidate_chunks(reg.get(world["bot"]))
    assert oid not in {o["id"] for chunk in chunks for o in chunk}
    policy = access.require_import(rp.operator())
    source = owner_corrections.SOURCES[0]
    reg.db.execute(
        "UPDATE registry_decisions SET corpus_id = ?, source_system = ?, source_id = id "
        "WHERE id IN (?, ?)",
        (policy.corpus_id, source, oid, world["bot"]),
    )
    passes = owner_corrections.OwnerCorrections(reg, access=rp.operator())
    paged = [i for _, ids in passes._pages(policy.corpus_id, {}) for i in ids]
    assert paged == [world["bot"]]


# ── writing one ─────────────────────────────────────────────────────────


def test_a_personal_decision_belongs_to_the_person_who_wrote_it_or_whose_agent_did(reg):
    assert put(reg, "By hand", scope="personal")["scope_owner"] == OWNER
    assert put(reg, "By agent", OWNERS_AGENT, scope="personal")["scope_owner"] == OWNER
    with pytest.raises(RegistryError, match="names nobody"):
        put(reg, "By nobody's agent", AGENT, scope="personal")
    # The owner is never the caller's to name.
    made = put(reg, "Claimed", OWNERS_AGENT, scope="personal", scope_owner=OTHER)
    assert made["scope_owner"] == OWNER
    assert put(reg, "Shared", OWNERS_AGENT, scope="org")["scope_owner"] == ""
    with pytest.raises(RegistryError, match="only a decision"):
        fields = {"ticket": "ABC-9", "title": "T", "scope": "personal"}
        asyncio.run(reg.put_work(fields, PERSON))


def test_session_evidence_does_not_supply_a_personal_owner(reg):
    from mira.registry.decision_evidence import Evidence

    fields = {
        "title": "Agent decision",
        "scope": "personal",
        "session": "sess-9",
        "branch": "feat/cycle",
    }
    with pytest.raises(RegistryError, match="names nobody"):
        asyncio.run(reg.put_object(fields, AGENT, evidence=Evidence("sess-9", OWNER, ())))


def test_a_personal_decision_adds_no_concept_that_others_would_read(reg):
    fields = {"concepts": ["Secret topic", "release CYCLE"], "scope": "personal"}
    obj = put(reg, "Private", **fields)
    assert reg.detail(obj["id"], mine())["concepts"] == ["Release cycle"]
    assert "Secret topic" not in {c["title"] for c in reg.concepts(theirs())}


def test_a_personal_decision_never_replaces_a_shared_one(world):
    reg = world["reg"]
    oid = put(reg, "My own cycle", scope="personal")["id"]
    for replace_with in (reg.supersede, reg.correct):
        with pytest.raises(RegistryError, match="is personal"):
            replace_with(oid, world["bot"], PERSON, mine())
    reg._add_rel(oid, world["bot"], "conflicts_with", AGENT, relation="reverses")
    admin = context_for_dashboard_user(user("boss@example.com", admin=True))
    boss = Actor("human", "boss@example.com")
    with pytest.raises(RegistryError, match="is personal"):
        reg.resolve_conflict(oid, "supersede", boss, admin)
    assert reg.get(world["bot"])["status"] == "recorded"
    later = put(reg, "My newer cycle", OWNERS_AGENT, scope="personal")["id"]
    assert reg.supersede(later, oid, PERSON, mine())["applied"]


def test_evidence_follows_the_decision_it_verifies(world):
    reg = world["reg"]
    oid = put(reg, "Checked", scope="personal")["id"]
    fields = {"tested_revision": "abc", "method": "unit", "result": "pass"}
    made = reg.put_evidence({**fields, "decision_ids": [oid]}, PERSON, mine())
    assert (made["scope"], made["scope_owner"]) == ("personal", OWNER)
    with pytest.raises(RegistryError, match="on its own"):
        reg.put_evidence({**fields, "decision_ids": [oid, world["bot"]]}, PERSON, mine())
    reg.set_scope(oid, "org", PERSON, mine())
    assert reg.get(made["id"])["scope"] == "org"
    reg.set_scope(oid, "personal", PERSON, mine())
    assert not reg._visible_id(made["id"], theirs())


def test_evidence_for_several_decisions_is_private_while_any_of_them_is(world):
    reg = world["reg"]
    first, second = (put(reg, f"Checked {n}")["id"] for n in "ab")
    third = put(reg, "Checked c", SECOND)["id"]
    fields = {"tested_revision": "abc", "method": "unit", "result": "pass"}

    def scope(oid: str, to: str, who=PERSON, ctx=None) -> None:
        reg.set_scope(oid, to, who, ctx or mine())

    pair = reg.put_evidence({**fields, "decision_ids": [first, second]}, PERSON, mine())["id"]
    assert reg._visible_id(pair, theirs())
    for oid in (first, second):
        scope(oid, "personal")
        assert not reg._visible_id(pair, theirs())
        assert reg._visible_id(pair, mine())
    scope(first, "org")
    assert not reg._visible_id(pair, theirs())
    scope(second, "org")
    assert reg._visible_id(pair, theirs())

    # Two people's: neither may read what the evidence says about the other's.
    both = reg.put_evidence({**fields, "decision_ids": [first, third]}, PERSON, mine())["id"]
    scope(first, "personal")
    scope(third, "personal", SECOND, theirs())
    admin = context_for_dashboard_user(user("boss@example.com", admin=True))
    assert [bool(reg._visible_id(both, c)) for c in (mine(), theirs(), admin)] == [0, 0, 1]
    scope(first, "org")
    assert [bool(reg._visible_id(both, c)) for c in (mine(), theirs())] == [0, 1]


def test_an_import_keeps_a_decision_personal(world):
    reg = world["reg"]
    item = {
        "kind": "decision",
        "source_id": "note-1",
        "source_version": 1,
        "title": "Imported",
        "body": "Imported.",
        "scope": "org",
    }
    reg.import_items("manual", [item], AGENT)
    row = reg.by_source("manual", "note-1")
    reg.db.execute(
        "UPDATE registry_decisions SET scope = 'personal', scope_owner = ? WHERE id = ?",
        (OWNER, row["id"]),
    )
    reg.import_items("manual", [{**item, "source_version": 2, "body": "Imported again."}], AGENT)
    row = reg.get(row["id"])
    assert row["body"] == "Imported again."
    assert (row["scope"], row["scope_owner"]) == ("personal", OWNER)


# ── correcting a scope ──────────────────────────────────────────────────


def test_the_owner_and_an_admin_correct_a_scope_and_nobody_else(world, monkeypatch):
    boss = ("boss@example.com", True)
    account_ids = {OWNER: 7, OTHER: 8, boss[0]: 9}
    accounts = {
        user_id: SimpleNamespace(id=user_id, username=name, is_admin=name == boss[0])
        for name, user_id in account_ids.items()
    }
    monkeypatch.setattr(
        api,
        "app_db",
        lambda: SimpleNamespace(user_for_scope=lambda uid: nullcontext(accounts.get(uid))),
    )
    reg, client = world["reg"], client_of(world["reg"], account_ids)
    oid = put(reg, "Reports open with a table", OWNERS_AGENT, session="sess-8")["id"]
    url = f"/api/registry/objects/{oid}"
    assert rest(client, "GET", url, None).json()["can_set_scope"] is False
    refused = rest(client, "POST", f"{url}/scope", {"scope": "personal"})
    assert refused.status_code == 403 and reg.get(oid)["scope"] == "repo"

    # The person whose agent recorded it.
    assert rest(client, "GET", url, None, OWNER).json()["can_set_scope"] is True
    made = rest(client, "POST", f"{url}/scope", {"scope": "personal"}, OWNER)
    assert made.status_code == 200 and made.json()["scope"] == "personal"
    assert rest(client, "GET", url, None).status_code == 404
    assert rest(client, "POST", f"{url}/scope", {"scope": "org"}).status_code == 404

    # An admin, who does not become its owner.
    assert rest(client, "POST", f"{url}/scope", {"scope": "repo"}, *boss).json()["scope"] == "repo"
    assert reg.get(oid)["scope_owner"] == ""
    rest(client, "POST", f"{url}/scope", {"scope": "personal"}, *boss)
    assert reg.get(oid)["scope_owner"] == OWNER

    # Each correction is one more version of the decision, with its scope.
    events = [v["scope"] for v in ProvenanceStore(reg).evidence_for(oid, mine())["versions"]]
    assert events == ["personal", "repo", "personal"]


def test_a_scope_is_refused_when_it_cannot_hold(world):
    reg = world["reg"]
    admin = context_for_dashboard_user(user("boss@example.com", admin=True))
    boss = Actor("human", "boss@example.com")
    with pytest.raises(RegistryError, match="names no person"):
        reg.set_scope(world["bot"], "personal", boss, admin)
    with pytest.raises(RegistryError, match="scope must be"):
        reg.set_scope(world["hand"], "team", PERSON, mine())
    with pytest.raises(RegistryError, match="needs repo"):
        reg.set_scope(put(reg, "No repository", repo="", branch="")["id"], "repo", PERSON, mine())
    with pytest.raises(Forbidden):
        reg.set_scope(world["hand"], "personal", OWNERS_AGENT, mine())
    # It ended a decision other people followed, which a Personal one may not do.
    reg.supersede(world["hand"], world["spare"], PERSON, mine())
    with pytest.raises(RegistryError, match="is personal"):
        reg.set_scope(world["hand"], "personal", PERSON, mine())
    assert reg.get(world["hand"])["scope"] == "repo"


@pytest.mark.parametrize("replace", ["supersede", "correct"])
def test_a_shared_decision_is_never_left_replaced_by_a_personal_one(world, replace):
    reg = world["reg"]
    first, second = (put(reg, f"Cycle {n}", scope="personal")["id"] for n in "ab")
    getattr(reg, replace)(second, first, PERSON, mine())
    with pytest.raises(RegistryError, match="share that one first"):
        reg.set_scope(first, "org", PERSON, mine())
    assert reg.get(first)["scope"] == "personal"
    for oid in (second, first):
        assert reg.set_scope(oid, "org", PERSON, mine())["scope"] == "org"


@contextmanager
def another_server(reg: Registry):
    """A second connection to the same database, as another server process has."""
    if not reg.db.server:
        pytest.skip("SQLite runs one write transaction at a time")
    with closing(RegistryDB(url=reg.db._url)) as db:
        db.limit_lock_waits(0.5)
        yield Registry(db)


@contextmanager
def during(monkeypatch, reg: Registry, method: str, other: Registry, action):
    """When ``reg`` first calls ``method``, run ``action`` on ``other`` in a thread.

    ``reg`` goes on only when ``action`` was refused a lock, or has finished because
    no lock stopped it. The thread has ended before the patches and ``other`` go away,
    also when ``reg`` raises.
    """
    real, execute, reached = getattr(reg, method), other.db.execute, threading.Event()

    def refused_or_not(*args, **kwargs):
        try:
            return execute(*args, **kwargs)
        except RegistryBusy:
            reached.set()
            raise

    def run() -> None:
        try:
            action()
        finally:
            reached.set()

    thread = threading.Thread(target=run)

    def call(*args, **kwargs):
        if threading.current_thread() is not thread and thread.ident is None:
            thread.start()
            assert reached.wait(30), "the other server never came to a lock"
        return real(*args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(other.db, "execute", refused_or_not)
        m.setattr(reg, method, call)
        try:
            yield
        finally:
            if thread.ident is not None:
                thread.join()
    assert thread.ident is not None


def _handed_over(reg: Registry, monkeypatch) -> tuple[list, object]:
    """The scopes at each handoff to the import worker, and the pass's own judge."""
    from mira.llm import kory
    from mira.registry import owner_corrections
    from mira.registry.import_work import ImportWorkStore
    from mira.registry.owner_corrections import OwnerCorrections

    async def ask(transport):
        return await transport({"timeout": 1, "body": {}})

    monkeypatch.setattr(kory, "KoryProvider", lambda config, *, transport, relay: transport)
    monkeypatch.setattr(
        owner_corrections, "seat_judge", lambda transport: lambda new, old: ask(transport)
    )
    sent: list = []

    def enqueue(self, *_):
        sent.append({row[0] for row in reg.db.execute("SELECT scope FROM registry_decisions")})
        raise RuntimeError("the worker has the text")

    monkeypatch.setattr(ImportWorkStore, "enqueue", enqueue)
    passes = OwnerCorrections(reg, access=rp.operator(), model="m-1")
    return sent, passes._transport_judge({"run_id": "run_x", "corpus_id": rp.CORPUS})


@pytest.mark.parametrize("which", [0, 1])
def test_a_decision_made_personal_is_not_handed_to_an_import_worker(world, monkeypatch, which):
    reg = world["reg"]
    pair = [put(reg, "Reports open in a tab"), put(reg, "Reports open in a window")]
    sent, judge = _handed_over(reg, monkeypatch)
    with pytest.raises(Exception, match="the worker has the text"):
        asyncio.run(judge(*pair))
    assert len(sent) == 1
    reg.set_scope(pair[which]["id"], "personal", PERSON, mine())
    with pytest.raises(Exception, match="became personal"):
        asyncio.run(judge(*pair))
    assert len(sent) == 1


@pytest.mark.parametrize("which", [0, 1])
def test_a_scope_change_waits_for_a_handoff_to_an_import_worker(world, monkeypatch, which):
    from mira.registry.import_work import ImportWorkStore

    reg = world["reg"]
    with another_server(reg) as other:
        pair = [put(reg, "Reports open in a tab"), put(reg, "Reports open in a window")]
        oid = pair[which]["id"]
        sent, judge = _handed_over(reg, monkeypatch)
        hide = lambda: other.set_scope(oid, "personal", PERSON, mine())  # noqa: E731
        with (
            during(monkeypatch, ImportWorkStore, "enqueue", other, hide),
            pytest.raises(Exception, match="the worker has the text"),
        ):
            asyncio.run(judge(*pair))
        assert len(sent) == 1 and "personal" not in sent[0]
        assert reg.get(oid)["scope"] == "personal"


@pytest.mark.parametrize("which", [0, 1])
@pytest.mark.parametrize("handoff", ["claim", "response"])
def test_a_scope_change_waits_while_a_worker_gets_queued_text(world, monkeypatch, which, handoff):
    from mira.auto_review import routes
    from mira.registry.import_work import ImportWorkStore
    from tests import test_owner_corrections as corrections

    reg = world["reg"]
    monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", rp.OPERATOR)
    repositories = [{"id": "R_widget", "full_name": REPO}]
    rp.install({**corrections.manifest(), "repositories": repositories})
    with another_server(reg) as other:
        pair = [put(reg, f"Reports open in a {where}")["id"] for where in ("tab", "window")]
        store, run_id = ImportWorkStore(reg), corrections._correction_run(reg)["run_id"]
        body = {"prompt": "Reports", "model": "m-1", "timeout_seconds": 10}
        store.enqueue(run_id, rp.CORPUS, body, time.time() + 100, pair)
        lease, at_claim = store._lease, []

        def leased(*args):
            at_claim.append(reg.get(pair[which])["scope"])
            return lease(*args)

        hide = lambda: other.set_scope(pair[which], "personal", PERSON, mine())  # noqa: E731
        if handoff == "claim":
            store._lease = leased
            with during(monkeypatch, store, "_lease", other, hide):
                assert store.claim()["body"]["prompt"] == "Reports"
            assert at_claim == ["repo"]
        else:
            import httpx
            from fastapi import FastAPI

            from mira.dashboard.api import register_dashboard

            response = routes._ImportResponse(store, store.claim())
            app = FastAPI()
            register_dashboard(app)
            app.add_api_route("/test-worker-response", lambda: response)

            with closing(RegistryDB(url=reg.db._url)) as reader:

                async def capture(scope, receive, send):
                    async def server_send(message):
                        if message["type"] == "http.response.body":
                            rows = await asyncio.to_thread(
                                reader.execute,
                                "SELECT scope FROM registry_decisions WHERE id = ?",
                                (pair[which],),
                            )
                            assert rows[0][0] == "repo"
                        await send(message)

                    await app(scope, receive, server_send)

                async def poll():
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=capture), base_url="http://test"
                    ) as client:
                        return await client.get("/test-worker-response")

                with during(monkeypatch, reader, "execute", other, hide):
                    reply = asyncio.run(poll())
            assert reply.json()["body"]["prompt"] == "Reports"
        assert reg.get(pair[which])["scope"] == "personal"


@pytest.mark.parametrize("replace", ["supersede", "correct", "resolve_conflict"])
def test_a_decision_shared_while_a_personal_one_replaces_it_is_not_ended(
    world, monkeypatch, replace
):
    """Another server shares the old decision right after the audience check passed."""
    reg = world["reg"]
    if not reg.db.server:
        pytest.skip("SQLite runs one write transaction at a time")
    # In both orders of the two ids, which is the order their locks are taken in.
    for _ in range(4):
        old, new = (put(reg, f"Cycle {n}", scope="personal")["id"] for n in "ab")
        if replace == "resolve_conflict":
            reg._add_rel(new, old, "conflicts_with", AGENT, relation="reverses")
        admin = context_for_dashboard_user(user("boss@example.com", admin=True))
        boss = Actor("human", "boss@example.com")
        shared: list[str] = []

        with another_server(reg) as other:

            def share(old=old, other=other, shared=shared) -> None:
                try:
                    shared.append(other.set_scope(old, "org", PERSON, mine())["scope"])
                except RegistryError as exc:
                    shared.append(str(exc))

            with during(monkeypatch, reg, "_require_same_audience", other, share):
                if replace == "resolve_conflict":
                    reg.resolve_conflict(new, "supersede", boss, admin)
                else:
                    getattr(reg, replace)(new, old, PERSON, mine())
        # It waited for the replacement, and was then refused.
        assert shared == [f"a personal decision replaced {old}; share that one first"]
        now = reg.get(old)
        assert (now["scope"], now["status"]) == ("personal", "superseded")


@pytest.mark.parametrize("replace", ["supersede", "correct", "resolve_conflict"])
def test_a_decision_shared_just_before_its_replacement_stays_in_force(world, monkeypatch, replace):
    """Another server shares it after the caller read it and before its row is locked.

    The caller has read it inside its transaction by then. The reads under the lock
    must still see the change, so MySQL may not run at its default isolation.
    """
    reg = world["reg"]
    if not reg.db.server:
        pytest.skip("SQLite runs one write transaction at a time")
    if reg.db.mysql:
        assert reg.db.execute("SELECT @@transaction_isolation") == [("READ-COMMITTED",)]
    old, new = (put(reg, f"Cycle {n}", scope="personal")["id"] for n in "ab")
    if replace == "resolve_conflict":
        reg._add_rel(new, old, "conflicts_with", AGENT, relation="reverses")
    before = {o: reg.get(o) for o in (old, new)}
    admin = context_for_dashboard_user(user("boss@example.com", admin=True))
    real, done = Registry._object_lock, []
    with closing(RegistryDB(url=reg.db._url)) as db:
        other = Registry(db)

        @contextmanager
        def lock(self, object_id):
            if self is reg and object_id == old and not done:
                done.append(other.set_scope(old, "org", PERSON, mine())["scope"])
            with real(self, object_id):
                yield

        with monkeypatch.context() as m:
            m.setattr(Registry, "_object_lock", lock)
            with pytest.raises(RegistryError):
                if replace == "resolve_conflict":
                    boss = Actor("human", "boss@example.com")
                    reg.resolve_conflict(new, "supersede", boss, admin)
                else:
                    getattr(reg, replace)(new, old, PERSON, mine())
    assert done == ["org"]
    assert (reg.get(old)["scope"], reg.get(old)["status"]) == ("org", "recorded")
    # Nothing of the refused replacement is left.
    assert reg.get(new) == before[new]
    assert not [
        r
        for r in reg.relationships(new, direction="out")
        if r["type"] in ("supersedes", "corrects") and r["status"] == "active"
    ]


@pytest.mark.parametrize("replace", ["supersede", "correct"])
@pytest.mark.parametrize("first", ["old", "new"])
def test_scope_changes_on_both_sides_of_a_replacement_take_turns(
    world, monkeypatch, replace, first
):
    """One server shares the old decision while another makes its replacement Personal again."""
    reg = world["reg"]
    with another_server(reg) as other:
        # In both orders of the two ids, which is the order their locks are taken in.
        for _ in range(4):
            old, new = (put(reg, f"Cycle {n}", scope="personal")["id"] for n in "ab")
            getattr(reg, replace)(new, old, PERSON, mine())
            reg.set_scope(new, "org", PERSON, mine())
            moves = {"old": (old, "org"), "new": (new, "personal")}
            second = moves.pop("new" if first == "old" else "old")
            refused: list[str] = []

            def move(where=second, refused=refused) -> None:
                try:
                    other.set_scope(*where, PERSON, mine())
                except RegistryError as exc:
                    refused.append(str(exc))

            # Its check has passed when it writes.
            with during(monkeypatch, reg, "_write", other, move):
                reg.set_scope(*moves[first], PERSON, mine())
            assert len(refused) == 1
            scopes = reg.get(old)["scope"], reg.get(new)["scope"]
            assert scopes == (("org", "org") if first == "old" else ("personal", "personal"))


def test_a_replacement_linked_while_a_scope_change_waits_is_seen(world, monkeypatch):
    """The link is new since the scope change read which decisions to lock."""
    reg = world["reg"]
    with another_server(reg) as other:
        old, new = (put(reg, f"Cycle {n}", scope="personal")["id"] for n in "ab")
        real, done, locked = reg._object_lock, [], []

        @contextmanager
        def lock(object_id):
            if not done:
                done.append(other.supersede(new, old, PERSON, mine())["applied"])
            locked.append(object_id)
            with real(object_id):
                yield

        monkeypatch.setattr(reg, "_object_lock", lock)
        with pytest.raises(RegistryError, match="share that one first"):
            reg.set_scope(old, "org", PERSON, mine())
        assert done == [True] and reg.get(old)["scope"] == "personal"
        # It started again, with the lock of the decision that was linked meanwhile.
        assert locked == [old, *sorted((old, new))]


@pytest.mark.parametrize("replace", ["supersede", "correct"])
def test_a_target_retired_while_the_new_lock_is_awaited_is_refused(world, monkeypatch, replace):
    """Another server retires the old decision before the new one's lock is given."""
    reg = world["reg"]
    with another_server(reg) as other:
        new, old = sorted(put(reg, f"Cycle {n}")["id"] for n in "ab")
        real, done = reg._object_lock, []

        @contextmanager
        def lock(object_id):
            if object_id == new and not done:
                done.append(other.retire(old, PERSON, mine())["status"])
            with real(object_id):
                yield

        with monkeypatch.context() as m:
            m.setattr(reg, "_object_lock", lock)
            with pytest.raises(RegistryError, match=f"{old} is already retired"):
                getattr(reg, replace)(new, old, PERSON, mine())
        assert done == ["retired"] == [reg.get(old)["status"]]
        assert not reg.relationships(new, direction="out", type=f"{replace}s")


def test_only_its_person_and_a_page_admin_retire_a_personal_decision(world):
    """To anyone else each way to retire it answers as for an id that does not exist."""
    reg = world["reg"]
    client = client_of(reg)
    one, two = (put(reg, f"{TITLE} {n}", OWNERS_AGENT, scope="personal")["id"] for n in "ab")

    def tries(oid: str, **who) -> tuple:
        batch = {"ids": [oid], "action": "retire"}
        url = f"/api/registry/objects/{oid}/retire"
        answers = [
            answer(rest(client, "POST", url, {}, **who)),
            answer(rest(client, "POST", "/api/registry/objects/batch-decision", batch, **who)),
        ]
        return json.loads(json.dumps(answers).replace(oid, "ID"))

    assert tries(one) == tries("dec_missing")
    assert tries(one)[0][0] == 404
    with pytest.raises(NotFound):
        reg.retire(one, SECOND, theirs())
    assert reg.get(one)["status"] == "recorded"
    for oid, who in ((one, {"who": OWNER}), (two, {"who": "boss@example.com", "admin": True})):
        seen = rest(client, "GET", f"/api/registry/objects/{oid}", None, **who).json()
        assert seen["can_retire"] is True
        assert tries(oid, **who)[0][0] == 200
        assert reg.get(oid)["status"] == "retired"


def test_retiring_an_override_restores_a_personal_decision_in_private(world):
    """Its person made the replaced decision Personal; the override is somebody else's."""
    reg = world["reg"]
    client = client_of(reg)
    admin = context_for_dashboard_user(user("boss@example.com", admin=True))
    old, new = put(reg, TITLE)["id"], put(reg, "Cycle b", SECOND)["id"]
    reg.supersede(new, old, Actor("human", "boss@example.com"), admin)
    reg.set_scope(old, "personal", PERSON, mine())
    paths = ("", "/chain", "/history", "/evidence")

    def reads() -> list:
        return [rest(client, "GET", f"/api/registry/objects/{new}{p}", None) for p in paths]

    before = [set(r.json()) for r in reads() if isinstance(r.json(), dict)]
    counts = reg.conflict_prompt_counts(theirs())
    done = rest(client, "POST", f"/api/registry/objects/{new}/retire", {})
    assert done.status_code == 200 and done.json()["status"] == "retired"

    for res in (done, *reads()):
        assert res.status_code == 200
        assert old not in res.text and MARK not in res.text and "via_retired" not in res.text
    assert [set(r.json()) for r in reads() if isinstance(r.json(), dict)] == before
    assert reg.conflict_prompt_counts(theirs()) == counts
    assert rest(client, "GET", f"/api/registry/objects/{old}", None).status_code == 404
    assert old not in {o["id"] for o in reg.search("teal", access=theirs())}
    restored = reg.get_visible(old, mine())
    assert (restored["status"], restored["scope_owner"]) == ("recorded", OWNER)


def test_a_restored_personal_decision_comes_back_to_its_person_only(world):
    """Both are the same person's, so nobody else can retire the override or see either."""
    reg = world["reg"]
    old, new = (put(reg, f"Cycle {n}", scope="personal")["id"] for n in "ab")
    reg.supersede(new, old, PERSON, mine())
    with pytest.raises(NotFound):
        reg.retire(new, SECOND, theirs())
    assert reg.get(old)["status"] == "superseded"
    reg.retire(new, PERSON, mine())
    assert reg.get(old)["status"] == "recorded"
    with pytest.raises(NotFound):
        reg.get_visible(old, theirs())


@pytest.mark.parametrize("elsewhere", [True, False])
def test_a_restored_personal_decision_is_not_queued_for_another_persons_computer(
    world, monkeypatch, elsewhere
):
    reg = world["reg"]
    old, new = (put(reg, f"Cycle {n}", scope="personal")["id"] for n in "ab")
    reg.supersede(new, old, PERSON, mine())
    woken = []
    monkeypatch.setattr("mira.registry.service._wake_recheck", lambda: woken.append(1))
    monkeypatch.setattr("mira.registry.service.background_judging_enabled", lambda judge: True)
    monkeypatch.setattr("mira.registry.service.judges_on_workstation", lambda judge: elsewhere)
    monkeypatch.setattr(reg, "judge", object())
    reg.retire(new, PERSON, mine())
    check = reg.get(old)["conflict_check"], reg.conflict_check_reason(old)
    assert check == (("not_run", "personal") if elsewhere else ("pending", "queued"))
    assert woken == ([] if elsewhere else [1])


@pytest.mark.parametrize("replace", ["supersede", "correct"])
def test_a_restored_decision_and_its_retired_override_cannot_be_split(world, replace):
    """The restored decision's versions would tell its readers of a hidden override."""
    reg = world["reg"]
    old, new = (put(reg, f"Cycle {n}", scope="personal")["id"] for n in "ab")
    getattr(reg, replace)(new, old, PERSON, mine())
    reg.retire(new, PERSON, mine())
    with pytest.raises(RegistryError, match="share that one first"):
        reg.set_scope(old, "org", PERSON, mine())
    for oid in (new, old):
        assert reg.set_scope(oid, "org", PERSON, mine())["scope"] == "org"
    with pytest.raises(RegistryError, match="is personal"):
        reg.set_scope(new, "personal", PERSON, mine())


def test_who_retired_an_override_does_not_change_its_audience_guard(world):
    """The link says that a retirement ended it, whatever the person is called."""
    reg = world["reg"]
    person = Actor("human", "registry-migration", owner=OWNER)
    old, new = (put(reg, f"Cycle {n}", scope="personal")["id"] for n in "ab")
    reg.supersede(new, old, PERSON, mine())
    reg.retire(new, person, context_for_actor(person))
    with pytest.raises(RegistryError, match="share that one first"):
        reg.set_scope(old, "org", PERSON, mine())


def test_a_link_that_never_took_effect_does_not_limit_a_scope_change(world):
    reg = world["reg"]
    old, new = (put(reg, f"Cycle {n}", scope="personal")["id"] for n in "ab")
    reg._add_rel(new, old, "supersedes", PERSON)
    reg._set_rel_status(new, old, "supersedes", "withdrawn", "registry-migration")
    assert reg.set_scope(old, "org", PERSON, mine())["scope"] == "org"


def test_a_replacement_linked_while_a_retire_waits_is_restored(world, monkeypatch):
    """The link is new since the retire read which decisions to lock."""
    reg = world["reg"]
    with another_server(reg) as other:
        old, new = (put(reg, f"Cycle {n}", scope="personal")["id"] for n in "ab")
        real, done, locked = reg._object_locks, [], []

        @contextmanager
        def locks(object_ids):
            if not done:
                done.append(other.supersede(new, old, PERSON, mine())["applied"])
            locked.append(set(object_ids))
            with real(object_ids):
                yield

        monkeypatch.setattr(reg, "_object_locks", locks)
        reg.retire(new, PERSON, mine())
        assert done == [True] and locked == [{new}, {old, new}]
        assert [reg.get(i)["status"] for i in (old, new)] == ["recorded", "retired"]


CHECKED = {"tested_revision": "abc", "method": "unit", "result": "pass"}


def test_evidence_written_while_its_decision_becomes_personal_is_private(world, monkeypatch):
    """Another server makes the decision Personal right after the audience check passed."""
    reg = world["reg"]
    with another_server(reg) as other:
        oid = put(reg, "Checked")["id"]
        hide = lambda: other.set_scope(oid, "personal", PERSON, mine())  # noqa: E731
        with during(monkeypatch, reg, "_write", other, hide):
            made = reg.put_evidence({**CHECKED, "decision_ids": [oid]}, PERSON, mine())
        assert reg.get(oid)["scope"] == "personal"
        now = reg.get(made["id"])
        assert (now["scope"], now["scope_owner"]) == ("personal", OWNER)
        assert not reg._visible_id(made["id"], theirs())


def test_evidence_that_waited_for_its_decision_to_become_personal(world, monkeypatch):
    """The decision was shared when asked. The audience is the one it has under its lock."""
    reg = world["reg"]
    with another_server(reg) as other:
        for who, ctx in ((PERSON, mine()), (SECOND, theirs())):
            oid = put(reg, "Checked")["id"]
            real, done = reg._object_lock, []

            @contextmanager
            def lock(object_id, oid=oid, real=real, done=done):
                if object_id == oid and not done:
                    done.append(other.set_scope(oid, "personal", PERSON, mine())["scope"])
                with real(object_id):
                    yield

            with monkeypatch.context() as m:
                m.setattr(reg, "_object_lock", lock)
                fields = {**CHECKED, "decision_ids": [oid]}
                if who is PERSON:
                    made = reg.put_evidence(fields, who, ctx)
                    assert (made["scope"], made["scope_owner"]) == ("personal", OWNER)
                else:
                    with pytest.raises(NotFound):
                        reg.put_evidence(fields, who, ctx)
                    assert not reg.relationships(oid, direction="in", type="verifies")
            assert done == ["personal"]


def test_a_personal_decision_never_says_which_pull_request_built_a_ticket(world):
    """Neither a later event on the ticket nor the repair run moves a shared one by it."""
    reg = world["reg"]
    asyncio.run(reg.put_work({"ticket": "ACM-7", "title": "Seven", "repo": REPO}, PERSON))
    shared = put(reg, "Seven is shared", SECOND, ticket="ACM-7", branch="feat/s", session="s-9")[
        "id"
    ]
    oid = put(reg, TITLE, scope="personal", ticket="ACM-7", branch="feat/mine")["id"]
    event = {"pr_url": f"https://github.com/{REPO}/pull/8", "merge_commit": "abc"}
    merge = {"action": "closed", "merged": True, "merged_at": 9e9}
    reg.on_pull_request(REPO, "feat/mine", **merge, **event)
    assert reg.get(oid)["realization"].startswith("merged")
    assert reg.ticket_pull_request("ACM-7") is None
    assert not reg.follow_ticket("ACM-7")["changes"]
    report = reg.follow_tickets(apply=True)
    assert oid not in json.dumps(report) and shared not in json.dumps(report["changes"])
    assert reg.get(shared)["realization"] == "stated"
    # A shared decision on the same pull request does say it.
    reg.set_scope(oid, "org", PERSON, mine())
    assert [c["decision_id"] for c in reg.follow_ticket("ACM-7")["changes"]] == [shared]


def test_the_owner_of_an_imported_record_is_not_guessed(world):
    """Another system's account name can equal somebody else's name here."""
    reg = world["reg"]
    row = {**reg.get(world["hand"]), "source_system": "github", "author": "pat"}
    assert reg.decision_owners(row) == frozenset()
    assert reg.decision_owners({**row, "author": OWNER}) == {OWNER}


def test_a_person_known_by_two_names_keeps_the_one_the_page_and_agents_share(world):
    reg = world["reg"]
    person = Actor("human", "user-0001", owner=OWNER)
    oid = put(reg, "Two names", person)["id"]
    assert reg.decision_owners(reg.get(oid)) == {"user-0001", OWNER}
    page = context_for_dashboard_user(user(OWNER))
    assert reg.set_scope(oid, "personal", PERSON, page)["scope_owner"] == OWNER
    admin = context_for_dashboard_user(user("boss@example.com", admin=True))
    boss = Actor("human", "boss@example.com")
    reg.set_scope(oid, "org", boss, admin)
    assert reg.set_scope(oid, "personal", boss, admin)["scope_owner"] == OWNER
    assert reg.decision_owners(reg.get(oid)) == {OWNER}


def test_the_files_page_lists_decisions_in_a_fixed_order(world, monkeypatch):
    """A database picks its own order otherwise, and a hidden row can change that."""
    reg = world["reg"]
    for n in range(6):
        put(reg, f"Same file {n}", anchors=[{"path": "src/app.py", "qualified_name": "run"}])
    execute = RegistryDB.execute

    def picks_an_order(self, sql, params=()):
        rows = execute(self, sql, params)
        return rows if "ORDER BY" in sql or "FROM registry_anchors a" not in sql else rows[::-1]

    before = reg.anchor_index(theirs())
    page = reg.anchor_page(3, 1, theirs())
    monkeypatch.setattr(RegistryDB, "execute", picks_an_order)
    assert reg.anchor_index(theirs()) == before
    assert reg.anchor_page(3, 1, theirs()) == page


# ── the migration ───────────────────────────────────────────────────────


def _run_as_written(db: RegistryDB, *statements: str) -> None:
    """Run schema changes that ``RegistryDB`` does not translate for MySQL."""
    if not db.mysql:
        for statement in statements:
            db.execute(statement)
        return
    import pymysql

    from mira.db.mysql import connect_kwargs

    with closing(pymysql.connect(**connect_kwargs(db._url))) as conn, conn.cursor() as cur:
        cur.execute("SET SESSION lock_wait_timeout = 20")
        for statement in statements:
            cur.execute(statement)


def test_the_migration_changes_no_stored_scope(world):
    """Marking older decisions Personal is a separate step that its owner previews."""
    db = world["reg"].db
    tables = [f"registry_{t}" for t in ("decisions", "work", "concepts", "evidence", "documents")]
    read = "SELECT id, scope, repo, updated_at FROM {} ORDER BY id"
    before = {t: db.execute(read.format(t)) for t in tables}
    assert {row[1] for rows in before.values() for row in rows} == {"org", "repo"}
    db.execute("DELETE FROM registry_schema_migrations WHERE version >= 51")
    _run_as_written(
        db,
        *(
            f"DROP INDEX registry_decisions_search_{name}"
            for name in ("scope", "stale")
            if not db.mysql
        ),
        *(f"ALTER TABLE {table} DROP COLUMN scope_owner" for table in tables),
        "ALTER TABLE registry_conflict_rechecks DROP COLUMN jev_candidates",
    )
    if not db.mysql:
        # As migration 046 left it: a count index that does not know the new column.
        db.execute("CREATE INDEX registry_decisions_search_scope ON registry_decisions (scope)")
    # A database that main already upgraded has these four in its ledger.
    done = migrations.applied(db)
    assert [done[n][0] for n in (47, 48, 49, 50)] == [
        "roadmap_link_time",
        "roadmap_feed",
        "search_copy",
        "roadmap_signals",
    ]
    later = [m.version for m in migrations.available() if m.version >= 51]
    assert migrations.migrate(db) == later
    if not db.mysql:
        catalog = (
            "SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() AND indexname = ?"
            if db.postgres
            else "SELECT sql FROM sqlite_master WHERE name = ?"
        )
        assert "scope_owner" in db.execute(catalog, ("registry_decisions_search_scope",))[0][0]
    assert {t: db.execute(read.format(t)) for t in tables} == before
    for table in tables:
        assert db.execute(f"SELECT COUNT(*) FROM {table} WHERE scope_owner <> ''") == [(0,)]
