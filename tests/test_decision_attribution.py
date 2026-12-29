"""put_decision labels a record as a person's or the agent's at write time.

Every session, person, and source here is synthetic.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from contextlib import ExitStack

import jwt
import pytest

from mira.registry import Actor, set_registry
from mira.registry import attribution as attr
from mira.registry.access import DENIED
from mira.registry.db import RegistryDB
from mira.registry.decision_evidence import (
    CLAIM,
    Evidence,
    canonical_sha256,
    find,
    quoted_spans,
    trusted_evidence,
)
from mira.registry.model import NotFound
from mira.registry.prompt import registry_rule
from mira.registry.provenance import ProvenanceStore, SourceRevision
from mira.registry.service import Registry
from tests import registry_policy as rp
from tests.screening_steps import LARGE
from tests.server_db import BACKENDS, fresh_database

REPO = "example/widget"
AGENT = Actor("agent", "child-session-token", "model-x")
OWNER = "owner@example.test"
CHILD = "child-0001"
PARENT = "parent-0001"
SECRET = "test-secret-of-adequate-length-123"
PICK = "Approve as built (Recommended)"
OWNER_WORDS = "Decision records are automatic: label human versus model at write time."


@pytest.fixture
def reg(tmp_path):
    registry = Registry(RegistryDB(path=str(tmp_path / "r.db")), judge=None, clock=lambda: 1e9)
    set_registry(registry)
    with rp.policy():
        yield registry
    set_registry(None)


def chain(*events: tuple[str, str, str], session: str = CHILD) -> dict:
    return {
        "session": session,
        "subject": OWNER,
        "events": [{"session": s, "event": e, "text": t} for s, e, t in events],
    }


def evidence(value: dict) -> Evidence:
    found = trusted_evidence({"_meta": {"example/decisionEvidence": value}}, {CLAIM: sha(value)})
    assert found is not None
    return found


def sha(value: dict) -> str:
    return canonical_sha256(value)


def claim(**extra) -> dict:
    fields = {
        "kind": "decision",
        "title": "Records are labelled at write time",
        "body": "Recorded for the session.",
        "repo": REPO,
        "session": CHILD,
        "branch": "feat/labels",
        "anchors": [{"path": "src/labels.py"}],
    }
    fields.update(extra)
    return fields


async def put(reg: Registry, value: dict | None, **extra) -> dict:
    ev = evidence(value) if value is not None else None
    return (await reg.put_object(claim(**extra), AGENT, evidence=ev, access=rp.reader()))["object"]


def assert_agent(obj: dict) -> None:
    # An agent's own record names nobody; its token sub stays in attribution.
    assert (obj["author_kind"], obj["authority_tier"], obj["decided_by"]) == (
        "agent",
        "agent_authored",
        "",
    )


# ── trust ───────────────────────────────────────────────────────────────


def test_metadata_is_trusted_only_when_the_token_binds_its_canonical_hash():
    value = chain((CHILD, "in-1", "Café “quoted” 🙂 text, with a non-ASCII key."))
    params = {"_meta": {"example/decisionEvidence": value}}
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert sha(value) == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert trusted_evidence(params, {CLAIM: sha(value)}) is not None
    assert trusted_evidence(params, {CLAIM: sha(value).upper()}) is not None
    assert trusted_evidence(params, {}) is None
    assert trusted_evidence(params, None) is None
    assert trusted_evidence(params, {CLAIM: "0" * 64}) is None
    assert trusted_evidence({}, {CLAIM: sha(value)}) is None
    assert trusted_evidence({"_meta": {"decisionEvidence": value}}, {CLAIM: sha(value)})
    two = {"a/decisionEvidence": value, "b/decisionEvidence": value}
    assert trusted_evidence({"_meta": two}, {CLAIM: sha(value)}) is None
    for bad in (
        {**value, "subject": ""},
        {**value, "session": 7},
        {**value, "events": "nope"},
        {**value, "events": [{"session": CHILD, "event": "", "text": "x"}]},
        {**value, "events": [3]},
        [value],
    ):
        assert trusted_evidence({"_meta": {"x/decisionEvidence": bad}}, {CLAIM: sha(bad)}) is None


def test_offsets_are_code_points_and_match_exact_text():
    assert find("🙂 Yes, start.", "Yes") == (2, 5)
    assert find("yes, start.", "Yes") is None
    assert find("Keep   it", "Keep it") is None
    assert quoted_spans('He said "keep it" and “use Eastern time”.') == [
        "keep it",
        "use Eastern time",
    ]
    assert quoted_spans("He chose 'on' and ‘off’.") == ["on", "off"]


# ── write path ──────────────────────────────────────────────────────────


async def test_explicit_session_pair_in_the_named_event_is_that_person(reg):
    value = chain((CHILD, "in-1", f"🙂 {OWNER_WORDS}"), (PARENT, "el-1", PICK))
    obj = await put(reg, value, quote=OWNER_WORDS, source=f"session:{CHILD}#in-1")
    assert (obj["author_kind"], obj["authority_tier"], obj["decided_by"], obj["author"]) == (
        "human",
        "explicit_human",
        OWNER,
        OWNER,
    )
    assert obj["status"] == "recorded"
    assert obj["source_url"] == f"session:{CHILD}#in-1:2-{2 + len(OWNER_WORDS)}"


async def test_explicit_pair_that_does_not_verify_is_agent_and_the_search_does_not_run(reg):
    value = chain((CHILD, "in-1", OWNER_WORDS), (PARENT, "el-1", PICK))
    obj = await put(
        reg,
        value,
        body=f'The owner said "{OWNER_WORDS}"',
        quote=OWNER_WORDS,
        source=f"session:{CHILD}#el-1",
    )
    assert_agent(obj)
    assert obj["source_url"] == ""


async def test_explicit_session_pair_must_match_the_named_offsets_and_record_session(reg):
    value = chain((CHILD, "in-1", f"{OWNER_WORDS} and {OWNER_WORDS}"))
    second = len(OWNER_WORDS) + len(" and ")
    locator = f"session:{CHILD}#in-1"
    obj = await put(
        reg, value, quote=OWNER_WORDS, source=f"{locator}:{second}-{second + len(OWNER_WORDS)}"
    )
    assert obj["source_url"] == f"{locator}:{second}-{second + len(OWNER_WORDS)}"
    assert_agent(await put(reg, value, quote=OWNER_WORDS, source=f"{locator}:1-5"))
    assert_agent(await put(reg, {**value, "session": PARENT}, quote=OWNER_WORDS, source=locator))
    assert_agent(await put(reg, value, body=f'"{OWNER_WORDS}"', source=locator))


async def test_quoted_span_in_a_parent_pick_is_that_person(reg):
    """A child records its coordinator's structured-question pick."""
    value = chain(
        (CHILD, "in-1", "Please record the outcome."),
        (PARENT, "el-7", PICK),
    )
    obj = await put(reg, value, body=f'The owner picked "{PICK}" for the build.')
    assert (obj["author_kind"], obj["decided_by"]) == ("human", OWNER)
    assert obj["source_url"] == f"session:{PARENT}#el-7:0-{len(PICK)}"
    assert obj["status"] == "recorded"


