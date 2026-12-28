"""HAI-15623: decision authors read as a name, never a session id."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from mira.registry import compact_results, wording
from mira.registry.access import DENIED
from mira.registry.author_names import AuthorNames
from mira.registry.model import Actor, Forbidden, RegistryError
from mira.registry.provenance import agent_name
from mira.registry.wording import Viewer, present
from tests import registry_policy as rp
from tests.test_session_history import (
    USER,
    OpeningClassifier,
    _bundle,
    _decisions,
    _importer,
    _write_events,
    setup,  # noqa: F401  (fixture)
)

WHO_TS = Path(__file__).resolve().parents[1] / "ui" / "mira" / "src" / "lib" / "who.ts"
SESSION = "0f6c2a8e-1d3b-4c5a-9e7f-2b4d6a8c0e1f"
AGENT_SESSION = "7a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
STRANGER = "11111111-2222-4333-8444-555555555555"
TYPED = "We decided to keep the export nightly."
OTHER = "someone@example.com"


def _import(tmp_path, registry, sources, transcript) -> dict:
    _write_events(
        transcript,
        [{"type": "user", "origin": "human", "content": TYPED}, {"type": "text", "content": "Ok."}],
        id=SESSION,
    )
    _importer(registry, _bundle(tmp_path / "bundle", sources), OpeningClassifier()).run(apply=True)
    [row] = _decisions(registry).values()
    return row


def _as_before_the_fix(registry, oid: str, value: str) -> None:
    """What the importer and agent writes stored before HAI-15623: a session id."""
    registry.db.execute(
        "UPDATE registry_decisions SET author = ?, decided_by = ? WHERE id = ?", (value, value, oid)
    )


def _people(registry) -> dict[str, tuple]:
    rows = registry.db.execute(
        "SELECT id, author_kind, authority_tier, decision_revision FROM registry_decisions"
    )
    return {r[0]: tuple(r[1:]) for r in rows}


def _agent_record(registry) -> str:
    claim = {
        "kind": "decision",
        "title": "Agents batch the export",
        "body": "The export runs in batches of one hundred.",
        "repo": "example/widget",
        "session": AGENT_SESSION,
        "branch": "main",
    }
    agent = Actor("agent", AGENT_SESSION, "claude-opus-5-5", owner=USER, client="Kory Code")
    out = asyncio.run(registry.put_object(claim, agent, access=rp.operator()))
    return out["object"]["id"]


# ── write time ─────────────────────────────────────────────────────


def test_a_session_imported_persons_record_names_the_sessions_owner(setup):  # noqa: F811
    tmp_path, _, registry, sources, transcript, _ = setup
    row = _import(tmp_path, registry, sources, transcript)
    assert (row["author_kind"], row["authority_tier"]) == ("human", "explicit_human")
    assert (row["author"], row["decided_by"]) == (USER, USER)
    identities = registry.db.execute(
        "SELECT original_identity FROM registry_attributions"
        " WHERE role = 'decision_author' AND object_id = ?",
        (row["id"],),
    )
    assert identities == [(USER,)]


def test_an_agents_own_write_stores_no_name_and_keeps_its_session_in_attribution(setup):  # noqa: F811
    _, _, registry, *_ = setup
    oid = _agent_record(registry)
    obj = registry.get(oid)
    assert (obj["author_kind"], obj["author"], obj["decided_by"]) == ("agent", "", "")
    assert registry.db.execute(
        "SELECT original_identity FROM registry_attributions"
        " WHERE role = 'decision_author' AND object_id = ?",
        (oid,),
    ) == [(AGENT_SESSION,)]


# ── one label everywhere ──────────────────────────────────────────

LABEL_CASES = [
    {"owner": USER, "agent": "Claude", "where": "Kory Code"},
    {"owner": USER, "agent": "Claude", "where": None},
    {"owner": USER, "agent": None, "where": "Kory Code"},
    {"owner": None, "agent": "Codex", "where": "Kory Code"},
    {"owner": None, "agent": None, "where": None},
    None,
]
NAME_CASES = ["", "  ", SESSION, SESSION.upper(), USER, "Ada Example"]


def test_the_agent_label_and_person_name_match_the_dashboards_word_for_word():
    node = shutil.which("node")
    if node is None:
        pytest.fail("node is required for the who.ts parity test")
    script = (
        "const m = await import(process.argv[1]);"
        "const [labels, names] = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
        "const agent = {author_kind: 'agent', authority_tier: 'agent_authored',"
        " agent_attribution: labels[0]};"
        "const deciders = names.map((d) => m.decidedBy({...agent, decided_by: d}));"
        "console.log(JSON.stringify([labels.map(m.agentName), names.map(m.personName), deciders]));"
    )
    proc = subprocess.run(
        [node, "--input-type=commonjs", "-e", f"(async () => {{ {script} }})()", str(WHO_TS)],
        input=json.dumps([LABEL_CASES, NAME_CASES]),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    labels, names, deciders = json.loads(proc.stdout)
    # An agent's record with no decider, or only its session id, reads as the agent.
    assert deciders == [labels[0]] * 4 + [USER, "Ada Example"]
    assert labels == [agent_name(case) for case in LABEL_CASES]
    person = {"author_kind": "human", "authority_tier": "explicit_human"}
    assert names == [compact_results.who({**person, "author": n})["name"] for n in NAME_CASES]
    assert labels[0] == f"{USER}'s Claude agent in Kory Code"
    assert labels[4] == labels[5] == "Agent, unknown owner"
    assert names[:4] == [compact_results.UNNAMED_PERSON] * 4


def test_mcp_who_reads_the_agent_label_not_its_session_id():
    agent = {
        "author_kind": "agent",
        "authority_tier": "agent_authored",
        "author": AGENT_SESSION,
        "decided_by": AGENT_SESSION,
        "agent_attribution": {"owner": USER, "agent": "Claude", "where": "Kory Code"},
    }
    assert compact_results.who(agent) == {
        "kind": "agent",
        "name": f"{USER}'s Claude agent in Kory Code",
    }
    person = {"author_kind": "human", "authority_tier": "explicit_human", "decided_by": SESSION}
    assert compact_results.who(person) == {"kind": "person", "name": "A person (name not recorded)"}
    # A session id in one field never hides a name in the other.
    assert compact_results.who({**person, "author": USER})["name"] == USER
    # A record of no known kind with only a session id names nobody either.
    unknown = {"author_kind": "human", "authority_tier": "", "author": SESSION, "decided_by": ""}
    assert compact_results.who(unknown) == {"kind": "unknown", "name": "Unknown author"}
    assert compact_results.who({**unknown, "author": USER})["name"] == USER


def test_mcp_rows_carry_the_agents_attribution(setup, monkeypatch):  # noqa: F811
    from mira.registry import mcp

    _, _, registry, *_ = setup
    oid = _agent_record(registry)
    monkeypatch.setattr("mira.registry.get_registry", lambda: registry)
    agent = Actor("agent", AGENT_SESSION, "claude-opus-5-5", owner=USER)
    shown = mcp._present({"items": [registry.get(oid)]}, agent)
    [row] = compact_results.search_items(shown)["items"]
    assert row["who"]["kind"] == "agent"
    assert row["who"]["name"].startswith(f"{USER}'s ")
    assert AGENT_SESSION not in row["who"]["name"]


# ── checks that read author or decided_by ─────────────────────────


def test_the_owner_still_answers_a_conflict_on_their_own_session_record(setup):  # noqa: F811
    tmp_path, _, registry, sources, transcript, _ = setup
    row = _import(tmp_path, registry, sources, transcript)
    owner = Actor("human", USER)  # a dashboard sign-in: the username is the email
    # Past the author check: the record has no open conflict to answer.
    with pytest.raises(RegistryError, match="no open conflict"):
        registry.resolve_conflict(row["id"], "keep", owner, rp.operator())


def test_a_record_that_still_names_a_session_id_belongs_to_the_sessions_person(setup):  # noqa: F811
    tmp_path, _, registry, sources, transcript, _ = setup
    oid = _import(tmp_path, registry, sources, transcript)["id"]
    _as_before_the_fix(registry, oid, SESSION)
    assert registry.decision_owners(registry.get(oid)) == {USER}
    access = dataclasses.replace(rp.operator(), people=frozenset({USER}))
    made = registry.set_scope(oid, "personal", Actor("human", USER), access)
    assert (made["scope"], made["scope_owner"]) == ("personal", USER)


def test_a_person_who_confirmed_a_session_record_still_cannot_answer_its_conflict(setup):  # noqa: F811
    tmp_path, _, registry, sources, transcript, _ = setup
    row = _import(tmp_path, registry, sources, transcript)
    # An agent's text from the session (as reattribute leaves it), taken by the owner.
    registry.db.execute(
        "UPDATE registry_decisions SET author_kind = 'agent', authority_tier = 'agent_authored',"
        " author = '', decided_by = '' WHERE id = ?",
        (row["id"],),
    )
    owner = Actor("human", USER)
    registry.confirm(row["id"], owner, rp.operator())
    with pytest.raises(Forbidden, match="author of a record"):
        registry.resolve_conflict(row["id"], "keep", owner, rp.operator())


def test_the_agent_that_wrote_a_record_still_cannot_answer_its_conflict(setup):  # noqa: F811
    """Its record names nobody now, but resolve_conflict refuses every agent token first."""
    _, _, registry, *_ = setup
    oid = _agent_record(registry)
    assert registry.get(oid)["author"] == ""
    agent = Actor("agent", AGENT_SESSION, "claude-opus-5-5", owner=USER)
    with pytest.raises(Forbidden, match="an agent token cannot answer"):
        registry.resolve_conflict(oid, "keep", agent, rp.operator())


def test_a_dashboard_author_still_cannot_answer_their_own_records_conflict(setup):  # noqa: F811
    _, _, registry, *_ = setup
    person = Actor("human", USER)
    claim = {
        "kind": "decision",
        "title": "Keep weekly",
        "body": "Releases stay weekly.",
        "repo": "example/widget",
        "session": "s-1",
        "branch": "main",
    }
    oid = asyncio.run(registry.put_object(claim, person, access=rp.operator()))["object"]["id"]
    with pytest.raises(Forbidden, match="author of a record"):
        registry.resolve_conflict(oid, "keep", person, rp.operator())


def test_typed_words_reach_the_owner_and_nobody_else_after_the_repair(setup):  # noqa: F811
    tmp_path, _, registry, sources, transcript, _ = setup
    row = _import(tmp_path, registry, sources, transcript)
    _as_before_the_fix(registry, row["id"], SESSION)
    wording.classify_ids(registry.db, [row["id"]], force=True)
    typed_by = registry.get(row["id"])["typed_by"]
    AuthorNames(registry).run(apply=True)
    obj = registry.get(row["id"])
    assert (obj["author"], obj["decided_by"]) == (USER, USER)
    assert obj["typed_by"] == typed_by == wording.identity(USER)
    [own] = present(registry.db, [dict(obj)], Viewer(frozenset({wording.identity(USER)})))
    assert own["wording"]["visible"] and own["body"] == TYPED
    for viewer in (Viewer(frozenset({OTHER})), Viewer(frozenset({SESSION})), wording.NOBODY):
        [seen] = present(registry.db, [dict(obj)], viewer)
        assert not seen["wording"]["visible"] and TYPED not in json.dumps(seen)


def test_the_owner_decision_check_reads_an_imported_statement(setup):  # noqa: F811
    """A transcript statement has no session of its own. It counts once it names its speaker."""
    tmp_path, _, registry, sources, transcript, _ = setup
    row = _import(tmp_path, registry, sources, transcript)
    assert registry.get(row["id"])["session"] == ""
    _as_before_the_fix(registry, row["id"], SESSION)
    assert registry.text_check_candidates(USER, rp.operator()) == []
    AuthorNames(registry).run(apply=True)
    assert registry.get(row["id"])["author"] == USER
    [found] = registry.text_check_candidates(USER, rp.operator())
    assert found["id"] == row["id"]
    assert registry.text_check_candidates(OTHER, rp.operator()) == []
    assert registry.text_check_candidates(USER, DENIED) == []


# ── the repair ────────────────────────────────────────────────────


def test_author_names_dry_run_then_apply_then_nothing(setup):  # noqa: F811
    tmp_path, path, registry, sources, transcript, _ = setup
    person = _import(tmp_path, registry, sources, transcript)
    agent = _agent_record(registry)
    _as_before_the_fix(registry, person["id"], SESSION)
    _as_before_the_fix(registry, agent, AGENT_SESSION)
    # A session id that is neither the record's own session nor its agent's token.
    stranger = _agent_record(registry)
    _as_before_the_fix(registry, stranger, STRANGER)
    # A record HAI-15525 relabelled already stores nothing.
    relabelled = _agent_record(registry)
    tiers = _people(registry)
    versions = registry.db.execute("SELECT COUNT(*) FROM registry_decision_versions")

    dry = AuthorNames(registry).run()
    assert registry.get(person["id"])["author"] == SESSION
    assert registry.db.execute("SELECT COUNT(*) FROM registry_decision_versions") == versions
    assert dry["AFFECTED_ROWS"] == 2
    assert dry["by_path"] == {
        "agent_write/agent/blanked": 2,
        "other/agent/reported": 2,
        "session_import/human/named": 2,
    }
    assert {o["id"] for o in dry["other"]} == {stranger}
    by_id = {c["id"]: c for c in dry["changes"]}
    assert by_id[person["id"]]["previous"] == {"author": SESSION, "decided_by": SESSION}
    assert by_id[person["id"]]["new"] == {"author": USER, "decided_by": USER}
    assert by_id[agent]["new"] == {"author": "", "decided_by": ""}
    assert relabelled not in by_id

    applied = AuthorNames(registry).run(apply=True)
    assert [c["id"] for c in applied["changes"]] == [c["id"] for c in dry["changes"]]
    assert (registry.get(person["id"])["author"], registry.get(agent)["author"]) == (USER, "")
    assert registry.get(stranger)["author"] == STRANGER
    # Nobody gains or loses explicit_human, and no record gets a revision.
    assert _people(registry) == tiers
    assert registry.db.execute("SELECT COUNT(*) FROM registry_decision_versions") == versions

    again = AuthorNames(registry).run(apply=True)
    assert again["AFFECTED_ROWS"] == 0

    # A later import of the same session changes none of it.
    _importer(registry, _bundle(tmp_path / "again", sources), OpeningClassifier()).run(apply=True)
    assert _people(registry) == tiers
    assert registry.get(person["id"])["author"] == USER


def test_an_owner_it_cannot_find_keeps_the_value_and_is_listed(setup):  # noqa: F811
    tmp_path, _, registry, sources, transcript, _ = setup
    row = _import(tmp_path, registry, sources, transcript)
    _as_before_the_fix(registry, row["id"], SESSION)
    # The subject is no longer admitted, so its history names nobody.
    with rp.policy(rp.manifest(session_subjects=[OTHER])):
        out = AuthorNames(registry).run(apply=True)
    assert out["AFFECTED_ROWS"] == 0
    assert out["unresolved"] == [
        {
            "id": row["id"],
            "field": f,
            "value": SESSION,
            "path": "session_import",
            "outcome": "unresolved",
        }
        for f in ("author", "decided_by")
    ]
    assert out["counts"]["records_unresolved"] == 1
    obj = registry.get(row["id"])
    assert (obj["author"], obj["decided_by"]) == (SESSION, SESSION)
    assert compact_results.who(obj)["name"] == "A person (name not recorded)"


def test_author_names_cli_defaults_to_a_dry_run(setup, monkeypatch, capsys):  # noqa: F811
    from mira.registry.session_history import main

    tmp_path, path, registry, sources, transcript, _ = setup
    row = _import(tmp_path, registry, sources, transcript)
    _as_before_the_fix(registry, row["id"], SESSION)
    monkeypatch.setattr("mira.registry.db.default_location", lambda: ("", str(path)))
    assert main(["author-names"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["apply"], out["AFFECTED_ROWS"]) == (False, 1)
    assert registry.get(row["id"])["author"] == SESSION


def test_author_names_cli_apply_writes_through_the_process_registry(setup, monkeypatch, capsys):  # noqa: F811
    import mira.registry as registry_module
    from mira.registry.session_history import main

    tmp_path, path, registry, sources, transcript, _ = setup
    row = _import(tmp_path, registry, sources, transcript)
    _as_before_the_fix(registry, row["id"], SESSION)
    # Nothing set the process registry: --apply opens it from the configured location.
    registry_module.set_registry(None)
    monkeypatch.setattr(registry_module, "default_location", lambda: (None, str(path)))
    try:
        assert main(["author-names", "--apply"]) == 0
    finally:
        opened = registry_module.get_registry(create=False)
        registry_module.set_registry(None)
        if opened is not None:
            opened.db.close()
    out = json.loads(capsys.readouterr().out)
    assert (out["apply"], out["AFFECTED_ROWS"]) == (True, 1)
    assert registry.get(row["id"])["author"] == USER
