"""A Kory Code session changes records on the owner's own words (HAI-15314).

The gateway matches a quote of at least three words in the owner's message and
calls supersede_decision, retire_decision, resolve_conflict, link_work or
link_anchor with a person token for the owner that binds that message by hash. Kory Source checks
the binding, stores the message word for word as the approval, and names the
owner as approver. Without a verified message the change is refused. A token
without the evidence claim (a Kory chat confirmation) is unchanged.

Every session, person, and repository here is synthetic.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import jwt
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from mira.registry import Actor, get_registry, install, set_registry
from mira.registry.db import RegistryDB
from mira.registry.decision_evidence import CLAIM, canonical_sha256
from mira.registry.mcp import _tool_evidence, handle_message
from mira.registry.model import Forbidden
from mira.registry.provenance import ProvenanceStore
from mira.registry.readable_words import Reader
from mira.registry.service import Registry
from mira.registry.wording import HAND_TYPED, PROMPT_ANSWER, present, viewer_for_actor
from tests import registry_policy as rp

REPO = "example/widget"
OWNER = "owner@example.test"
# Gateway person tokens carry a user id as sub and the owner's email as owner.
OWNER_ACTOR = Actor("human", "user-0001", owner=OWNER)
AUTHOR = Actor("human", "author@example.test")
AGENT = Actor("agent", "writer", "model-x")
SESSION = "child-0001"
WORDS = "Please mark the old retry decision obsolete and use the new one."


@pytest.fixture
def reg(tmp_path):
    registry = Registry(RegistryDB(path=str(tmp_path / "r.db")), judge=None, clock=lambda: 1e9)
    set_registry(registry)
    with rp.policy():
        yield registry
    set_registry(None)


def chain(text: str = WORDS, subject: str = OWNER) -> dict:
    return {
        "session": SESSION,
        "subject": subject,
        "events": [{"session": SESSION, "event": "in-7", "text": text}],
    }


async def call(name: str, args: dict, *, value=None, claim=None, actor=OWNER_ACTOR) -> dict:
    params: dict = {"name": name, "arguments": args}
    if value is not None:
        params["_meta"] = {"example/decisionEvidence": value}
    claims = {} if claim is None else {CLAIM: claim}
    reply = await handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}, actor, claims
    )
    return reply["result"]


async def owner_call(name: str, args: dict, value: dict | None = None) -> dict:
    value = value or chain()
    result = await call(name, args, value=value, claim=canonical_sha256(value))
    assert result["isError"] is False, result
    return result["structuredContent"]


async def replace_call(args: dict, value: dict | None = None, actor=OWNER_ACTOR) -> dict:
    """A replacement in another author's area, confirmed on the owner's same words."""
    value = value or chain()
    bound = {"value": value, "claim": canonical_sha256(value), "actor": actor}
    reply = (await call("supersede_decision", args, **bound))["structuredContent"]
    assert reply["challenge"] == "compare" and owner_messages(get_registry()) == 0
    while reply.get("pending_work"):
        answers = []
        for item in reply["pending_work"]:
            shown = json.loads(item["prompt"].rsplit("\n\n", 1)[1])["decisions"]
            text = json.dumps({i: {"relation": "none"} for i in shown})
            answers.append({"work_id": item["work_id"], "text": text})
        check = {"job_id": reply["id"], "answers": answers}
        reply = (await call("complete_text_decision_check", check, actor=actor))[
            "structuredContent"
        ]
    assert reply["challenge"] == "ask_person"
    answer = {"id": reply["id"], "choice": "supersede"}
    result = await call("resolve_conflict", answer, **bound)
    assert result["isError"] is False, result
    return result["structuredContent"]


async def decision(reg: Registry, title: str, branch: str, actor: Actor = AUTHOR) -> str:
    out = await reg.put_object(
        {"kind": "decision", "title": title, "repo": REPO, "session": "s", "branch": branch},
        actor,
    )
    return out["object"]["id"]


def current_version(reg: Registry, oid: str) -> tuple[str, list[str]]:
    [(status, ev)] = reg.db.execute(
        "SELECT v.approval_status, v.approval_evidence FROM registry_decision_versions v "
        "JOIN registry_decisions o ON o.id = v.object_id AND o.decision_revision = v.revision "
        "WHERE v.object_id = ?",
        (oid,),
    )
    return status, json.loads(ev)


def assert_owner_words(reg: Registry, eid: str, object_id: str) -> None:
    rev = ProvenanceStore(reg).revision(eid)
    assert rev is not None
    assert (rev["source_type"], rev["original_text"]) == ("owner_message", WORDS)
    assert rev["source_url"] == f"session:{SESSION}#in-7"
    approvers = reg.db.execute(
        "SELECT actor_kind, original_identity FROM registry_attributions "
        "WHERE evidence_id = ? AND object_id = ? AND role = 'approver'",
        (eid, object_id),
    )
    assert approvers == [("human", OWNER)]


def receipts(reg: Registry, source: str, type_: str) -> list[tuple[str, str]]:
    [edge] = reg.relationships(source, type=type_)
    return [
        (r["stance"], r["approving_evidence_id"])
        for r in ProvenanceStore(reg).relationship_evidence(edge["id"], None)
    ]


def owner_messages(reg: Registry) -> int:
    rows = reg.db.execute(
        "SELECT COUNT(*) FROM registry_source_revisions WHERE source_type = 'owner_message'"
    )
    return int(rows[0][0])


# ── allow ───────────────────────────────────────────────────────────────


async def test_supersede_on_owner_words_replaces_the_record_and_stores_the_words(reg):
    old = await decision(reg, "Retry three times", "b1")
    new = await decision(reg, "Retry five times", "b2")
    out = await replace_call({"new_id": new, "old_id": old})
    assert out["applied"] is True and out["old"]["status"] == "superseded"
    status, evidence = current_version(reg, old)
    assert status == "superseded" and len(evidence) == 2
    assert_owner_words(reg, evidence[0], old)
    assert receipts(reg, new, "supersedes") == [("recorded active", evidence[0])]


async def test_owner_words_match_the_token_owner_not_its_user_id_sub(reg):
    old = await decision(reg, "Retry three times", "b1")
    new = await decision(reg, "Retry five times", "b2")
    actor = Actor("human", "usr_7f3a9c", owner="Owner@Example.test")
    out = await replace_call({"new_id": new, "old_id": old}, actor=actor)
    assert out["applied"] is True
    _, evidence = current_version(reg, old)
    assert_owner_words(reg, evidence[0], old)


async def test_owner_words_let_an_agents_record_replace_a_persons(reg):
    old = await decision(reg, "Retry three times", "b1")
    new = (
        await reg.put_object(
            {
                "kind": "decision",
                "title": "Retry five times",
                "repo": REPO,
                "session": "s",
                "branch": "b2",
            },
            AGENT,
        )
    )["object"]["id"]
    out = await replace_call({"new_id": new, "old_id": old})
    assert out["applied"] is True
    assert out["old"]["status"] == "superseded"
    assert out["new"]["status"] == "recorded"
    [edge] = reg.relationships(new, type="supersedes")
    assert edge["status"] == "active"
    status, evidence = current_version(reg, old)
    assert status == "superseded" and len(evidence) == 2
    assert_owner_words(reg, evidence[0], old)
    assert receipts(reg, new, "supersedes") == [("recorded active", evidence[0])]
    # Words on the old record do not make the newer record a person's.
    assert reg._latest_approval(new) == ""
    assert reg.get(new)["author_kind"] == "agent"


async def test_without_owner_words_an_agent_records_a_conflict_not_a_supersession(reg):
    old = await decision(reg, "Retry three times", "b1")
    new = (
        await reg.put_object(
            {
                "kind": "decision",
                "title": "Retry five times",
                "repo": REPO,
                "session": "s",
                "branch": "b2",
            },
            AGENT,
        )
    )["object"]["id"]
    result = await call("supersede_decision", {"new_id": new, "old_id": old}, actor=AGENT)
    assert result["isError"] is False, result
    assert result["structuredContent"]["applied"] is False
    assert reg.get(old)["status"] == "recorded"
    assert reg.relationships(new, type="supersedes") == []
    [edge] = reg.relationships(new, type="conflicts_with")
    assert (edge["target_id"], edge["status"]) == (old, "active")


@pytest.mark.parametrize(("choice", "status"), [("supersede", "recorded"), ("keep", "retired")])
async def test_resolve_conflict_on_owner_words(reg, choice, status):
    approved = await decision(reg, "Retry three times", "b1")
    proposal = await decision(reg, "Retry five times", "b2")
    reg._add_rel(proposal, approved, "conflicts_with", AUTHOR, status="active")
    out = await owner_call("resolve_conflict", {"id": proposal, "choice": choice})
    # decided_by stays the token sub; the approver attribution names the owner.
    assert out["status"] == status and out["decided_by"] == OWNER_ACTOR.sub
    _, evidence = current_version(reg, proposal)
    assert_owner_words(reg, evidence[0], proposal)
    assert [eid for _, eid in receipts(reg, proposal, "conflicts_with")] == [evidence[0]]
    if choice == "supersede":
        assert reg.get(approved)["status"] == "superseded"
        _, old_evidence = current_version(reg, approved)
        assert old_evidence[0] == evidence[0]
        assert_owner_words(reg, evidence[0], approved)


async def test_link_work_on_owner_words(reg):
    target = await decision(reg, "Retry five times", "b2")
    work = await reg.put_work({"title": "Retry work", "repo": REPO, "ticket": "ABC-1"}, AUTHOR)
    await owner_call("link_work", {"work_id": work["id"], "target_id": target, "type": "records"})
    [(stance, eid)] = receipts(reg, work["id"], "records")
    assert stance == "linked on owner's words"
    assert_owner_words(reg, eid, work["id"])


def words_on_current_version(reg: Registry, oid: str) -> str:
    [(eid,)] = reg.db.execute(
        "SELECT a.evidence_id FROM registry_attributions a "
        "JOIN registry_source_revisions r ON r.evidence_id = a.evidence_id "
        "JOIN registry_decisions o ON o.id = a.object_id "
        "AND o.decision_revision = a.decision_revision "
        "WHERE a.object_id = ? AND r.source_type = 'owner_message'",
        (oid,),
    )
    return eid


@pytest.mark.parametrize("approve", [False, True])
async def test_link_anchor_on_owner_words_versions_the_decision(reg, approve):
    if approve:
        oid = (
            await reg.put_object(
                {
                    "kind": "decision",
                    "title": "Retry five times",
                    "repo": REPO,
                    "session": "s",
                    "branch": "b2",
                },
                AGENT,
            )
        )["object"]["id"]
        reg.confirm(oid, AUTHOR)
    else:
        oid = await decision(reg, "Retry five times", "b2")
    approval = reg._latest_approval(oid)
    assert bool(approval) is approve
    before = reg.get(oid)["decision_revision"]
    await owner_call("link_anchor", {"id": oid, "repo": REPO, "path": "src/retry.py"})
    assert reg.get(oid)["decision_revision"] == before + 1
    status, evidence = current_version(reg, oid)
    assert status == "recorded"
    # Words asking for a code link are stored, but are not the record's approval.
    assert evidence == []
    words_eid = words_on_current_version(reg, oid)
    assert_owner_words(reg, words_eid, oid)
    # The request event records its caller as reviewer, never as approver.
    caller_roles = reg.db.execute(
        "SELECT role FROM registry_attributions "
        "WHERE object_id = ? AND decision_revision = ? AND evidence_id != ?",
        (oid, before + 1, words_eid),
    )
    assert [r[0] for r in caller_roles] == ["reviewer"]
    assert reg._latest_approval(oid) == approval
    assert [a["path"] for a in reg.anchors(oid)] == ["src/retry.py"]


async def test_a_token_without_the_claim_is_unchanged(reg):
    old = await decision(reg, "Retry three times", "b1")
    new = await decision(reg, "Retry five times", "b2")
    args = {"new_id": new, "old_id": old}
    result = await call("supersede_decision", args, value=chain(), actor=AUTHOR)
    assert result["isError"] is False
    assert result["structuredContent"]["applied"] is True
    assert owner_messages(reg) == 0


# ── refuse ──────────────────────────────────────────────────────────────


def _refusals():
    good = chain()
    return {
        "no evidence sent": (None, canonical_sha256(good), OWNER_ACTOR),
        "hash does not bind": (good, "0" * 64, OWNER_ACTOR),
        "another person's message": (
            chain(subject="other@example.test"),
            canonical_sha256(chain(subject="other@example.test")),
            OWNER_ACTOR,
        ),
        "agent token": (
            good,
            canonical_sha256(good),
            Actor("agent", "user-0001", "model-x", owner=OWNER),
        ),
        "token owner is another person": (
            good,
            canonical_sha256(good),
            Actor("human", "user-0001", owner="other@example.test"),
        ),
        "token without an owner": (good, canonical_sha256(good), Actor("human", "user-0001")),
        "sub is the email but no owner": (good, canonical_sha256(good), Actor("human", OWNER)),
        "fewer than three words": (
            chain(text="yes do"),
            canonical_sha256(chain(text="yes do")),
            OWNER_ACTOR,
        ),
        "no message": (
            {**good, "events": []},
            canonical_sha256({**good, "events": []}),
            OWNER_ACTOR,
        ),
    }


@pytest.mark.parametrize("case", list(_refusals()))
async def test_unverified_owner_words_refuse_every_tool(reg, case):
    value, claim, actor = _refusals()[case]
    approved = await decision(reg, "Retry three times", "b1")
    proposal = await decision(reg, "Retry five times", "b2")
    reg._add_rel(proposal, approved, "conflicts_with", AUTHOR, status="active")
    work = await reg.put_work({"title": "Retry work", "repo": REPO, "ticket": "ABC-1"}, AUTHOR)
    calls = {
        "supersede_decision": {"new_id": proposal, "old_id": approved},
        "retire_decision": {"id": proposal},
        "resolve_conflict": {"id": proposal, "choice": "supersede"},
        "link_work": {"work_id": work["id"], "target_id": proposal, "type": "records"},
        "link_anchor": {"id": proposal, "repo": REPO, "path": "src/retry.py"},
    }
    for name, args in calls.items():
        result = await call(name, args, value=value, claim=claim, actor=actor)
        assert result["isError"] is True, name
        assert "refused" in result["content"][0]["text"], name
    assert reg.get(proposal)["status"] == "recorded"
    assert reg.get(approved)["status"] == "recorded"
    assert reg.relationships(proposal, type="supersedes") == []
    assert reg.relationships(work["id"], type="records") == []
    assert reg.anchors(proposal) == []
    assert owner_messages(reg) == 0


QUOTE = "  Please apply the requested change.\n"


def signed_quote(**overrides) -> dict:
    return {
        "kind": "signed_in_session_quote",
        "subject": OWNER,
        "session": SESSION,
        "quote": QUOTE,
        "typing_verified": False,
        **overrides,
    }


def assert_signed_quote(reg: Registry, eid: str) -> None:
    rev = ProvenanceStore(reg).revision(eid)
    assert rev is not None
    assert rev["source_type"] == "signed_in_session_quote"
    assert rev["original_text"] == QUOTE
    assert rev["source_labels"] == {
        "subject": OWNER,
        "session": SESSION,
        "passed_by": "signed_in_agent",
        "typing_verified": False,
    }
    assert owner_messages(reg) == 0


async def test_supersede_on_signed_in_quote(reg):
    old = await decision(reg, "Retry three times", "b1")
    new = await decision(reg, "Retry five times", "b2", AGENT)
    out = await replace_call({"new_id": new, "old_id": old}, signed_quote())
    assert out["applied"] is True
    status, evidence = current_version(reg, old)
    assert status == "superseded"
    assert_signed_quote(reg, evidence[0])
    assert receipts(reg, new, "supersedes") == [("recorded active", evidence[0])]
    assert reg.get(new)["author_kind"] == "agent"
    assert reg._latest_approval(new) == ""


@pytest.mark.parametrize(("choice", "status"), [("supersede", "recorded"), ("keep", "retired")])
async def test_resolve_conflict_on_signed_in_quote(reg, choice, status):
    old = await decision(reg, "Retry three times", "b1")
    new = await decision(reg, "Retry five times", "b2")
    reg._add_rel(new, old, "conflicts_with", AUTHOR, status="active")
    out = await owner_call("resolve_conflict", {"id": new, "choice": choice}, signed_quote())
    assert out["status"] == status
    _, evidence = current_version(reg, new)
    assert_signed_quote(reg, evidence[0])
    assert [eid for _, eid in receipts(reg, new, "conflicts_with")] == [evidence[0]]
    if choice == "supersede":
        assert current_version(reg, old)[1][0] == evidence[0]
        assert receipts(reg, new, "supersedes") == [("supersession chosen", evidence[0])]


async def test_link_work_on_signed_in_quote(reg):
    target = await decision(reg, "Retry five times", "b2")
    work = await reg.put_work({"title": QUOTE.strip(), "repo": REPO, "ticket": "ABC-1"}, AUTHOR)
    await owner_call(
        "link_work", {"work_id": work["id"], "target_id": target, "type": "records"}, signed_quote()
    )
    [(stance, eid)] = receipts(reg, work["id"], "records")
    assert stance == "linked on signed-in session quote"
    assert_signed_quote(reg, eid)
    assert QUOTE.strip() not in present(reg.db, dict(work))["title"]
    assert present(reg.db, dict(work), viewer_for_actor(OWNER_ACTOR))["title"] == QUOTE.strip()


async def test_link_anchor_on_signed_in_quote(reg):
    oid = await decision(reg, "Retry five times", "b2", AGENT)
    reg.confirm(oid, AUTHOR)
    approval = reg._latest_approval(oid)
    assert approval
    await owner_call(
        "link_anchor", {"id": oid, "repo": REPO, "path": "src/retry.py"}, signed_quote()
    )
    assert [a["path"] for a in reg.anchors(oid)] == ["src/retry.py"]
    assert current_version(reg, oid) == ("recorded", [])
    assert reg._latest_approval(oid) == approval
    [(eid,)] = reg.db.execute(
        "SELECT a.evidence_id FROM registry_attributions a "
        "JOIN registry_source_revisions r ON r.evidence_id = a.evidence_id "
        "WHERE a.object_id = ? AND a.role = 'approver' AND r.source_type = 'signed_in_session_quote'",
        (oid,),
    )
    assert_signed_quote(reg, eid)
    [request] = ProvenanceStore(reg).evidence_for(oid, None)["quotes"]
    assert (request["evidence_id"], request["evidence_role"]) == (eid, "directive")


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "unknown"},
        {"events": chain()["events"]},
        {"events": []},
        {"typing_verified": True},
        {"typing_verified": 0},
        {"typing_verified": None},
        {"session": "   "},
        {"subject": "other@example.test"},
        {"quote": "yes 123 do"},
        {"quote": 3},
    ],
)
async def test_malformed_signed_quote_is_refused(reg, changes):
    oid = await decision(reg, "Retry five times", "b2")
    value = signed_quote(**changes)
    result = await call(
        "link_anchor",
        {"id": oid, "path": "src/retry.py"},
        value=value,
        claim=canonical_sha256(value),
    )
    assert result["isError"] is True
    assert "did not verify" in result["content"][0]["text"]
    assert reg.anchors(oid) == []


@pytest.mark.parametrize(
    "actor",
    [
        Actor("agent", "writer", "model-x", owner=OWNER),
        Actor("human", OWNER),
        Actor("human", OWNER_ACTOR.sub, owner=OWNER, session="different-session"),
    ],
)
def test_signed_quote_requires_a_matching_person_and_session(actor):
    value = signed_quote()
    with pytest.raises(Forbidden, match="did not verify"):
        _tool_evidence(
            "link_anchor",
            {"_meta": {"example/decisionEvidence": value}},
            actor,
            {CLAIM: canonical_sha256(value)},
        )


def test_signed_quote_requires_intact_binding_and_one_metadata_key():
    value = signed_quote()
    claim = {CLAIM: canonical_sha256(value)}
    for meta in (
        {},
        {"decisionEvidence": value},
        {"example/decisionEvidence": signed_quote(session="different-session")},
        {"example/decisionEvidence": signed_quote(quote="Apply a different change.")},
        {"example/decisionEvidence": value, "other/decisionEvidence": value},
    ):
        with pytest.raises(Forbidden, match="did not verify"):
            _tool_evidence("link_anchor", {"_meta": meta}, OWNER_ACTOR, claim)


@pytest.mark.parametrize("tool", ["put_decision", "check_text_decisions", "link_objects"])
def test_signed_quote_is_scoped_to_owner_approval_tools(tool):
    value = signed_quote()
    params = {"_meta": {"example/decisionEvidence": value}}
    assert _tool_evidence(tool, params, OWNER_ACTOR, {CLAIM: canonical_sha256(value)}) is None


async def test_signed_quote_does_not_bypass_corpus_access_or_conflict_author_guard(reg):
    old = await decision(reg, "Retry three times", "b1")
    new = await decision(reg, "Retry five times", "b2", OWNER_ACTOR)
    reg._add_rel(new, old, "conflicts_with", AUTHOR, status="active")
    value = signed_quote()
    args = {"id": new, "choice": "supersede"}
    binding = {"value": value, "claim": canonical_sha256(value)}
    result = await call("resolve_conflict", args, **binding)
    assert result["isError"] is True
    assert "author of a record" in result["content"][0]["text"]

    reg.db.execute("UPDATE registry_decisions SET corpus_id = ? WHERE id = ?", (rp.CORPUS, old))
    result = await call("supersede_decision", {"old_id": old, "new_id": new}, **binding)
    assert result["isError"] is True
    assert result["content"][0]["text"] == f"no registry object {old}"
    assert reg.get(old)["status"] == "recorded"


@pytest.mark.parametrize(
    ("source", "reader"),
    [(PROMPT_ANSWER, AUTHOR), (HAND_TYPED, Actor("agent", "writer", "model-x", owner=OWNER))],
)
async def test_signed_quote_hides_cut_off_title_and_marks_fully_masked_text(reg, source, reader):
    title = "Please apply the requested"
    oid = await decision(reg, title, "b1")
    reg.db.execute(
        "UPDATE registry_decisions SET summary = ?, wording_source = ?, typed_by = ? WHERE id = ?",
        (QUOTE.strip(), source, OWNER, oid),
    )
    await owner_call("link_anchor", {"id": oid, "path": "src/retry.py"}, signed_quote())

    shown = present(reg.db, reg.get(oid), viewer_for_actor(reader))
    assert "requested" not in shown["title"]
    assert "requested" not in shown["plain_title"]
    assert shown["wording"]["visible"] is False

    own = present(reg.db, reg.get(oid), viewer_for_actor(OWNER_ACTOR))
    assert own["title"] == title
    assert own["wording"] == {"source": source, "visible": True, "text": QUOTE.strip()}


async def test_truncated_title_uses_stored_signed_quote_when_other_wording_differs(reg):
    title = "Please apply the requested"
    oid = await decision(reg, title, "b1")
    reg.db.execute(
        "UPDATE registry_decisions SET summary = ?, body = ?, wording_source = ? WHERE id = ?",
        ("Review the retry policy.", "Consider a longer delay.", PROMPT_ANSWER, oid),
    )
    await owner_call("link_anchor", {"id": oid, "path": "src/retry.py"}, signed_quote())
    shown = present(reg.db, reg.get(oid), viewer_for_actor(AUTHOR))
    assert "requested" not in shown["title"]
    assert "requested" not in shown["plain_title"]
    assert present(reg.db, reg.get(oid), viewer_for_actor(OWNER_ACTOR))["title"] == title


async def test_title_only_work_uses_the_stored_summary_to_mask_truncated_quotes(reg):
    target = await decision(reg, "Retry five times", "b1")
    title = "Retry policy. Please apply the requested"
    work = await reg.put_work(
        {
            "title": title,
            "summary": f"Retry policy. {QUOTE.strip()}",
            "ticket": "ABC-1",
            "repo": REPO,
        },
        AUTHOR,
    )
    await owner_call(
        "link_work", {"work_id": work["id"], "target_id": target, "type": "records"}, signed_quote()
    )
    abbreviated = {key: work[key] for key in ("id", "kind", "title")}
    shown = present(reg.db, dict(abbreviated), viewer_for_actor(AUTHOR))
    assert "Retry policy" in shown["title"]
    assert "requested" not in shown["title"]
    assert present(reg.db, abbreviated, viewer_for_actor(OWNER_ACTOR))["title"] == title


async def test_overlapping_signed_quote_and_owner_message_are_both_masked_in_titles(reg):
    title = "one two three four five six seven eight"
    old = await decision(reg, title, "b1")
    new = await decision(reg, "Use the new retry policy", "b2")
    reg.db.execute(
        "UPDATE registry_decisions SET plain_title = ?, wording_source = ? WHERE id = ?",
        (title, PROMPT_ANSWER, old),
    )
    await owner_call(
        "link_anchor",
        {"id": old, "path": "src/retry.py"},
        signed_quote(quote="one two three four five six"),
    )
    await replace_call({"new_id": new, "old_id": old}, chain(text=title))
    shown = present(reg.db, reg.get(old), viewer_for_actor(AUTHOR))
    for key in ("title", "plain_title"):
        assert "seven" not in shown[key] and "eight" not in shown[key]


async def test_signed_quote_is_private_in_evidence_history_and_mcp(reg, monkeypatch):
    secret = "a-synthetic-signing-secret-for-tests"
    monkeypatch.setenv("REGISTRY_JWT_SECRET", secret)
    app = FastAPI()

    @app.middleware("http")
    async def signed_in_user(request: Request, call_next):
        request.state.user = SimpleNamespace(id=1, username=request.headers.get("x-test-user"))
        return await call_next(request)

    install(app)
    oid = await decision(reg, QUOTE.strip(), "b1", AGENT)
    reg.db.execute(
        "UPDATE registry_decisions SET plain_title = ?, plain_summary = ? WHERE id = ?",
        ("Retry policy", "Review the retry settings.", oid),
    )
    value = signed_quote()
    with TestClient(app) as client:

        def mcp(tool, args, *, kind="human", owner=OWNER, meta=None, **claims):
            token = jwt.encode(
                {
                    "kind": kind,
                    "sub": "user-0001",
                    "owner": owner,
                    "model": "model-x",
                    "exp": int(time.time()) + 600,
                    **claims,
                },
                secret,
                algorithm="HS256",
            )
            reply = client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": tool, "arguments": args, "_meta": meta or {}},
                },
            )
            assert reply.status_code == 200
            return reply.json()["result"]

        linked = mcp(
            "link_anchor",
            {"id": oid, "path": "src/retry.py"},
            meta={"example/decisionEvidence": value},
            **{CLAIM: canonical_sha256(value)},
        )
        assert linked["isError"] is False, linked
        owner_words = Reader(reg.db, viewer_for_actor(OWNER_ACTOR)).words([oid])
        agent_words = Reader(
            reg.db, viewer_for_actor(Actor("agent", "writer", "model-x", owner=OWNER))
        ).words([oid])
        assert "requested" in owner_words[oid][1].split()
        assert "requested" not in agent_words[oid][1].split()
        [(eid,)] = reg.db.execute(
            "SELECT evidence_id FROM registry_source_revisions WHERE source_type = 'signed_in_session_quote'"
        )
        evidence = f"/api/registry/evidence/{eid}"
        mine = {"x-test-user": OWNER}
        other = {"x-test-user": "other@example.test"}
        assert client.get(evidence, headers=mine).json()["original_text"] == QUOTE
        redacted = client.get(evidence, headers=other).json()
        assert redacted["original_text"] == "" and redacted["original_text_hidden"] is True
        assert redacted["source_labels"]["typing_verified"] is False
        for route in ("", "/history", "/evidence"):
            response = client.get(f"/api/registry/objects/{oid}{route}", headers=other)
            assert response.status_code == 200, response.text
            assert QUOTE.strip() not in response.text
        for reader in ({"owner": "other@example.test"}, {"kind": "agent", "owner": OWNER}):
            result = mcp("get_decision_chain", {"id": oid}, **reader)
            assert result["isError"] is False
            assert QUOTE.strip() not in json.dumps(result)
            assert "Retry policy" in json.dumps(result)
        result = mcp("get_decision_chain", {"id": oid})
        assert QUOTE.strip() in json.dumps(result)