async def test_longest_matching_span_wins(reg):
    short = "label human versus model"
    value = chain((CHILD, "in-1", f"Note: {short} today."), (PARENT, "in-9", OWNER_WORDS))
    body = f'Short "{short}". Full "{OWNER_WORDS}".'
    obj = await put(reg, value, body=body)
    assert obj["source_url"] == f"session:{PARENT}#in-9:0-{len(OWNER_WORDS)}"


async def test_spans_are_read_from_title_summary_body_and_rationale(reg):
    value = chain((PARENT, "in-2", OWNER_WORDS))
    for field in ("title", "summary", "rationale"):
        obj = await put(reg, value, **{field: f'"{OWNER_WORDS}"'})
        assert obj["author_kind"] == "human", field
    lone = await put(reg, value, quote=OWNER_WORDS)
    assert lone["author_kind"] == "human"


@pytest.mark.parametrize("quote", ["yes", "main", "qualified_identifier_name", "yes — !"])
async def test_short_automatic_quote_stays_agent(reg, quote):
    value = chain((CHILD, "turn", f"The person said {quote}."))
    assert_agent(await put(reg, value, body=f'The person said "{quote}".'))


async def test_three_word_verbatim_quote_counts_and_short_explicit_pair_can_verify(reg):
    value = chain((CHILD, "turn", "Yes, use this option."))
    automatic = await put(reg, value, body='The person said "use this option".')
    explicit = await put(reg, value, quote="Yes", source=f"session:{CHILD}#turn")
    assert automatic["author_kind"] == explicit["author_kind"] == "human"


