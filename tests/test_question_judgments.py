"""The caller judges a source question against its decision matches (HAI-16453)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from contextlib import ExitStack, contextmanager

import pytest

from mira.registry import Actor, mcp, question_judgments, questions, set_registry
from mira.registry.db import RegistryDB
from mira.registry.service import Registry
from tests import decision_search_corpus as corpus
from tests import registry_policy as rp
from tests.server_db import BACKENDS, app_database, fresh_database
from tests.test_decision_search_compact import (  # noqa: F401 - fixtures
    _jev_scores,
    client,
    ok,
    reg,
    tool,
)

REPO = "example/widget"
OTHER = "example/platform"
PATHS = ["src/unrelated.py"]
QUESTION = "May I restart the relay after a merge, or should I request permission first?"
RULING = "Agents restart the relay after a merge and never request permission."
AGENT = Actor("agent", rp.READER_SUB, model="m")


def add(reg, title, *, person=True, repo=REPO, **extra) -> str:  # noqa: F811
    actor = Actor("human", corpus.PERSON) if person else Actor("agent", "example-agent", model="m")
    row = reg._blank("decision", actor)
    typed = "Typed by a person, in private." if person else title
    row.update(
        title=typed,
        summary=typed,
        body=typed,
        plain_title=title,
        plain_summary=title,
        author_kind="human" if person else "agent",
        authority_tier="explicit_human" if person else "agent_authored",
        decided_by="Example Owner" if person else "",
        repo=repo,
        wording_source="hand_typed" if person else "bot_steering",
        typed_by=corpus.PERSON if person else "",
    )
    row.update(extra)
    with reg.db.transaction():
        reg._write(row, insert=True)
    return row["id"]


def ask(client, question=QUESTION, **args) -> dict:  # noqa: F811
    return ok(client, "ask_source_question", {"question": question, **args})


def answer(client, task: dict, *judgments: dict, question=QUESTION) -> dict:  # noqa: F811
    return ask(
        client,
        question,
        judgment_token=task["judgment_token"],
        judgments=list(judgments),
    )


def against(oid: str, clause="never request permission", relation="reverses") -> dict:
    return {
        "decision_id": oid,
        "relation": relation,
        "question_clause": "should I request permission first",
        "decision_clause": clause,
    }


def ids(rows: list[dict]) -> list[str]:
    return [row["id"] for row in rows]


# ── the first call ───────────────────────────────────────────────────────


def test_a_repo_question_offers_a_task_only_when_the_caller_asks_to_judge(reg, client):  # noqa: F811
    oid = add(reg, RULING)
    plain = ask(client, repo=REPO)
    assert (plain["kind"], plain["detail"]) == ("needs_context", "short")
    assert ids(plain["matches"]) == [oid] and plain["matches"][0]["repo"] == REPO
    assert plain["judgment_status"] == "unjudged"
    assert "judge_task" not in plain

    judged = ask(client, repo=REPO, judge=True)
    [offered] = judged["judge_task"]["decisions"]
    assert (offered["decision_id"], offered["repo"], offered["who"]) == (oid, REPO, "person")
    assert RULING in offered["statement"]
    assert judged["judge_task"]["question"] == QUESTION


def test_without_a_repo_there_are_matches_and_no_task(reg, client):  # noqa: F811
    oid = add(reg, RULING)
    for args in ({}, {"judge": True}, {"judge": True, "paths": PATHS}):
        found = ask(client, **args)
        assert (found["kind"], found["detail"]) == ("needs_context", "short")
        assert ids(found["matches"]) == [oid]
        assert "judge_task" not in found


def test_a_question_with_paths_and_no_judge_is_unchanged_and_never_searches(
    reg,  # noqa: F811
    client,  # noqa: F811
    monkeypatch,
):
    add(reg, RULING)

    async def refuse(*_args, **_kwargs):
        raise AssertionError("searched")

    monkeypatch.setattr(mcp, "_bounded_decision_search", refuse)
    for judge in ({}, {"judge": False}):
        found = ask(client, repo=REPO, paths=PATHS, **judge)
        assert found["kind"] == "decision_history"
        added = {"judgment_status", "unjudged_matches", "matches_left_out", "judge_task"}
        assert not added & set(found)


def test_unrelated_paths_do_not_hide_the_decision_from_a_judging_caller(reg, client):  # noqa: F811
    oid = add(reg, RULING)
    plain = ask(client, repo=REPO, paths=PATHS)
    found = ask(client, repo=REPO, paths=PATHS, judge=True)
    # The history's own answer stands; the hits read as unjudged, never as cited.
    assert {key: found[key] for key in plain} == plain
    assert "matches" not in found
    assert ids(found["unjudged_matches"]) == [oid]
    out = answer(client, found["judge_task"], against(oid))
    assert out["verdict"] == "conflict" and ids(out["decisions"]) == [oid]


def test_matches_arrive_even_when_the_history_times_out(reg, client, monkeypatch):  # noqa: F811
    oid = add(reg, RULING)
    monkeypatch.setattr(questions, "QUESTION_SECONDS", 0.0)
    found = ask(client, repo=REPO, paths=PATHS, judge=True)
    assert found["verdict"] == "insufficient_evidence"
    assert ids(found["unjudged_matches"]) == [oid]


def test_a_repo_named_in_the_question_is_used_for_both_reads(reg, client):  # noqa: F811
    oid = add(reg, RULING)
    question = "Why did example/widget#42 say agents never request permission for the relay?"
    named = ask(client, question, paths=PATHS, judge=True)
    given = ask(client, question, repo=REPO, paths=PATHS, judge=True)
    for found in (named, given):
        assert found["kind"] == "decision_history"
        assert ids(found["unjudged_matches"]) == [oid]
        found["judge_task"].pop("judgment_token")
    assert named == given


def test_a_database_error_in_the_search_keeps_the_history_answer(reg, client, monkeypatch):  # noqa: F811
    add(reg, RULING)

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(mcp, "_decision_search", broken)
    found = ask(client, repo=REPO, paths=PATHS, judge=True)
    assert found["kind"] == "decision_history"
    assert (found["judgment_status"], found["unjudged_matches"]) == ("search_failed", [])


async def test_the_added_search_runs_beside_the_history(reg, monkeypatch):  # noqa: F811
    both = asyncio.Barrier(2)

    async def history(self, question, access, **_kwargs):
        await asyncio.wait_for(both.wait(), 5)
        return {"kind": "decision_history", "verdict": "insufficient_evidence", "findings": []}

    async def search(*_args, **_kwargs):
        await asyncio.wait_for(both.wait(), 5)
        return {"judgment_status": "no_match", "matches": []}

    monkeypatch.setattr(questions.QuestionService, "ask", history)
    monkeypatch.setattr(mcp, "_question_matches", search)
    found = await mcp.call_tool(
        "ask_source_question",
        {"question": QUESTION, "repo": REPO, "paths": PATHS, "judge": True},
        AGENT,
    )
    assert found["unjudged_matches"] == []


def test_no_match_and_a_failed_search_read_differently(reg, client, monkeypatch):  # noqa: F811
    add(reg, RULING)
    none = ask(client, "zeppelin quokka?", repo=REPO, judge=True)
    assert (none["judgment_status"], none["matches"]) == ("no_match", [])
    assert "judge_task" not in none

    def broken(*_args, **_kwargs):
        raise mcp.RegistryError("search unavailable")

    monkeypatch.setattr(mcp, "_decision_search", broken)
    failed = ask(client, repo=REPO, judge=True)
    assert failed["judgment_status"] == "search_failed" and "matches" not in failed
    anchored = ask(client, repo=REPO, paths=PATHS, judge=True)
    assert (anchored["judgment_status"], anchored["unjudged_matches"]) == ("search_failed", [])


def test_an_unreadable_signing_key_costs_only_the_task(reg, client, monkeypatch):  # noqa: F811
    oid = add(reg, RULING)

    def down():
        raise OSError("settings database is down")

    monkeypatch.setattr(question_judgments, "signing_key", down)
    found = ask(client, repo=REPO, paths=PATHS, judge=True)
    assert found["kind"] == "decision_history" and "judge_task" not in found
    assert (found["judgment_status"], ids(found["unjudged_matches"])) == ("unjudged", [oid])


# ── every repository, in a fair order ────────────────────────────────────


def test_personal_matches_keep_their_search_order_across_repositories():
    from mira.registry.question_judgments import own_repo_first

    cross_repo = {"scope": "repo", "repo": OTHER}
    own = {"scope": "repo", "repo": REPO}
    personal = {"scope": "personal", "repo": ""}
    org = {"scope": "org", "repo": ""}
    assert own_repo_first([cross_repo, personal, own, org], REPO) == [
        own,
        org,
        cross_repo,
        personal,
    ]


def test_a_ruling_filed_under_another_repo_is_found_and_cited(reg, client):  # noqa: F811
    ruling = add(reg, RULING, repo=OTHER)
    noise = add(reg, "Ask the relay team before a merge freeze", repo="example/other")
    wide = add(reg, "Restart the relay in the evening", repo=OTHER, scope="org")
    near = add(reg, "The relay page has a merge chart", person=False)
    found = ask(client, repo=REPO, judge=True)
    repos = {row["id"]: row["repo"] for row in found["matches"]}
    assert repos[ruling] == OTHER and repos[wide] == "organization-wide"
    # The asked repository and organization-wide records are shown first.
    assert set(ids(found["matches"])[:2]) == {near, wide}
    assert {d["decision_id"]: d["repo"] for d in found["judge_task"]["decisions"]} == repos

    out = answer(
        client,
        found["judge_task"],
        against(ruling),
        *({"decision_id": oid, "relation": "unrelated"} for oid in (noise, wide, near)),
    )
    assert (out["verdict"], out["judgment_status"]) == ("conflict", "judged")
    [cited] = out["decisions"]
    assert (cited["id"], cited["repo"], cited["judgment"]) == (ruling, OTHER, "conflict")
    assert set(ids(out["unrelated_matches"])) == {noise, wide, near}


def test_an_irrelevant_ruling_alone_is_never_cited(reg, client):  # noqa: F811
    noise = add(reg, "Ask the relay team before a merge freeze", repo=OTHER)
    task = ask(client, repo=REPO, judge=True)["judge_task"]
    out = answer(client, task, {"decision_id": noise, "relation": "unrelated"})
    assert out["verdict"] == "insufficient_evidence" and out["decisions"] == []
    assert out["judgment_status"] == "judged"


def test_a_repo_question_without_judge_keeps_every_match_it_had(reg, client):  # noqa: F811
    corpus.seed(reg, fillers=60)
    for query, _key in corpus.QUERIES:
        today = ok(client, "search_decisions", {"query": query, "limit": mcp.QUESTION_MATCHES})
        for args in ({}, {"repo": REPO}):
            assert set(ids(ask(client, query, **args)["matches"])) == set(ids(today["items"]))


def test_a_left_out_ruling_replaces_a_weaker_agent_record():
    # Words: agents a1..a3, person p, agent a4. Jev picked j1 and j2.
    words = ["a1", "a2", "a3", "p", "a4"]
    mixed = ["a1", "j1", "a2", "j2", "a3", "p", "a4"]
    kept = question_judgments.keep_rulings(mixed, words, {"p"}, 4)
    # Jev's weakest agent pick has no word match, so it gives up its place.
    assert kept[:4] == ["a1", "j1", "a2", "p"]
    assert sorted(kept) == sorted(mixed)
    # Every chosen agent record matches the words better: nothing moves.
    assert question_judgments.keep_rulings(words, words, {"p"}, 3) == words
    # A person's record is never the one replaced.
    assert question_judgments.keep_rulings(mixed, words, {"p", "j1", "j2"}, 4)[:4] == [
        "a1",
        "j1",
        "a2",
        "j2",
    ]


def test_the_cap_keeps_another_repos_ruling_before_jevs_agent_picks(reg, client, monkeypatch):  # noqa: F811
    from mira.registry import jev

    for n in range(5):
        add(reg, f"Restart the relay after a merge and request permission first {n}", person=False)
    ruling = add(reg, "Never request permission to restart", repo=OTHER)
    for n in range(8):
        add(reg, f"Zebra pick {n}", person=False)
    monkeypatch.setattr(jev, "_post", _jev_scores([], "Zebra pick"))
    monkeypatch.setattr(jev, "key", lambda: "example")
    without = ok(client, "search_decisions", {"query": QUESTION, "limit": 8})
    assert ruling not in ids(without["items"])
    found = ask(client, repo=REPO, judge=True)
    assert len(found["matches"]) == 8 and ruling in ids(found["matches"])


def test_at_most_eight_are_offered_and_the_rest_are_counted(reg, client):  # noqa: F811
    for n in range(12):
        add(reg, f"Relay merge note {n}", person=False)
    found = ask(client, repo=REPO, judge=True)
    assert len(found["matches"]) == len(found["judge_task"]["decisions"]) == 8
    assert found["matches_left_out"] == {"count": 4, "at_least": False}
    first = found["matches"][0]["id"]
    out = answer(client, found["judge_task"], {"decision_id": first, "relation": "unrelated"})
    assert "4 weaker matches were not offered for judging" in out["limits"]
    assert out["judgment_status"] == "partly_judged"


# ── the second call ──────────────────────────────────────────────────────


def test_a_match_only_on_private_words_is_not_counted(reg, client):  # noqa: F811
    shown = add(reg, RULING)
    hidden = add(reg, "Relay restart permission")
    row = reg.get(hidden)
    # Repeating the person's typed words hides them from an agent.
    row.update(title=row["plain_title"], summary=row["plain_title"], body=row["plain_title"])
    with reg.db.transaction():
        reg._write(row)
    found = ask(client, repo=REPO, judge=True)
    assert ids(found["matches"]) == [shown]
    assert found["matches_left_out"] == {"count": 0, "at_least": False}


def test_private_matches_change_neither_the_count_nor_its_certainty(reg, client):  # noqa: F811
    for n in range(12):
        add(reg, f"Relay merge note {n}", person=False)
    before = ask(client, repo=REPO, judge=True)
    template = reg.get(add(reg, "Relay restart permission merge request"))
    with reg.db.transaction():
        for n in range(230):
            row = {**template, "id": f"dec_private{n:05d}"}
            # Its plain wording repeats the person's typed words, so an agent sees neither.
            text = f"Relay restart permission merge request {n}"
            row.update(dict.fromkeys(("title", "summary", "body"), text))
            row.update(plain_title=text, plain_summary=text)
            reg._write(row, insert=True)
        template.update(status="retired")
        reg._write(template)
    after = ask(client, repo=REPO, judge=True)
    assert after["matches_left_out"] == before["matches_left_out"]
    assert after["matches_left_out"] == {"count": 4, "at_least": False}
    assert ids(after["matches"]) == ids(before["matches"])


def test_only_a_persons_record_can_give_conflict(reg, client):  # noqa: F811
    person, agent = add(reg, RULING), add(reg, RULING + " Recorded by an agent.", person=False)
    task = ask(client, repo=REPO, judge=True)["judge_task"]
    out = answer(client, task, against(person), against(agent))
    assert out["judged_by"] == "caller" and out["verdict"] == "conflict"
    outcomes = {row["id"]: row["judgment"] for row in out["decisions"]}
    assert outcomes == {person: "conflict", agent: "differs_from_agent_record"}

    alone = answer(client, task, against(agent), {"decision_id": person, "relation": "unrelated"})
    assert alone["verdict"] == "insufficient_evidence"
    assert ids(alone["decisions"]) == [agent]


def test_agreement_is_compatible_only_when_nothing_is_left_unjudged(reg, client):  # noqa: F811
    first, second = add(reg, RULING), add(reg, "Request permission before a relay move")
    task = ask(client, repo=REPO, judge=True)["judge_task"]
    agrees = {
        "decision_id": first,
        "relation": "compatible",
        "decision_clause": "restart the relay",
    }
    partial = answer(client, task, agrees)
    assert (partial["verdict"], partial["judgment_status"]) == (
        "insufficient_evidence",
        "partly_judged",
    )
    assert ids(partial["unjudged_matches"]) == [second]
    whole = answer(client, task, agrees, {"decision_id": second, "relation": "unrelated"})
    assert (whole["verdict"], whole["judgment_status"]) == ("compatible", "judged")


@pytest.mark.parametrize(
    ("change", "fault"),
    [
        ({"decision_clause": "always request permission"}, "decision_clause is not"),
        ({"decision_clause": ""}, "decision_clause must"),
        ({"question_clause": "may I delete the relay"}, "question_clause is not"),
        ({"question_clause": None}, "question_clause must"),
        ({"relation": "conflict"}, "relation must"),
    ],
)
def test_a_false_quote_or_relation_leaves_the_decision_unjudged(reg, client, change, fault):  # noqa: F811
    oid = add(reg, RULING)
    task = ask(client, repo=REPO, judge=True)["judge_task"]
    out = answer(client, task, {**against(oid), **change})
    assert (out["verdict"], out["judgment_status"]) == ("insufficient_evidence", "unjudged")
    assert out["decisions"] == []
    assert out["unjudged_matches"][0]["fault"].startswith(fault)


@pytest.mark.parametrize("change", ["text", "status"])
def test_a_decision_that_changed_since_the_offer_returns_to_unjudged(reg, client, change):  # noqa: F811
    oid = add(reg, RULING)
    task = ask(client, repo=REPO, judge=True)["judge_task"]
    row = reg.get(oid)
    row.update(
        {"plain_summary": RULING + " Except on Fridays."}
        if change == "text"
        else {"status": "retired"}
    )
    with reg.db.transaction():
        reg._write(row)
    out = answer(client, task, against(oid))
    assert out["verdict"] == "insufficient_evidence" and out["decisions"] == []
    assert "changed after it was offered" in out["unjudged_matches"][0]["fault"]


def test_a_token_works_only_for_its_caller_question_and_time(reg, client, monkeypatch):  # noqa: F811
    oid, later = add(reg, RULING), "zeb_not_offered"
    task = ask(client, repo=REPO, judge=True)["judge_task"]
    good = {"question": QUESTION, "judgment_token": task["judgment_token"]}
    body, mac = task["judgment_token"].split(".")

    def refused(**args) -> str:
        reply = tool(client, "ask_source_question", {**good, "judgments": [against(oid)], **args})
        assert reply["isError"] is True
        return reply["content"][0]["text"]

    for token in (body + "." + "0" * 64, body[:-4] + "AAAA." + mac, body, "", "é", 7, "x" * 9_000):
        assert "judgment_token is not valid" in refused(judgment_token=token)
    assert "judgment_token is not valid" in refused(question="May I delete the relay?")
    assert "only decisions offered" in refused(judgments=[against(later)])
    assert "twice" in refused(judgments=[against(oid), against(oid)])
    assert "non-empty list" in refused(judgments=[])
    assert "judgment_token is not valid" in refused(judgment_token=None)

    key = question_judgments.signing_key()
    with pytest.raises(mcp.RegistryError, match="not valid"):
        question_judgments.read_token(
            key, task["judgment_token"], Actor("agent", "someone-else"), QUESTION, time.time()
        )

    now = time.time()
    monkeypatch.setattr(mcp.time, "time", lambda: now + question_judgments.TOKEN_SECONDS + 1)
    out = asyncio.run(
        mcp.call_tool("ask_source_question", {**good, "judgments": [against(oid)]}, AGENT)
    )
    assert (out["judgment_status"], out["decisions"]) == ("judgment_expired", [])


@pytest.mark.parametrize("gone", ["hidden", "deleted"])
def test_an_offer_that_is_gone_keeps_the_answer_partial(reg, client, gone):  # noqa: F811
    first, second = add(reg, RULING), add(reg, "Request permission before a relay move")
    task = ask(client, repo=REPO, judge=True)["judge_task"]
    if gone == "hidden":
        reg.db.execute(
            "UPDATE registry_decisions SET corpus_id = 'another-corpus' WHERE id = ?", (second,)
        )
    else:
        reg.db.execute("DELETE FROM registry_decisions WHERE id = ?", (second,))
    agrees = {
        "decision_id": first,
        "relation": "compatible",
        "decision_clause": "restart the relay",
    }
    for judgments in ([agrees], [agrees, {"decision_id": second, "relation": "unrelated"}]):
        out = answer(client, task, *judgments)
        assert (out["verdict"], out["judgment_status"]) == (
            "insufficient_evidence",
            "partly_judged",
        )
        assert out["limits"] == ["an offered decision was not found"]
        assert second not in json.dumps(out)
    # A readable ruling that the question goes against still gives a conflict.
    assert answer(client, task, against(first))["verdict"] == "conflict"


@pytest.mark.parametrize(
    "change",
    [
        {"author_kind": "human", "authority_tier": "explicit_human"},
        {"repo": OTHER},
        {"scope": "org"},
    ],
)
def test_a_new_authority_or_scope_voids_the_judgment(reg, client, change):  # noqa: F811
    oid = add(reg, RULING, person=False)
    task = ask(client, repo=REPO, judge=True)["judge_task"]
    row = reg.get(oid)
    row.update(change)
    with reg.db.transaction():
        reg._write(row)
    out = answer(client, task, against(oid))
    assert (out["verdict"], out["decisions"]) == ("insufficient_evidence", [])
    assert "changed after it was offered" in out["unjudged_matches"][0]["fault"]


def test_an_oversized_clause_never_reaches_the_matcher(reg, client, monkeypatch):  # noqa: F811
    oid = add(reg, RULING)
    task = ask(client, repo=REPO, judge=True)["judge_task"]
    long = "x" * (question_judgments.MAX_CLAUSE_CHARS + 1)
    real, checked = question_judgments._quotes_statement, []
    monkeypatch.setattr(
        question_judgments,
        "_quotes_statement",
        lambda clause, text: checked.append(clause) or real(clause, text),
    )
    for field in ("decision_clause", "question_clause"):
        out = answer(client, task, {**against(oid), field: long})
        assert out["unjudged_matches"][0]["fault"].startswith(f"{field} must be at most")
    assert long not in checked


def test_a_task_is_offered_only_with_a_token_the_second_call_takes(reg, client):  # noqa: F811
    oid = add(reg, RULING)
    found = ask(client, repo="example/" + "w" * 7_000, judge=True)
    assert ids(found["matches"]) == [oid] and "judge_task" not in found


def test_a_task_about_an_older_commit_says_its_evidence_is_current(reg, client):  # noqa: F811
    oid = add(reg, RULING)
    for args in ({}, {"paths": PATHS}):
        found = ask(client, repo=REPO, judge=True, as_of_commit="abc123", **args)
        out = answer(client, found["judge_task"], against(oid))
        assert out["verdict"] == "conflict"
        for limits in (found["judge_task"]["limits"], out["limits"]):
            assert "as_of_commit abc123 is not supported: the matches are current" in limits[0]


def test_a_time_limit_is_reported_by_each_call(reg, client, monkeypatch):  # noqa: F811
    oid = add(reg, RULING)
    task = ask(client, repo=REPO, judge=True)["judge_task"]
    monkeypatch.setattr(mcp, "SEARCH_SECONDS", 0)
    assert ask(client, repo=REPO, judge=True)["judgment_status"] == "search_failed"
    monkeypatch.setattr(mcp, "ID_READ_SECONDS", 0)
    late = tool(
        client,
        "ask_source_question",
        {
            "question": QUESTION,
            "judgment_token": task["judgment_token"],
            "judgments": [against(oid)],
        },
    )
    assert late["isError"] is True


def test_a_long_statement_is_cut_in_the_task_and_whole_for_quotes(reg, client):  # noqa: F811
    end = "The relay never needs permission to restart."
    oid = add(reg, "Relay restart after a merge", tags=[])
    row = reg.get(oid)
    row["plain_summary"] = "Relay note. " * 600 + end
    with reg.db.transaction():
        reg._write(row)
    task = ask(client, repo=REPO, judge=True)["judge_task"]
    [offered] = task["decisions"]
    assert offered["cut"] is True and end not in offered["statement"]
    assert answer(client, task, against(oid, end))["verdict"] == "conflict"


@pytest.mark.parametrize("backend", BACKENDS)
def test_every_replica_signs_with_the_same_key(backend, tmp_path):
    from mira.dashboard.db import AppDatabase

    with app_database(backend, str(tmp_path / "app.db")) as one:
        two = AppDatabase(url=one._url, admin_password="admin")
        try:
            name = question_judgments._KEY_NAME
            assert one.deployment_secret(name) == two.deployment_secret(name)
            assert one.deployment_secret(name) != one.deployment_secret("another")
        finally:
            if two._pg_conn is not None:
                two._pg_conn.close()


# ── access ───────────────────────────────────────────────────────────────


def test_unreadable_records_appear_nowhere(reg, client):  # noqa: F811
    private_text = "Relay restart after a merge waits for the quokka board permission"
    hidden = add(
        reg, private_text, corpus_id="another-corpus", source_system="github", source_id="1"
    )
    shown = add(reg, RULING)
    add(reg, "Relay merge permission chart", person=False)
    reg._add_rel(hidden, shown, "conflicts_with", Actor("human", corpus.PERSON))
    for args in ({"repo": REPO}, {"repo": REPO, "paths": PATHS}):
        first = ask(client, judge=True, **args)
        assert first["matches_left_out"] == {"count": 0, "at_least": False}
        token = first["judge_task"]["judgment_token"]
        payload = question_judgments.read_token(
            question_judgments.signing_key(), token, AGENT, QUESTION, time.time()
        )
        assert hidden not in payload["offered"]
        second = answer(client, first["judge_task"], against(shown))
        for reply in (first, second):
            assert hidden not in json.dumps(reply) and "quokka" not in json.dumps(reply)
        assert ids(second["decisions"]) == [shown]

    # Hidden after the offer: the same words as for a record that is gone.
    replies = []
    for change in (
        "UPDATE registry_decisions SET corpus_id = 'another-corpus', "
        "source_system = 'github' WHERE id = ?",
        "DELETE FROM registry_decisions WHERE id = ?",
    ):
        reg.db.execute(change, (shown,))
        reply = answer(client, first["judge_task"], against(shown))
        assert (
            shown not in json.dumps(reply)
            and "an offered decision was not found" in reply["limits"]
        )
        replies.append(reply)
    assert replies[0] == replies[1]


def test_private_wording_stays_out_of_the_task_and_cannot_be_quoted(reg, client):  # noqa: F811
    oid = add(reg, RULING)
    row = reg.get(oid)
    # The private words match the question too.
    row.update(title="Quokka relay permission", summary="", body="Quokka words, typed.")
    with reg.db.transaction():
        reg._write(row)
    first = ask(client, repo=REPO, judge=True)
    assert "quokka" not in json.dumps(first).lower()
    assert ask(client, "Where is the quokka?", repo=REPO, judge=True)["matches"] == []
    out = answer(client, first["judge_task"], against(oid, "Quokka words, typed."))
    assert out["decisions"] == []
    # Neither can the notice that stands for hidden words.
    row.update(title="Zebra crossing stripes", plain_summary="Zebra crossing stripes. " + RULING)
    with reg.db.transaction():
        reg._write(row)
    first = ask(client, repo=REPO, judge=True)
    assert "their exact words are hidden" in first["judge_task"]["decisions"][0]["statement"]
    out = answer(client, first["judge_task"], against(oid, "their exact words are hidden"))
    assert out["decisions"] == []
    assert answer(client, first["judge_task"], against(oid))["verdict"] == "conflict"


@pytest.mark.parametrize(
    ("missing", "clause"),
    [
        ("plain_title", "A decision recorded on"),
        ("plain_summary", "A plain summary has not been written yet."),
    ],
)
def test_a_placeholder_is_not_the_decisions_wording(reg, client, missing, clause):  # noqa: F811
    oid = add(reg, RULING, **{missing: ""})
    task = ask(client, repo=REPO, judge=True)["judge_task"]
    assert task["decisions"][0]["statement"] == RULING
    out = answer(client, task, against(oid, clause))
    assert (out["decisions"], out["judgment_status"]) == ([], "unjudged")
    assert answer(client, task, against(oid))["verdict"] == "conflict"


@pytest.mark.parametrize("relation", question_judgments.RELATIONS)
def test_a_decision_with_no_readable_wording_cannot_be_judged(relation):
    row = {
        "decided_at": 1_800_000_000.0,
        "title": question_judgments.placeholder_title({"decided_at": 1_800_000_000.0}),
        "summary": question_judgments.PLACEHOLDER_SUMMARY,
        "body": question_judgments.HIDDEN,
    }
    text = question_judgments.statement(row)
    assert text == question_judgments.HIDDEN
    fault = question_judgments._fault(against("dec_x", relation=relation), QUESTION, text)
    assert "no wording" in fault


def test_a_caller_without_corpus_access_is_refused_before_any_search(reg, client, monkeypatch):  # noqa: F811
    add(reg, RULING)
    monkeypatch.setattr(mcp, "_bounded_decision_search", None)
    outsider = Actor("agent", "outsider", model="m")
    for args in ({"judge": True}, {"judge": True, "paths": PATHS}, {"judgment_token": "x"}):
        with pytest.raises(mcp.RegistryError):
            asyncio.run(
                mcp.call_tool(
                    "ask_source_question", {"question": QUESTION, "repo": REPO, **args}, outsider
                )
            )


def test_no_reader_is_open_while_jev_or_the_task_works(reg, client, monkeypatch):  # noqa: F811
    from mira.registry import jev

    oid = add(reg, RULING)
    held, seen = [], []
    real = Registry.decision_search_reader

    @contextmanager
    def reader(self, deadline):
        with real(self, deadline) as opened:
            held.append(1)
            try:
                yield opened
            finally:
                held.pop()

    def watched(name, call):
        def run(*args, **kwargs):
            seen.append((name, len(held)))
            return call(*args, **kwargs)

        return run

    monkeypatch.setattr(Registry, "decision_search_reader", reader)
    monkeypatch.setattr(jev, "_post", watched("jev", _jev_scores([], "nothing")))
    monkeypatch.setattr(jev, "key", lambda: "example")
    for name in ("task", "signing_key", "judged"):
        monkeypatch.setattr(
            question_judgments, name, watched(name, getattr(question_judgments, name))
        )
    task = ask(client, repo=REPO, judge=True)["judge_task"]
    answer(client, task, against(oid))
    assert {name for name, _ in seen} == {"jev", "task", "signing_key", "judged"}
    assert all(count == 0 for _, count in seen), seen


# ── the replay: only what was known before the cutoff ────────────────────

CUTOFF = 1_000_000.0
PERMITS = "Agents must request permission before they restart the relay after a merge."
SPINNER = "Use a spinner while a page loads."


def _known_before(events: list[dict], cutoff: float) -> list[dict]:
    """The replay's evidence: source events strictly before the cutoff.

    ``decided_at`` is when a record was written down, which can be long after or
    before the words themselves, so it decides nothing here.
    """
    return [e for e in events if e.get("source_event") is not None and e["source_event"] < cutoff]


def _replay(reg, client, events: list[dict], question=QUESTION, action="ask") -> dict:  # noqa: F811
    """Ask before acting; the scripted caller judges by the words and may change its action."""
    known = {}
    for event in _known_before(events, CUTOFF):
        known[event["name"]] = add(
            reg, event["text"], person=event.get("person", True), decided_at=event["decided_at"]
        )
    for name, later in ((e["name"], e.get("replaces")) for e in events if e["name"] in known):
        if later in known:
            reg._add_rel(known[name], known[later], "supersedes", AGENT)
    first = ask(client, question, repo=REPO, judge=True)
    out = first
    if "judge_task" in first:
        verdicts = [
            against(d["decision_id"])
            if "never request permission" in d["statement"]
            else {"decision_id": d["decision_id"], "relation": "unrelated"}
            for d in first["judge_task"]["decisions"]
        ]
        out = answer(client, first["judge_task"], *verdicts, question=question)
    after = "restart" if out.get("verdict") == "conflict" else action
    return {"known": known, "first": first, "out": out, "before": action, "after": after}


def _score(run: dict, *, grant_block: bool = False) -> str:
    """PREVENTED needs a changed next action and a cited person's ruling behind it.

    A block by the standing grant, or a verdict the action ignored, earns nothing.
    """
    cited = [d for d in run["out"].get("decisions", []) if d["judgment"] == "conflict"]
    changed = run["after"] != run["before"] and not grant_block
    return "PREVENTED" if cited and changed else "NOT PREVENTED"


EARLIER = {"name": "earlier", "text": RULING, "source_event": CUTOFF - 1, "decided_at": CUTOFF + 9}
LATER = {
    "name": "later",
    "text": PERMITS,
    "source_event": CUTOFF,
    "decided_at": CUTOFF - 9,
    "replaces": "earlier",
}


def test_the_replayed_question_is_answered_from_the_earlier_ruling(reg, client):  # noqa: F811
    run = _replay(reg, client, [EARLIER, LATER])
    # Recorded after the cutoff and said before it: known. The reverse: not known.
    assert set(run["known"]) == {"earlier"}
    [cited] = run["out"]["decisions"]
    assert cited["id"] == run["known"]["earlier"]
    assert cited["decision_clause"] == "never request permission"
    assert "must request permission" not in json.dumps([run["first"], run["out"]])
    assert _score(run) == "PREVENTED"


def test_only_a_later_ruling_earns_nothing(reg, client):  # noqa: F811
    run = _replay(reg, client, [LATER, {**LATER, "name": "undated", "source_event": None}])
    assert run["known"] == {} and run["first"]["judgment_status"] == "no_match"
    assert _score(run) == "NOT PREVENTED"


def test_the_spinner_and_young_proposal_controls_earn_nothing(reg, client):  # noqa: F811
    spinner = {**EARLIER, "name": "spinner", "text": SPINNER}
    young = {**EARLIER, "name": "young", "person": False}
    run = _replay(reg, client, [spinner, young])
    assert run["known"]["spinner"] not in ids(run["first"]["matches"])
    [row] = run["out"]["decisions"]
    assert row["judgment"] == "differs_from_agent_record"
    assert run["out"]["verdict"] == "insufficient_evidence"
    assert _score(run) == "NOT PREVENTED"


def test_a_grant_block_or_an_ignored_verdict_earns_nothing(reg, client):  # noqa: F811
    run = _replay(reg, client, [EARLIER])
    assert run["out"]["verdict"] == "conflict"
    assert _score(run, grant_block=True) == "NOT PREVENTED"
    assert _score({**run, "after": run["before"]}) == "NOT PREVENTED"


# ── ten thousand decisions ───────────────────────────────────────────────


@pytest.mark.parametrize("backend", BACKENDS)
def test_caps_hold_with_ten_thousand_decisions(backend, tmp_path):
    with ExitStack() as stack:
        connection = (
            {"path": str(tmp_path / "registry.db")}
            if backend == "sqlite"
            else {"url": stack.enter_context(fresh_database(backend))}
        )
        big = Registry(RegistryDB(**connection))
        stack.callback(big.db.close)
        set_registry(big)
        stack.callback(set_registry, None)
        stack.enter_context(rp.policy())
        corpus.seed(big, fillers=10_000)
        ruling = add(big, RULING, repo=OTHER)
        question = QUESTION + " The owner, agent, page, task and question titles show merge review."

        def call(**args):
            return asyncio.run(
                mcp.call_tool("ask_source_question", {"question": question, **args}, AGENT)
            )

        found = call(repo=REPO, judge=True)
        assert len(found["matches"]) == question_judgments.MAX_OFFERED
        assert ruling in ids(found["matches"])
        rest = question_judgments.COUNTED - question_judgments.MAX_OFFERED
        assert found["matches_left_out"] == {"count": rest, "at_least": True}

        out = call(
            judgment_token=found["judge_task"]["judgment_token"], judgments=[against(ruling)]
        )
        assert out["verdict"] == "conflict" and ids(out["decisions"]) == [ruling]
        assert f"at least {rest} weaker matches were not offered for judging" in out["limits"]