async def test_question_card_answer_with_a_colon_event_id_verifies_one_word(reg):
    """A question-card answer's event id contains colons; its source still parses."""
    card = "question:card-7:answer"
    value = chain((CHILD, "in-1", "Please choose."), (PARENT, card, "Yes"))
    obj = await put(reg, value, quote="Yes", source=f"session:{PARENT}#{card}")
    assert (obj["author_kind"], obj["decided_by"]) == ("human", OWNER)
    assert obj["source_url"] == f"session:{PARENT}#{card}:0-3"
    with_offsets = await put(reg, value, quote="Yes", source=f"session:{PARENT}#{card}:0-3")
    assert with_offsets["source_url"] == f"session:{PARENT}#{card}:0-3"
    assert_agent(await put(reg, value, quote="No", source=f"session:{PARENT}#{card}"))
    assert_agent(await put(reg, value, quote="Yes", source=f"session:{PARENT}#{card}:1-3"))
    assert_agent(await put(reg, value, quote="Yes", source=f"session:{CHILD}#{card}"))
    assert_agent(await put(reg, value, quote="Yes", source=f"session:other-0001#{card}"))
    assert_agent(await put(reg, value, quote="Yes", source=f"session:{PARENT}#"))
    assert_agent(await put(reg, value, quote="Yes", source=f"session:{PARENT}"))


async def test_event_id_that_looks_like_offsets_is_named_exactly(reg):
    value = chain((CHILD, "card:2-5", "Okay, ship it"))
    obj = await put(reg, value, quote="Okay", source=f"session:{CHILD}#card:2-5")
    assert obj["source_url"] == f"session:{CHILD}#card:2-5:0-4"
    both = chain((CHILD, "card", "Go: no"), (CHILD, "card:2-5", "Okay, ship it"))
    offsets = await put(reg, both, quote="no", source=f"session:{CHILD}#card:4-6")
    assert offsets["source_url"] == f"session:{CHILD}#card:4-6"
    assert_agent(await put(reg, both, quote="Go", source=f"session:{CHILD}#card:2-5"))


async def test_chain_with_no_match_is_agent(reg):
    value = chain((CHILD, "in-1", "Something else entirely was said here."))
    assert_agent(await put(reg, value, body=f'"{OWNER_WORDS}"'))


async def test_missing_or_unbound_chain_is_agent_and_never_raises(reg):
    assert_agent(await put(reg, None, body=f'"{OWNER_WORDS}"'))
    other = chain((CHILD, "in-1", OWNER_WORDS), session="another-session")
    assert_agent(await put(reg, other, body=f'"{OWNER_WORDS}"'))
    assert_agent(await put(reg, None, quote=OWNER_WORDS, source=f"session:{CHILD}#in-1"))
    assert_agent(await put(reg, None, quote=OWNER_WORDS, source="not a source"))


async def test_words_outside_forwarded_person_events_do_not_match(reg):
    """Assistant text, tool output, and a spawn brief are never forwarded as person events."""
    value = chain((CHILD, "in-1", "Go ahead."))
    obj = await put(reg, value, body=f'The assistant wrote "{OWNER_WORDS}"')
    assert_agent(obj)


async def test_a_human_token_keeps_its_own_label(reg):
    obj = (await reg.put_object(claim(), Actor("human", "person@example.test")))["object"]
    assert (obj["author_kind"], obj["decided_by"]) == ("human", "person@example.test")


# ── source-store pairs ──────────────────────────────────────────────────


def _linear(reg: Registry, url: str, text: str, *, app: bool = False) -> None:
    rev = SourceRevision("linear", "linear_comment", url.rsplit("#", 1)[-1], text, source_url=url)
    store = ProvenanceStore(reg)
    eid, _ = store.record_revision(rev, corpus=rp.CORPUS_TAG)
    node = {"user": {"id": "u-1", "email": "writer@example.test", "app": app}}
    found = attr.markers(text)
    attrs = attr.linear_actor(eid, node, user_key="user") + attr.from_markers(eid, found)
    author = attr.author_from_account(attrs[0], found)
    store.record_attributions([*attrs, *([author] if author else [])], corpus_id=rp.CORPUS)


async def test_linear_comment_a_person_typed_is_that_person(reg):
    url = "https://linear.example.test/issue/EX-1#comment-1"
    _linear(reg, url, f"I typed this. {OWNER_WORDS}")
    obj = await put(reg, None, quote=OWNER_WORDS, source=url)
    assert (obj["author_kind"], obj["decided_by"], obj["source_url"]) == (
        "human",
        "writer@example.test",
        url,
    )


async def test_linear_bot_note_or_bot_account_is_agent(reg):
    noted = "https://linear.example.test/issue/EX-2#comment-2"
    _linear(reg, noted, f"\U0001f916 Bot note: summary\n{OWNER_WORDS}")
    assert_agent(await put(reg, None, quote=OWNER_WORDS, source=noted))
    app = "https://linear.example.test/issue/EX-3#comment-3"
    _linear(reg, app, OWNER_WORDS, app=True)
    assert_agent(await put(reg, None, quote=OWNER_WORDS, source=app))


async def test_source_pair_needs_the_quote_and_a_readable_corpus(reg):
    url = "https://linear.example.test/issue/EX-4#comment-4"
    _linear(reg, url, "Different words were typed here by a person.")
    assert_agent(await put(reg, None, quote=OWNER_WORDS, source=url))
    _linear(reg, url + "x", OWNER_WORDS)
    fields = claim(quote=OWNER_WORDS, source=url + "x")
    hidden = (await reg.put_object(fields, AGENT, access=None))["object"]
    assert_agent(hidden)


# ── readers ─────────────────────────────────────────────────────────────


async def test_a_human_record_reaches_context_review_and_conflict_candidates(reg):
    value = chain((PARENT, "in-2", OWNER_WORDS))
    human = await put(reg, value, body=f'"{OWNER_WORDS}"')
    assert (human["status"], human["author_kind"]) == ("recorded", "human")

    ctx = reg.context_for_paths(REPO, ["src/labels.py"])
    assert human["id"] in {o["id"] for o in ctx}

    class PR:
        owner, repo = REPO.split("/")

    block = registry_rule(PR, ["src/labels.py"])
    assert block is not None and human["id"] in block["content"]
    assert "said by a person" in block["content"]

    later = (await reg.put_object(claim(title="Later"), AGENT))["object"]
    candidates, _ = reg.conflict_candidates(later)
    assert human["id"] in {c["id"] for c in candidates}
    review = reg._review_candidates(REPO, {"src/labels.py": {"text": "x", "line": 1}})
    assert human["id"] in {c["id"] for c in review}

    reg.retire(human["id"], Actor("human", "someone@example.test"), access=rp.page_admin())
    assert human["id"] not in {o["id"] for o in reg.context_for_paths(REPO, ["src/labels.py"])}


def test_verified_human_corpus_proposal_is_visible_only_to_scoped_readers(reg):
    actor = Actor("agent", "linear-import")
    rows = {}
    for kind in ("human", "agent"):
        [result] = reg.import_items(
            "linear",
            [
                {
                    "source_id": kind,
                    "source_version": 1,
                    "kind": "decision",
                    "title": f"Scoped corpus {kind} decision",
                    "repo": REPO,
                    "source_author": {"kind": kind, "identity": OWNER},
                }
            ],
            actor,
            status="recorded",
            corpus=rp.CORPUS_TAG,
        )
        rows[kind] = result["object_id"]
        reg.link_anchor(rows[kind], {"path": "src/labels.py"}, actor, access=rp.reader())

    path = "src/labels.py"
    assert {obj["id"] for obj in reg.context_for_paths(REPO, [path])} == {rows["human"]}
    assert {obj["id"] for obj in reg.search("", repo=REPO, path=path)} == {rows["human"]}
    assert reg.search("Scoped corpus") == []
    assert {
        obj["id"] for obj in reg._review_candidates(REPO, {path: {"text": "x", "line": 1}})
    } == {rows["human"]}


async def test_an_agent_records_contradiction_is_an_informational_hit(reg):
    from types import SimpleNamespace

    from mira.registry import review_gate

    proposed = await put(reg, None, body="Keep the existing option.")
    assert (proposed["status"], proposed["author_kind"]) == ("recorded", "agent")

    async def judge(_statement, candidate):
        return {
            "relation": "reverses",
            "screening": LARGE,
            "new_clause": "Remove the option.",
            "existing_clause": candidate["body"],
        }

    reg.judge = judge
    owner, repo = REPO.split("/")
    pr = SimpleNamespace(owner=owner, repo=repo)
    engine = SimpleNamespace()
    diff = (
        "diff --git a/src/labels.py b/src/labels.py\n"
        "--- a/src/labels.py\n+++ b/src/labels.py\n"
        "@@ -1 +1 @@\n-keep_option = True\n+keep_option = False\n"
    )
    await review_gate.attach(engine, pr, [], [], diff, "Remove the option", "")
    assert [hit["approved_id"] for hit in engine._registry_decision_check["hits"]] == [
        proposed["id"]
    ]
    assert await review_gate.finish(engine, []) == []


def test_deprecated_approve_and_reject_endpoints_do_not_change_a_record(reg):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from mira.registry import install

    app = FastAPI()

    @app.middleware("http")
    async def user(request: Request, call_next):
        request.state.user = type("U", (), {"username": "admin", "is_admin": True})()
        return await call_next(request)

    install(app)
    client = TestClient(app)
    obj = asyncio.run(reg.put_object(claim(), AGENT))["object"]
    for action, body in (("approve", None), ("reject", {"reason": "no"})):
        res = client.post(f"/api/registry/objects/{obj['id']}/{action}", json=body or {})
        assert res.status_code == 200, res.text
        assert res.json()["status"] == "recorded"
    assert reg.get(obj["id"])["status"] == "recorded"


# ── MCP ─────────────────────────────────────────────────────────────────


def test_mcp_put_decision_trusts_only_token_bound_metadata(reg, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from mira.registry import install

    monkeypatch.setenv("REGISTRY_JWT_SECRET", SECRET)
    app = FastAPI()
    install(app)
    client = TestClient(app)
    value = chain((PARENT, "el-7", PICK))

    def call(claims: dict, meta: dict | None) -> dict:
        base = {"kind": "agent", "sub": AGENT.sub, "model": "model-x", "exp": time.time() + 600}
        tok = jwt.encode({**base, **claims}, SECRET, algorithm="HS256")
        params: dict = {
            "name": "put_decision",
            "arguments": claim(body=f'Owner picked "{PICK}"', author_kind="human"),
        }
        if meta is not None:
            params["_meta"] = meta
        res = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
            headers={"Authorization": f"Bearer {tok}"},
        ).json()["result"]
        assert res["isError"] is False
        return res["structuredContent"]["object"]

    meta = {"example/decisionEvidence": value}
    assert call({CLAIM: sha(value)}, meta)["author_kind"] == "human"
    assert call({}, meta)["author_kind"] == "agent"
    assert call({CLAIM: sha(value)}, None)["author_kind"] == "agent"
    tampered = {"example/decisionEvidence": {**value, "subject": "x@example.test"}}
    assert call({CLAIM: sha(value)}, tampered)["author_kind"] == "agent"


# ── imports ─────────────────────────────────────────────────────────────


def test_an_imported_claim_takes_the_author_its_source_states(reg):
    importer = Actor("agent", "linear-import", "importer")
    item = {
        "source_id": "ex-claim-1",
        "source_version": 1,
        "kind": "decision",
        "title": "Imported claim",
        "body": "We decided to ship weekly.",
        "repo": REPO,
        "source_author": {"kind": "human", "identity": "writer@example.test"},
    }
    [row] = reg.import_items("linear", [item], importer)
    obj = reg.by_source("linear", "ex-claim-1")
    assert (obj["author_kind"], obj["author"], obj["authority_tier"]) == (
        "human",
        "writer@example.test",
        "explicit_human",
    ), row
    agent_item = {
        **item,
        "source_version": 2,
        "source_author": {"kind": "agent", "identity": ""},
    }
    reg.import_items("linear", [agent_item], importer)
    obj = reg.by_source("linear", "ex-claim-1")
    assert (obj["author_kind"], obj["authority_tier"]) == ("agent", "agent_authored")


# ── retried writes (HAI-15663) ─────────────────────────────────────────
SOURCE = f"session:{CHILD}#in-1"


async def _put(reg: Registry, actor: Actor = AGENT, **extra) -> dict:
    fields = claim(quote=OWNER_WORDS, source=SOURCE, **extra)
    return await reg.put_object(fields, actor, access=rp.reader())


def _count(reg: Registry) -> int:
    return reg.db.execute("SELECT COUNT(*) FROM registry_decisions")[0][0]


async def test_a_retried_write_returns_the_first_record(reg):
    first = await _put(reg)
    again = await _put(reg)
    assert again["object"]["id"] == first["object"]["id"]
    assert again["existing"] is True and "existing" not in first
    assert again["conflict_check"] == first["object"]["conflict_check"]
    assert _count(reg) == 1


@pytest.mark.parametrize("backend", BACKENDS)
async def test_concurrent_retries_store_one_record(backend, tmp_path):
    with ExitStack() as stack:
        connection = (
            {"path": str(tmp_path / "registry.db")}
            if backend == "sqlite"
            else {"url": stack.enter_context(fresh_database(backend))}
        )
        stack.enter_context(rp.policy())
        first = Registry(RegistryDB(**connection))
        stack.callback(first.db.close)
        other = Registry(RegistryDB(**connection))
        stack.callback(other.db.close)
        results = await asyncio.gather(_put(first), _put(other), _put(first), _put(other))
        assert len({r["object"]["id"] for r in results}) == 1
        assert _count(first) == 1


async def test_a_retry_must_still_be_visible_to_the_writer(reg):
    first = await _put(reg)
    object_id = first["object"]["id"]
    reg.db.execute(
        "UPDATE registry_decisions SET corpus_id = ? WHERE id = ?", (rp.CORPUS, object_id)
    )
    with pytest.raises(NotFound):
        await reg.put_object(claim(quote=OWNER_WORDS, source=SOURCE), AGENT, access=DENIED)
    retry = await _put(reg)
    assert retry["existing"] and retry["object"]["id"] == object_id
    assert _count(reg) == 1


async def test_spoofed_session_and_source_cannot_replay_another_writers_record(reg):
    first = await _put(reg)
    other_actor = Actor("agent", "another-token")
    other = await _put(reg, other_actor)
    other_destination = await _put(reg, repo="example/other")
    assert len({result["object"]["id"] for result in (first, other, other_destination)}) == 3
    assert "existing" not in other and "existing" not in other_destination
    for actor, result in ((AGENT, first), (other_actor, other)):
        rows = reg.db.execute(
            "SELECT original_identity FROM registry_attributions "
            "WHERE object_id = ? AND role = 'decision_author'",
            (result["object"]["id"],),
        )
        assert rows == [(actor.sub,)]


async def test_a_different_quote_source_or_session_is_a_new_write(reg):
    base = await _put(reg)
    other_quote = await reg.put_object(
        claim(quote="A different quote entirely.", source=SOURCE), AGENT, access=rp.reader()
    )
    other_source = await reg.put_object(
        claim(quote=OWNER_WORDS, source=f"session:{CHILD}#in-2"), AGENT, access=rp.reader()
    )
    other_session = await _put(reg, session="child-0002")
    ids = {r["object"]["id"] for r in (base, other_quote, other_source, other_session)}
    assert len(ids) == 4


async def test_distinct_and_corrected_decisions_can_reuse_a_quote(reg):
    ev = evidence(chain((CHILD, "in-1", OWNER_WORDS)))

    async def record(**changes):
        return await reg.put_object(
            claim(quote=OWNER_WORDS, source=SOURCE, **changes),
            AGENT,
            evidence=ev,
            access=rp.reader(),
        )

    first = await record()
    distinct = await record(title="Record rejected alternatives")
    correction = {"body": "Record the decision after its scope is confirmed."}
    corrected = await record(**correction)
    assert len({r["object"]["id"] for r in (first, distinct, corrected)}) == 3
    assert all("existing" not in r for r in (first, distinct, corrected))
    assert distinct["object"]["title"] == "Record rejected alternatives"
    assert corrected["object"]["body"] == correction["body"]
    assert all(r["object"]["author_kind"] == "human" for r in (first, distinct, corrected))
    retry = await record(**correction)
    assert retry["existing"] and retry["object"]["id"] == corrected["object"]["id"]
    assert _count(reg) == 3


async def test_a_write_without_a_quote_is_never_deduplicated(reg):
    fields = claim()
    first = await reg.put_object(fields, AGENT, access=rp.reader())
    second = await reg.put_object(claim(), AGENT, access=rp.reader())
    assert first["object"]["id"] != second["object"]["id"]
    assert _count(reg) == 2


def test_the_write_key_migration_is_packaged():
    from mira.registry.migrations import available

    assert any(m.name == "write_keys" for m in available())
