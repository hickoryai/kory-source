from __future__ import annotations

import json
import logging
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from mira.llm.kory import RouterTransportError
from mira.registry import session_history
from mira.registry.access import AccessDenied
from mira.registry.busy import RegistryBusy
from mira.registry.db import RegistryDB, WriteHeldTooLong
from mira.registry.decision_llm import ClassificationTimeout, DecisionClassifier
from mira.registry.imports import Candidate, ImportRuns
from mira.registry.model import RegistryError
from mira.registry.provenance import ProvenanceStore, QuoteMismatch
from mira.registry.service import Registry
from mira.registry.session_history import _json_bytes, digest, export_bundle, main
from mira.registry.source_importers import default_source_importers
from tests import registry_policy as rp
from tests.server_db import BACKENDS, fresh_database
from tests.test_decision_llm import FakeProvider

USER = "owner@example.com"
QUOTE = "We decided to keep the existing API."
UNAVAILABLE = [
    {"system": "offbox_session", "name": "Desktop transcripts", "reason": "No exported file"},
    {"system": "offbox_session", "name": "Mobile transcripts", "reason": "No device export"},
    {"system": "agent_memory", "name": "Memory database", "reason": "No text export"},
]


class Classifier:
    corpus_id = rp.CORPUS
    model = "example/extractor"
    fail = False
    calls = 0

    def validate_configuration(self):
        pass

    def classify(self, passages):
        self.calls += 1
        return [
            Candidate(
                p.start,
                p.start + len(QUOTE),
                "unsupported quote" if self.fail else QUOTE,
                p.section,
                "source quote",
                extractor_model=self.model,
            )
            for p in passages
            if p.text.startswith(QUOTE)
        ]


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / "registry.db"
    registry = Registry(RegistryDB(path=str(path)))
    sources = tmp_path / "sessions"
    sources.mkdir()
    transcript = sources / "sample.jsonl"
    classifier = Classifier()
    with rp.policy(rp.manifest(session_subjects=[USER])):
        yield tmp_path, path, registry, sources, transcript, classifier
    registry.db.close()


def _write(transcript: Path, *, added: str = "", branch: str = ""):
    events = [
        {"type": "text", "ts": "2026-01-02T03:04:05Z", "content": QUOTE + added},
        {"type": "tool_result", "content": "private tool payload"},
        {"type": "done"},
    ]
    transcript.write_text("\n".join(map(json.dumps, events)) + "\n")
    transcript.with_suffix(".meta.json").write_text(
        json.dumps(
            {
                "id": "session-id",
                "model": "example/session",
                "links": {"ticket": {"id": "T-1"}},
                "branch": branch,
            }
        )
    )


def _bundle(path, sources):
    export_bundle(
        path,
        user=USER,
        sources=[("kory_code_session", sources)],
        unavailable=UNAVAILABLE,
    )
    return path


def _importer(registry, bundle, classifier, **kwargs):
    return default_source_importers().create(
        "session_history",
        registry,
        {
            "user": USER,
            "bundle": bundle,
            "classifier": classifier,
            "access": rp.operator(),
            **kwargs,
        },
    )


def test_dry_run_does_not_write_or_classify(setup):
    tmp_path, path, registry, sources, transcript, classifier = setup
    _write(transcript)
    bundle = _bundle(tmp_path / "bundle", sources)
    # The database itself refuses writes on this connection.
    dry_db = RegistryDB(path=str(path), read_only=True)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            dry_db.execute("DELETE FROM registry_decisions")
        report = _importer(Registry(dry_db), bundle, classifier).run()
    finally:
        dry_db.close()
    assert report["new_revisions"] == 1
    assert report["counts"] == {
        "files_in_bundle": 1,
        "empty_files": 0,
        "files_read": 1,
        "excluded_events": 2,
        "stored_evidence": 0,
        "unavailable_stored": 0,
        "by_agent": 0,
        "passages_unresolved": 0,
        "transcripts_deferred": 0,
    }
    assert report["unavailable"] == UNAVAILABLE
    assert classifier.calls == 0
    assert registry.db.execute("SELECT 1 FROM registry_import_runs") == []
    assert all(b"private tool payload" not in file.read_bytes() for file in bundle.iterdir())


def test_apply_replay_new_revision_and_cutover(setup):
    tmp_path, _, registry, sources, transcript, classifier = setup
    _write(transcript)
    first = _bundle(tmp_path / "first", sources)
    report = _importer(registry, first, classifier).run(apply=True)
    assert report["counts"]["stored_evidence"] == report["counts"]["by_agent"] == 1
    [decision] = registry._select("source_system = 'kory_code_session'")
    assert decision["status"] == "recorded"
    assert decision["realization"] == "stated"
    assert decision["branch"] == ""
    assert decision["ticket"] == "T-1"
    assert decision["model"] == classifier.model
    assert decision["author"] != "history-import"
    evidence = ProvenanceStore(registry).evidence_for(decision["id"], rp.reader())
    [revision] = evidence["revisions"]
    assert revision["original_text"] == QUOTE
    assert revision["source_labels"] == {"branch": None, "branch_state": "unknown"}
    assert evidence["quotes"][0]["quote"] == QUOTE
    attributions = registry.db.execute(
        "SELECT role, original_model, source_session_id, occurred_at FROM registry_attributions "
        "WHERE role = 'decision_author'"
    )
    assert attributions == [("decision_author", "example/session", "session-id", 1767323045.0)]

    # A sidecar-only change does not turn the same transcript bytes into a revision.
    _write(transcript, branch="later-branch")
    same = _bundle(tmp_path / "same", sources)
    assert _importer(registry, same, classifier).run(apply=True)["counts"]["stored_evidence"] == 0
    assert classifier.calls == 1
    _write(
        transcript,
        added="\n\nThe endpoint serves existing callers.",
        branch="later-branch",
    )
    second = _bundle(tmp_path / "second", sources)
    report = _importer(registry, second, classifier).run(apply=True)
    assert report["counts"]["stored_evidence"] == 1
    assert report["counts"]["by_agent"] == 0
    evidence = ProvenanceStore(registry).evidence_for(decision["id"], rp.reader())
    assert len(evidence["revisions"]) == 1
    assert {quote["evidence_role"] for quote in evidence["quotes"]} == {"statement"}

    assert _importer(registry, second, classifier, mark_cutover=True).run(apply=True)["cutover"]
    snapshot = {
        table: registry.db.execute(f"SELECT COUNT(*) FROM registry_{table}")  # noqa: S608
        for table in (
            "objects",
            "source_revisions",
            "attributions",
            "decision_evidence",
            "import_runs",
            "sync_state",
        )
    }
    report = _importer(registry, second, classifier).run(apply=True)
    assert report["counts"]["stored_evidence"] == report["counts"]["by_agent"] == 0
    assert report["counts"]["files_read"] == 0
    for table, count in snapshot.items():
        assert registry.db.execute(f"SELECT COUNT(*) FROM registry_{table}") == count  # noqa: S608
    _write(transcript, added=" New content.")
    third = _bundle(tmp_path / "third", sources)
    with pytest.raises(RegistryError, match="cutover is complete"):
        _importer(registry, third, classifier).run(apply=True)


def test_growing_transcript_classifies_only_the_new_text(setup):
    tmp_path, _, registry, sources, transcript, _ = setup
    first = {"type": "user", "origin": "human", "content": QUOTE}
    second = {"type": "user", "origin": "human", "content": "We decided to keep the old URL."}
    transcript.write_text(json.dumps(first) + "\n")
    classified = []

    class RecordingClassifier(Classifier):
        def classify(self, passages):
            classified.append([p.text for p in passages])
            return [Candidate(p.start, p.end, p.text, p.section, "source quote") for p in passages]

    classifier = RecordingClassifier()
    _importer(registry, _bundle(tmp_path / "first", sources), classifier).run(apply=True)
    with transcript.open("a") as handle:
        handle.write(json.dumps(second) + '\n{"type":"user","content":"truncated')
    grown = _bundle(tmp_path / "grown", sources)
    assert _importer(registry, grown, classifier).run()["candidate_passages"] == 1
    result = _importer(registry, grown, classifier).run(apply=True)
    assert result["counts"]["stored_evidence"] == result["counts"]["excluded_events"] == 1
    assert classified == [[QUOTE], [second["content"]]]
    assert _importer(registry, grown, classifier).run(apply=True)["counts"]["stored_evidence"] == 0
    decisions = registry._select("source_system = 'kory_code_session'")
    assert sorted(d["body"] for d in decisions) == sorted([QUOTE, second["content"]])
    new = next(d for d in decisions if d["body"] == second["content"])
    evidence = ProvenanceStore(registry).evidence_for(new["id"], rp.reader())
    assert evidence["revisions"][0]["original_text"] == QUOTE + "\n\n" + second["content"]
    assert evidence["quotes"][0]["quote_start"] == len(QUOTE) + 2

    # A rewrite can still find a known quote and attach it to its existing row.
    transcript.write_text(json.dumps(second) + "\n" + json.dumps(first) + "\n")
    rewritten = _bundle(tmp_path / "rewritten", sources)
    _importer(registry, rewritten, classifier).run(apply=True)
    assert classified[-1] == [second["content"], QUOTE]
    assert len(registry._select("source_system = 'kory_code_session'")) == 2


@pytest.mark.parametrize("preamble", ["", "An earlier paragraph.\n\n"])
def test_growing_paragraph_keeps_its_full_quote(setup, preamble):
    tmp_path, _, registry, sources, transcript, classifier = setup
    event = {"type": "user", "origin": "human"}
    transcript.write_text(json.dumps({**event, "content": preamble + "We decided"}) + "\n")
    _importer(registry, _bundle(tmp_path / "partial", sources), classifier).run(apply=True)
    assert not registry._select("source_system = 'kory_code_session'")
    transcript.write_text(json.dumps({**event, "content": preamble + QUOTE}) + "\n")
    grown = _bundle(tmp_path / "complete", sources)
    assert _importer(registry, grown, classifier).run()["candidate_passages"] == 1
    _importer(registry, grown, classifier).run(apply=True)
    [decision] = registry._select("source_system = 'kory_code_session'")
    evidence = ProvenanceStore(registry).evidence_for(decision["id"], rp.reader())
    assert decision["body"] == evidence["quotes"][0]["quote"] == QUOTE
    assert evidence["quotes"][0]["quote_start"] == len(preamble)


def test_structured_answers_keep_full_text_and_actor_in_distinct_files(setup):
    tmp_path, _, registry, sources, transcript, classifier = setup
    brief = {"type": "user", "origin": "human", "content": QUOTE}
    elicitation = {
        "type": "elicitation_answered",
        "action": "accept",
        "content": "Private question",
    }
    events = [
        brief,
        {
            **elicitation,
            "id": "accept/one",
            "origin": "human",
            "answers": {"one": "Keep it", "two": "Use the short title", "flag": True},
        },
        {
            **elicitation,
            "id": "accept/two",
            "origin": "relay",
            "answers": {"one": "Keep it", "two": "Use the short title"},
        },
        {**elicitation, "id": "decline", "action": "decline", "origin": "human", "answers": None},
        {**elicitation, "id": "empty", "origin": "human", "answers": {"flag": True}},
        {
            **elicitation,
            "id": "relay-decline",
            "action": "decline",
            "origin": "relay",
            "answers": None,
        },
        {
            **elicitation,
            "id": "cancel",
            "action": "cancel",
            "origin": "human",
            "answers": {"one": "Skip me"},
        },
        {
            **elicitation,
            "id": "superseded",
            "superseded": True,
            "origin": "human",
            "answers": {"one": "Skip me too"},
        },
    ]
    transcript.write_text("\n".join(map(json.dumps, events)) + "\n")
    transcript.with_suffix(".meta.json").write_text(
        json.dumps({"id": "session-id", "spawnedBy": "parent", "repo": "example/project"})
    )
    bundle = _bundle(tmp_path / "answers", sources)
    files = json.loads((bundle / "manifest.json").read_text())["files"]
    main, *answers = files
    assert main["meta"]["spawned"] == "true"
    assert main["meta"]["spawned_by"] == "parent"
    assert len(answers) == 2
    assert all(
        answer["source_id"].startswith(main["source_id"] + "/answers/")
        and answer["meta"] == {"session": "session-id", "repo": "example/project"}
        for answer in answers
    )
    assert "Keep it" not in (bundle / f"{main['sha256']}.data").read_text()
    assert all(b"Private question" not in path.read_bytes() for path in bundle.iterdir())
    importer = _importer(registry, bundle, classifier)
    assert importer.run(apply=True)["counts"]["stored_evidence"] == 3
    assert importer.run(apply=True)["counts"]["stored_evidence"] == 0
    assert classifier.calls == 1
    labels = registry.db.execute(
        "SELECT source_labels FROM registry_source_revisions WHERE source_type = 'transcript'"
    )
    assert {json.loads(row[0]).get("spawned_by") for row in labels} == {"parent", None}
    decisions = registry._select("source_system = 'kory_code_session'")
    assert sorted((d["body"], d["author_kind"], d["status"], d["repo"]) for d in decisions) == [
        ("Keep it\nUse the short title", "agent", "recorded", "example/project"),
        ("Keep it\nUse the short title", "human", "recorded", "example/project"),
        (QUOTE, "agent", "recorded", "example/project"),
    ]


def test_export_folds_structured_answers_to_the_last_event_for_each_request(setup):
    tmp_path, _, _, sources, transcript, _ = setup
    first = {"type": "elicitation_answered", "id": "request", "origin": "human", "action": "accept"}
    first["answers"] = {"title": "Original title"}
    corrected = {**first, "answers": {"title": "Corrected title"}}
    transcript.write_text(json.dumps(first) + "\n" + json.dumps(corrected) + "\n")
    bundle = _bundle(tmp_path / "corrected", sources)
    _, answer = json.loads((bundle / "manifest.json").read_text())["files"]
    exported = json.loads((bundle / f"{answer['sha256']}.data").read_text())
    assert exported["content"] == "Corrected title"

    for name, close in [
        ("canceled", {"action": "cancel"}),
        ("empty", {"answers": {}}),
        ("superseded", {"superseded": True}),
    ]:
        transcript.write_text(
            json.dumps(corrected) + "\n" + json.dumps({**corrected, **close}) + "\n"
        )
        bundle = _bundle(tmp_path / name, sources)
        [main] = json.loads((bundle / "manifest.json").read_text())["files"]
        assert main["source_id"].endswith(".jsonl")


def test_policy_missing_subject_denies_before_bundle_read(setup):
    tmp_path, _, registry, _, _, classifier = setup
    with rp.policy(), pytest.raises(AccessDenied, match="subject is not admitted"):
        _importer(registry, tmp_path / "missing", classifier).run()


def test_bad_quote_rolls_back_file_and_checkpoint(setup):
    tmp_path, _, registry, sources, transcript, classifier = setup
    _write(transcript)
    bundle = _bundle(tmp_path / "bundle", sources)
    classifier.fail = True
    with pytest.raises(QuoteMismatch):
        _importer(registry, bundle, classifier).run(apply=True)
    assert registry.db.execute("SELECT 1 FROM registry_source_revisions") == []
    assert registry.db.execute("SELECT status, checkpoint FROM registry_import_runs") == [
        ("incomplete", "")
    ]
    classifier.fail = False
    report = _importer(registry, bundle, classifier).run(apply=True)
    assert report["counts"]["by_agent"] == 1
    [(status, checkpoint)] = registry.db.execute(
        "SELECT status, checkpoint FROM registry_import_runs"
    )
    assert status == "complete"
    assert json.loads(checkpoint)["evidence_id"]


def test_distinct_memory_roots_and_markdown_only(setup):
    tmp_path, _, registry, _, _, classifier = setup
    sources = []
    for project in ("project-a", "project-b"):
        memory = tmp_path / project / "memory"
        memory.mkdir(parents=True)
        (memory / "MEMORY.md").write_text(f"{QUOTE} Project: {project}")
        (memory / "state.sqlite").write_text("excluded by file type")
        sources.append(("agent_memory", memory))
    bundle = tmp_path / "memory-bundle"
    assert export_bundle(bundle, user=USER, sources=sources, unavailable=[])["files_read"] == 2
    report = _importer(registry, bundle, classifier).run(apply=True)
    assert report["counts"]["stored_evidence"] == 2
    assert {row["source_system"] for row in registry._select(kind="decision")} == {"agent_memory"}


def test_unavailable_source_revisions_are_empty_and_replay_is_a_noop(setup):
    tmp_path, _, registry, sources, _, classifier = setup
    bundle = _bundle(tmp_path / "bundle", sources)
    report = _importer(registry, bundle, classifier).run(apply=True)
    assert report["counts"]["unavailable_stored"] == len(UNAVAILABLE)
    assert report["counts"]["stored_evidence"] == 0
    assert classifier.calls == 0
    rows = registry.db.execute(
        "SELECT source_system, source_labels, availability, original_text, payload, corpus_id "
        "FROM registry_source_revisions"
    )
    assert {
        (system, json.loads(labels)["name"], json.loads(labels)["reason"])
        for system, labels, *_ in rows
    } == {(entry["system"], entry["name"], entry["reason"]) for entry in UNAVAILABLE}
    assert all(row[2:] == ("unavailable", "", "{}", rp.CORPUS) for row in rows)
    assert (
        _importer(registry, bundle, classifier).run(apply=True)["counts"]["unavailable_stored"] == 0
    )
    assert registry.db.execute("SELECT COUNT(*) FROM registry_import_runs") == [(1,)]


def test_text_identity_ignores_renames_and_tool_changes_after_cutover(setup):
    tmp_path, _, registry, sources, transcript, classifier = setup
    _write(transcript)
    copy = sources / "copy.jsonl"
    copy.write_bytes(transcript.read_bytes())
    first = _bundle(tmp_path / "first", sources)
    preview = _importer(registry, first, classifier).run()
    assert preview["new_revisions"] == 1
    assert preview["counts"]["files_read"] == 2
    report = _importer(registry, first, classifier, mark_cutover=True).run(apply=True)
    assert report["cutover"]
    assert report["counts"]["stored_evidence"] == 1

    # One renamed copy and another copy whose tool result changed.
    copy.unlink()
    transcript.rename(sources / "renamed.jsonl")
    (sources / "other.jsonl").write_text(
        (sources / "renamed.jsonl")
        .read_text()
        .replace("private tool payload", "changed tool result")
    )
    second = _bundle(tmp_path / "second", sources)
    importer = _importer(registry, second, classifier)
    assert importer.run()["new_revisions"] == 0
    report = importer.run(apply=True)
    assert report["cutover"]
    assert report["counts"]["files_read"] == report["counts"]["stored_evidence"] == 0
    assert classifier.calls == 1
    assert registry.db.execute(
        "SELECT COUNT(*) FROM registry_source_revisions WHERE availability = 'available'"
    ) == [(1,)]


@pytest.mark.parametrize("failure", ["timeout", "invalid_json"])
def test_apply_defers_only_unresolved_transcript_and_resumes(setup, monkeypatch, capsys, failure):
    tmp_path, _, registry, sources, transcript, _ = setup
    _write(transcript, added=" We use the pending layout because it fits.")
    _write(sources / "second.jsonl", added=" We use the ready layout because it fits.")
    bundle = _bundle(tmp_path / "bundle", sources)

    class SlowProvider(FakeProvider):
        slow = True

        async def respond(self, request):
            if self.slow and "pending layout" in request["body"]["prompt"]:
                if failure == "timeout":
                    raise RouterTransportError("worker timed out", kind="timeout")
                return {"actual_model": "test/available", "text": "private model reply"}
            return await super().respond(request)

    provider = SlowProvider(served_model="test/available")
    classifier = DecisionClassifier(
        registry,
        corpus_id=rp.CORPUS,
        model="test/pinned",
        provider=provider,
        allow_model_fallback=True,
    )
    monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", rp.OPERATOR)
    monkeypatch.setattr("mira.registry.get_registry", lambda: registry)
    monkeypatch.setattr(
        "mira.registry.decision_llm.default_classifier", lambda *_args, **_kwargs: classifier
    )
    args = ["import", "--user", USER, "--bundle", str(bundle), "--apply", "--mark-cutover"]
    assert main(args) == 0
    output = capsys.readouterr()
    report = json.loads(output.out)
    assert report["counts"]["passages_unresolved"] == 1
    assert report["counts"]["transcripts_deferred"] == 1
    assert report["counts"]["stored_evidence"] == 1
    assert report["cutover"] is False
    if failure == "timeout":
        assert report["failure"]["class"] == ClassificationTimeout.__name__
        assert "worker timed out" in output.err
    else:
        assert report["failure"]["class"] == "InvalidClassificationResponse"
        assert "invalid JSON response [response redacted]" in output.err
        assert "private model reply" not in output.out + output.err
    [decision] = registry._select("source_system = 'kory_code_session'")
    assert decision["model"] == "test/available"
    assert decision["plain_title"] == "Keep the format people can use"
    assert decision["plain_summary"] == "Use a layout that works with the older format."
    run_id = classifier.import_run_id
    run = ImportRuns(registry).get(run_id)
    assert run["status"] == "incomplete"
    assert run["coverage"]["transcripts_deferred"] == 1

    provider.slow = False
    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["counts"]["transcripts_deferred"] == 0
    assert report["counts"]["stored_evidence"] == 1
    assert report["cutover"] is True
    assert classifier.import_run_id == run_id
    assert ImportRuns(registry).get(run_id)["status"] == "complete"


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (sqlite3.OperationalError, "session history database operation failed"),
        ("postgres", "session history database operation failed"),
        (
            RuntimeError,
            "session history operation failed (RuntimeError): SELECT secret FROM [redacted]",
        ),
        (AccessDenied, "session history import denied by corpus policy"),
    ],
)
def test_cli_database_and_access_errors_hide_details(setup, monkeypatch, capsys, failure, message):
    monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", rp.OPERATOR)

    if failure == "postgres":
        failure = pytest.importorskip("psycopg").DatabaseError

    def fail():
        raise failure("SELECT secret FROM /private/transcript")

    monkeypatch.setattr("mira.registry.get_registry", fail)
    with pytest.raises(SystemExit) as exit_info:
        main(["import", "--user", USER, "--bundle", str(setup[0]), "--apply"])
    assert exit_info.value.code == 1
    assert capsys.readouterr().err == message + "\n"


def test_cli_failure_names_transcript_and_cause_with_secrets_redacted(setup, monkeypatch, capsys):
    tmp_path, _, registry, sources, transcript, _ = setup
    _write(transcript)
    _write(sources / "second.jsonl", added=" A second session.")
    bundle = _bundle(tmp_path / "bundle", sources)

    class FailsOnSecond(Classifier):
        def classify(self, passages):
            if self.calls == 1:
                try:
                    raise ValueError(
                        "worker rejected HTTP 403 Authorization: Bearer example-private-token"
                    )
                except ValueError as exc:
                    raise RuntimeError(
                        "classifier transport failed with POSTGRES_PASSWORD=another-private-token"
                    ) from exc
            return super().classify(passages)

    monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", rp.OPERATOR)
    monkeypatch.setattr("mira.registry.get_registry", lambda: registry)
    monkeypatch.setattr(
        "mira.registry.decision_llm.default_classifier", lambda *_args, **_kwargs: FailsOnSecond()
    )
    with pytest.raises(SystemExit) as exit_info:
        main(["import", "--user", USER, "--bundle", str(bundle), "--apply"])
    assert exit_info.value.code == 1
    output = capsys.readouterr()
    assert "private-token" not in output.out + output.err
    report = json.loads(output.out)
    assert report["counts"]["stored_evidence"] == 1
    assert report["failure"] == {
        "class": "RuntimeError",
        "message": "classifier transport failed with [redacted]",
        "cause": {"class": "ValueError", "message": "worker rejected HTTP 403 [redacted]"},
        "transcript": 2,
        "transcript_total": 2,
        "stage": "classify",
    }
    assert output.err == (
        "session history operation failed at transcript 2 of 2 during classify (RuntimeError): "
        "classifier transport failed with [redacted]. Caused by ValueError: worker rejected HTTP 403 [redacted]\n"
    )
    assert registry.db.execute(
        "SELECT COUNT(*) FROM registry_source_revisions WHERE availability = 'available'"
    ) == [(1,)]
    # The run keeps the same cause, so a scheduled sweep is diagnosable from the database.
    [(status, errors)] = registry.db.execute(
        "SELECT status, errors FROM registry_import_runs WHERE source_system = 'session_history'"
    )
    assert status == "incomplete"
    assert "private-token" not in errors
    [error] = json.loads(errors)
    stated, _, source = error.partition(" (source ")
    assert stated == (
        "session history operation interrupted at transcript 2 of 2 during classify "
        "(RuntimeError): classifier transport failed with [redacted]. Caused by ValueError: "
        "worker rejected HTTP 403 [redacted]"
    )
    assert source.endswith("/second.jsonl)")


def test_empty_bundle_cannot_mark_cutover(setup, monkeypatch, capsys):
    tmp_path, _, registry, sources, _, _ = setup
    bundle = _bundle(tmp_path / "bundle", sources)
    monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", rp.OPERATOR)
    monkeypatch.setattr("mira.registry.get_registry", lambda: registry)
    with pytest.raises(SystemExit) as exit_info:
        main(["import", "--user", USER, "--bundle", str(bundle), "--apply", "--mark-cutover"])
    assert exit_info.value.code == 1
    assert capsys.readouterr().err == "marking cutover requires at least one file\n"
    assert registry.db.execute("SELECT 1 FROM registry_sync_state") == []
    assert registry.db.execute("SELECT 1 FROM registry_import_runs") == []


def test_cutover_refuses_new_unavailable_source_revisions(setup):
    tmp_path, _, registry, sources, transcript, classifier = setup
    _write(transcript)
    first = _bundle(tmp_path / "first", sources)
    assert _importer(registry, first, classifier, mark_cutover=True).run(apply=True)["cutover"]

    second = tmp_path / "second"
    export_bundle(
        second,
        user=USER,
        sources=[("kory_code_session", sources)],
        unavailable=[
            *UNAVAILABLE,
            {"system": "offbox_session", "name": "Another source", "reason": "No export"},
        ],
    )
    importer = _importer(registry, second, classifier)
    for apply in (False, True):
        with pytest.raises(RegistryError, match="cutover is complete"):
            importer.run(apply=apply)
    assert registry.db.execute("SELECT COUNT(*) FROM registry_source_revisions") == [(4,)]
    assert registry.db.execute("SELECT COUNT(*) FROM registry_import_runs") == [(1,)]


def test_failed_export_can_retry_at_same_path(tmp_path):
    source = tmp_path / "memory"
    source.mkdir()
    (source / "a.md").write_text(QUOTE)
    bad_file = source / "b.md"
    bad_file.write_bytes(b"invalid memory\x00")
    bundle = tmp_path / "bundle"
    options = {"user": USER, "sources": [("agent_memory", source)], "unavailable": []}
    with pytest.raises(RegistryError, match="contains a NUL"):
        export_bundle(bundle, **options)
    assert not bundle.exists()
    bad_file.write_text("The source reads the existing file.")
    assert export_bundle(bundle, **options)["files_read"] == 2
    assert (bundle / "manifest.json").is_file()


def test_tool_only_transcript_is_reported_empty_and_cannot_mark_cutover(setup, monkeypatch, capsys):
    tmp_path, _, registry, sources, transcript, classifier = setup
    transcript.write_text(json.dumps({"type": "tool_result", "content": "synthetic output"}) + "\n")
    bundle = tmp_path / "bundle"
    export = export_bundle(
        bundle, user=USER, sources=[("kory_code_session", sources)], unavailable=[]
    )
    assert export["empty_files"] == 1
    mark = _importer(registry, bundle, classifier, mark_cutover=True)
    with pytest.raises(RegistryError, match="with importable text"):
        mark.run(apply=True)
    report = _importer(registry, bundle, classifier).run(apply=True)
    assert report["cutover"] is False
    assert report["counts"]["empty_files"] == report["counts"]["excluded_events"] == 1
    assert report["counts"]["stored_evidence"] == classifier.calls == 0

    monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", rp.OPERATOR)
    monkeypatch.setattr("mira.registry.get_registry", lambda: registry)
    with pytest.raises(SystemExit) as exit_info:
        main(["import", "--user", USER, "--bundle", str(bundle), "--apply", "--mark-cutover"])
    assert exit_info.value.code == 1
    assert (
        capsys.readouterr().err
        == "marking cutover requires at least one file with importable text\n"
    )
    for table in ("source_revisions", "sync_state", "import_runs"):
        assert registry.db.execute(f"SELECT 1 FROM registry_{table}") == []  # noqa: S608


class OpeningClassifier(Classifier):
    """Every passage that opens with "We decided" is one quote: its first sentence."""

    def classify(self, passages):
        self.calls += 1
        found = []
        for p in passages:
            if p.text.startswith("We decided"):
                quote = p.text[: p.text.index(".") + 1]
                found.append(
                    Candidate(
                        p.start,
                        p.start + len(quote),
                        quote,
                        p.section,
                        "source quote",
                        extractor_model=self.model,
                    )
                )
        return found


TOKENS = " Read ALARMS/MONITORS, send application/json, and edit `src/app.py`."


def _write_events(transcript: Path, events: list[dict], **meta):
    transcript.write_text("\n".join(map(json.dumps, events)) + "\n")
    transcript.with_suffix(".meta.json").write_text(json.dumps({"id": "session-id", **meta}))


def _decisions(registry):
    return {row["body"]: row for row in registry._select("source_system = 'kory_code_session'")}


@pytest.mark.parametrize(
    ("meta", "repo"),
    [
        ({"repo": "example/widget"}, "example/widget"),
        ({"repo": "example.dev/widget.py"}, "example.dev/widget.py"),
        ({}, ""),
        ({"repo": "not a repo"}, ""),
        ({"repo": "./widget"}, ""),
        ({"repo": "../widget"}, ""),
        ({"repo": "example/."}, ""),
        ({"repo": "example/.."}, ""),
    ],
)
def test_session_repo_comes_from_the_sidecar_never_from_text(setup, meta, repo):
    tmp_path, _, registry, sources, transcript, _ = setup
    _write_events(
        transcript,
        [{"type": "user", "origin": "human", "content": "We decided to page on alarms." + TOKENS}],
        **meta,
    )
    _importer(registry, _bundle(tmp_path / "b", sources), OpeningClassifier()).run(apply=True)
    [decision] = _decisions(registry).values()
    assert decision["repo"] == repo
    assert decision["scope"] == ("repo" if repo else "org")
    anchors = registry.db.execute("SELECT repo, path FROM registry_anchors")
    assert anchors == [(repo, "src/app.py")]


def test_relay_and_spawn_brief_text_is_never_a_human_decision(setup):
    tmp_path, _, registry, sources, transcript, _ = setup
    _write_events(
        transcript,
        [
            # A coordinator brief logged before the relay tagged it.
            {
                "type": "user",
                "origin": "human",
                "content": "We decided the brief is binding." + TOKENS,
            },
            {"type": "user", "origin": "relay", "content": "We decided a relay nudge counts."},
            {"type": "user", "origin": "human", "content": "We decided the owner can approve."},
        ],
        spawnedBy="parent-session",
    )
    _importer(registry, _bundle(tmp_path / "b", sources), OpeningClassifier()).run(apply=True)
    rows = _decisions(registry)
    for body in ("We decided the brief is binding.", "We decided a relay nudge counts."):
        row = rows[next(key for key in rows if key.startswith(body.split(".")[0]))]
        assert (row["author_kind"], row["authority_tier"], row["status"]) == (
            "agent",
            "agent_authored",
            "recorded",
        )
    owner = rows["We decided the owner can approve."]
    assert (owner["author_kind"], owner["authority_tier"], owner["status"]) == (
        "human",
        "explicit_human",
        "recorded",
    )


def test_unspawned_first_human_event_stays_a_human_decision(setup):
    tmp_path, _, registry, sources, transcript, _ = setup
    _write_events(
        transcript, [{"type": "user", "origin": "human", "content": "We decided to ship weekly."}]
    )
    _importer(registry, _bundle(tmp_path / "b", sources), OpeningClassifier()).run(apply=True)
    [row] = _decisions(registry).values()
    assert (row["author_kind"], row["status"]) == ("human", "recorded")


def test_invalid_plain_pair_does_not_discard_hand_typed_decision_or_derivative(setup):
    class CopyingClassifier(OpeningClassifier):
        def classify(self, passages):
            return [
                replace(
                    candidate,
                    statement="Follow the violet harbor lantern protocol.",
                    rationale="The violet harbor lantern protocol is already in use.",
                    plain_title="Keep the existing process",
                    plain_summary="Continue the violet harbor lantern protocol.",
                )
                for candidate in super().classify(passages)
            ]

    tmp_path, _, registry, sources, transcript, _ = setup
    original = "We decided to ship weekly."
    _write_events(transcript, [{"type": "user", "origin": "human", "content": original}])
    classifier = CopyingClassifier()
    result = _importer(registry, _bundle(tmp_path / "b", sources), classifier).run(apply=True)

    rows = _decisions(registry)
    assert rows[original]["author_kind"] == "human"
    assert rows["Follow the violet harbor lantern protocol."]["author_kind"] == "agent"
    assert all(row["plain_title"] == row["plain_summary"] == "" for row in rows.values())
    assert result["counts"].get("extraction_errors", 0) == 0
    assert classifier.calls == 1


def test_new_transcript_revision_preserves_operator_plain_wording(setup):
    from mira.registry.decision_backfill import set_plain

    class PlainClassifier(OpeningClassifier):
        def classify(self, passages):
            return [
                replace(candidate, plain_title="Release cadence", plain_summary="Ship each week.")
                for candidate in super().classify(passages)
            ]

    tmp_path, _, registry, sources, transcript, _ = setup
    original = "We decided to ship weekly."
    first = {"type": "user", "origin": "human", "content": original}
    _write_events(transcript, [first])
    _importer(registry, _bundle(tmp_path / "first", sources), OpeningClassifier()).run(apply=True)
    [decision] = _decisions(registry).values()
    operator_pair = {"plain_title": "Weekly releases", "plain_summary": "Release every week."}
    set_plain(registry, rp.operator(), decision["id"], operator_pair)

    _write_events(transcript, [first, first | {"content": original + " That is our plan."}])
    classifier = PlainClassifier()
    result = _importer(registry, _bundle(tmp_path / "second", sources), classifier).run(apply=True)

    assert classifier.calls == 1
    assert result["counts"]["stored_evidence"] == result["counts"]["duplicate_candidates"] == 1
    [replayed] = _decisions(registry).values()
    assert replayed["id"] == decision["id"]
    assert {key: replayed[key] for key in operator_pair} == operator_pair


def test_an_offered_option_is_a_prompt_answer_and_typed_text_is_the_persons_own(setup):
    """HAI-15390: only a picked option is readable by all; a typed answer is hand-typed."""
    from mira.registry.wording import HAND_TYPED, PROMPT_ANSWER

    tmp_path, _, registry, sources, transcript, classifier = setup
    schema = {
        "type": "object",
        "properties": {
            "plan": {"type": "string", "enum": ["Ship it", "Wait a week"]},
            "notes": {"type": "string"},
        },
    }
    answered = {"type": "elicitation_answered", "action": "accept", "origin": "human"}
    events = [
        # An offered option, picked.
        {**answered, "id": "pick", "requestedSchema": schema, "answers": {"plan": "Ship it"}},
        # Free text typed into the "Other" field of the same question.
        {
            **answered,
            "id": "other",
            "requestedSchema": schema,
            "answers": {"plan": "Ship it after the audit"},
        },
        # A free-text field.
        {**answered, "id": "notes", "requestedSchema": schema, "answers": {"notes": "Audit first"}},
        # No schema stored: nothing shows it was an offered option.
        {**answered, "id": "bare", "answers": {"plan": "Wait a week"}},
    ]
    transcript.write_text("\n".join(map(json.dumps, events)) + "\n")
    transcript.with_suffix(".meta.json").write_text(json.dumps({"id": "session-id"}))
    bundle = _bundle(tmp_path / "options", sources)
    _importer(registry, bundle, classifier).run(apply=True)
    found = {
        d["body"]: (d["wording_source"], d["typed_by"])
        for d in registry._select("source_system = 'kory_code_session'")
    }
    assert found == {
        "Ship it": (PROMPT_ANSWER, ""),
        "Ship it after the audit": (HAND_TYPED, USER),
        "Audit first": (HAND_TYPED, USER),
        "Wait a week": (HAND_TYPED, USER),
    }


HANDOFF = (
    "[router: candidate=example/planner, phase=implementation]\n"
    "[planner-handoff] The user accepted the plan. Continue from the plan just presented."
)


def test_planner_handoff_is_relay_text_whatever_its_origin_says(setup):
    """HAI-15520: the relay writes planner handoffs; a router header alone is not the relay's."""
    tmp_path, _, registry, sources, transcript, _ = setup
    _write_events(
        transcript,
        [
            {"type": "user", "origin": "human", "content": "We decided to plan the export."},
            {
                "type": "user",
                "origin": "human",
                "content": HANDOFF + "\n\nWe decided the handoff is binding.",
            },
            {
                "type": "user",
                "origin": "human",
                "content": "[router: switch=example/agent]\n\nWe decided to hold the release.",
            },
            {
                "type": "user",
                "origin": "human",
                "content": "We decided a quoted [planner-handoff] tag stays mine.",
            },
        ],
    )
    _importer(registry, _bundle(tmp_path / "b", sources), OpeningClassifier()).run(apply=True)
    kinds = {body: row["author_kind"] for body, row in _decisions(registry).items()}
    assert kinds == {
        "We decided to plan the export.": "human",
        "We decided the handoff is binding.": "agent",
        "We decided to hold the release.": "human",
        "We decided a quoted [planner-handoff] tag stays mine.": "human",
    }


def test_old_child_brief_logged_as_human_imports_as_agent_text(setup):
    """HAI-15520: a child transcript from before 2026-12-06 logged its brief ``origin: human``."""
    tmp_path, _, registry, sources, transcript, _ = setup
    _write_events(
        transcript,
        [
            {
                "type": "user",
                "origin": "human",
                "ts": "2026-12-03T10:00:00Z",
                "content": "[router: phase=planning]\n[kory-code] Authority. Your ticket body.\n\n"
                "We decided this child owns exactly artifact one.",
            },
            {"type": "text", "content": "Working on it."},
        ],
        spawnedBy="parent-session",
    )
    _importer(registry, _bundle(tmp_path / "b", sources), OpeningClassifier()).run(apply=True)
    [row] = _decisions(registry).values()
    assert (row["author_kind"], row["authority_tier"]) == ("agent", "agent_authored")


def _origin_only_author(self, span, start=None, end=None):
    """The author rule before HAI-15048 and HAI-15520: the origin tag alone."""
    from mira.registry.attribution import Attribution

    author = Attribution("decision_author", self.revision.evidence_id)
    if span:
        if span.kind == "text":
            author.set("actor_kind", "bot", "stated", pointer="event.type")
        elif span.origin in ("human", "relay"):
            kind = "human" if span.origin == "human" else "automation"
            author.set("actor_kind", kind, "stated", pointer="event.origin")
    self._session_fields(author, include_model=bool(span and span.kind == "text"))
    return author


def _reattribute(registry, bundle, *, apply=False):
    from mira.registry.session_reattribution import SessionReattribution

    return SessionReattribution(registry, access=rp.operator(), user=USER, bundle=bundle).run(
        apply=apply
    )


def test_reattribute_relabels_only_agent_text_an_old_importer_stored_as_a_person(
    setup, monkeypatch
):
    from mira.registry.model import Actor
    from mira.registry.session_history import BundleFile

    tmp_path, _, registry, sources, transcript, _ = setup
    events = [
        {
            "type": "user",
            "origin": "human",
            "content": "We decided the brief is binding.\n\nWe decided the brief is reviewed.",
        },
        {"type": "user", "origin": "human", "content": "We decided the owner can approve."},
        {
            "type": "user",
            "origin": "human",
            "content": HANDOFF + "\n\nWe decided the handoff is binding.",
        },
    ]
    _write_events(transcript, events, spawnedBy="parent-session")
    with monkeypatch.context() as patch:
        patch.setattr(BundleFile, "author", _origin_only_author)
        _importer(registry, _bundle(tmp_path / "old", sources), OpeningClassifier()).run(apply=True)
    rows = _decisions(registry)
    assert {row["author_kind"] for row in rows.values()} == {"human"}
    # A person reviewed one record since import; the repair leaves it to them.
    reviewed = registry.get(rows["We decided the brief is reviewed."]["id"])
    registry._lifecycle(reviewed, "reviewed", Actor("human", USER))

    # The transcript grew after the old import; the stored revision is its prefix.
    _write_events(
        transcript,
        [*events, {"type": "user", "origin": "human", "content": "Thanks."}],
        spawnedBy="parent-session",
    )
    bundle = _bundle(tmp_path / "new", sources)
    before = registry.db.execute("SELECT COUNT(*) FROM registry_decision_versions")
    dry = _reattribute(registry, bundle)
    assert registry.db.execute("SELECT COUNT(*) FROM registry_decision_versions") == before
    assert dry["AFFECTED_ROWS"] == 2
    assert dict(dry["by_rule"]) == {"spawn_brief": 1, "relay_directive": 1}
    assert dry["counts"]["records_kept_human"] == 1
    assert dry["counts"]["records_reviewed_skip"] == 1
    assert {change["previous"]["authority_tier"] for change in dry["changes"]} == {"explicit_human"}
    # Each record left alone is listed with why.
    owner = rows["We decided the owner can approve."]
    [evidence] = registry.db.execute(
        "SELECT evidence_id, quote_start FROM registry_decision_evidence WHERE object_id = ?",
        (owner["id"],),
    )
    assert dry["kept_human"] == [
        {
            "id": owner["id"],
            "rule": "human_origin",
            "evidence_id": evidence[0],
            "quote_start": int(evidence[1]),
        }
    ]
    assert dry["reviewed_skip"] == [reviewed["id"]]
    assert (dry["not_in_bundle"], dry["counts"]["records_not_in_bundle"]) == ([], 0)

    applied = _reattribute(registry, bundle, apply=True)
    assert [c["id"] for c in applied["changes"]] == [c["id"] for c in dry["changes"]]
    rows = _decisions(registry)
    for body in ("We decided the brief is binding.", "We decided the handoff is binding."):
        row = rows[body]
        assert (row["author_kind"], row["authority_tier"], row["decision_revision"]) == (
            "agent",
            "agent_authored",
            2,
        )
        kinds = registry.db.execute(
            "SELECT actor_kind FROM registry_attributions"
            " WHERE role = 'decision_author' AND object_id = ?",
            (row["id"],),
        )
        assert kinds == [("automation",)]
    for body in ("We decided the owner can approve.", "We decided the brief is reviewed."):
        assert (rows[body]["author_kind"], rows[body]["authority_tier"]) == (
            "human",
            "explicit_human",
        )
    again = _reattribute(registry, bundle, apply=True)
    assert again["AFFECTED_ROWS"] == 0


def test_reattribute_leaves_records_it_cannot_verify(setup, monkeypatch):
    from mira.registry.session_history import BundleFile

    tmp_path, _, registry, sources, transcript, _ = setup
    _write_events(
        transcript,
        [{"type": "user", "origin": "human", "content": "We decided the brief is binding."}],
        spawnedBy="parent-session",
    )
    with monkeypatch.context() as patch:
        patch.setattr(BundleFile, "author", _origin_only_author)
        _importer(registry, _bundle(tmp_path / "old", sources), OpeningClassifier()).run(apply=True)
    # The transcript's stored text no longer starts the bundle's text.
    _write_events(
        transcript,
        [{"type": "user", "origin": "human", "content": "We decided something else."}],
        spawnedBy="parent-session",
    )
    out = _reattribute(registry, _bundle(tmp_path / "new", sources), apply=True)
    assert out["AFFECTED_ROWS"] == 0
    assert out["counts"]["transcripts_unmatched"] == 1
    assert out["counts"]["revisions_unreproduced"] == 1
    # The record cites the session, so it is checked and reported, not skipped.
    [row] = _decisions(registry).values()
    assert out["counts"]["records_checked"] == out["counts"]["records_unverified"] == 1
    assert out["unverified"] == [{"id": row["id"], "reason": "revision_not_reproduced"}]
    assert (row["author_kind"], row["authority_tier"], row["decision_revision"]) == (
        "human",
        "explicit_human",
        1,
    )


@pytest.mark.parametrize("grown", [False, True])
def test_reattribute_checks_records_a_bundle_from_another_folder_reproduces(
    setup, monkeypatch, grown
):
    """A source id names its export folder; a later bundle from another folder still matches."""
    from mira.registry.session_history import BundleFile

    tmp_path, _, registry, _, _, _ = setup
    box = tmp_path / "box" / "sessions"
    stage = tmp_path / "stage" / "sessions"
    box.mkdir(parents=True)
    stage.mkdir(parents=True)
    events = [
        {"type": "user", "origin": "human", "content": "We decided the brief is binding."},
        {"type": "user", "origin": "human", "content": "We decided the owner can approve."},
        {
            "type": "user",
            "origin": "human",
            "content": HANDOFF + "\n\nWe decided the handoff is binding.",
        },
    ]
    _write_events(box / "sample.jsonl", events, spawnedBy="parent-session")
    with monkeypatch.context() as patch:
        patch.setattr(BundleFile, "author", _origin_only_author)
        _importer(registry, _bundle(tmp_path / "old", box), OpeningClassifier()).run(apply=True)
    rows = _decisions(registry)
    assert {row["author_kind"] for row in rows.values()} == {"human"}
    # Each record cites its session event revision: session:<id>#ev_<revision>:<start>-<end>.
    assert all(row["source_url"].startswith("session:session-id#ev_") for row in rows.values())

    if grown:
        events = [*events, {"type": "user", "origin": "human", "content": "Thanks."}]
    _write_events(stage / "sample.jsonl", events, spawnedBy="parent-session")
    bundle = _bundle(tmp_path / "new", stage)
    stored = {
        source_id.split("/")[1]
        for (source_id,) in registry.db.execute(
            "SELECT source_id FROM registry_source_revisions WHERE source_type = 'transcript'"
        )
    }
    manifest = json.loads((bundle / "manifest.json").read_text())
    assert stored.isdisjoint(entry["source_id"].split("/")[0] for entry in manifest["files"])

    out = _reattribute(registry, bundle, apply=True)
    assert out["counts"]["transcripts_unmatched"] == 0
    assert (out["counts"]["revisions_matched"], out["counts"]["records_checked"]) == (1, 3)
    assert dict(out["by_rule"]) == {"spawn_brief": 1, "relay_directive": 1}
    assert out["counts"]["records_kept_human"] == 1
    assert out["unverified"] == []
    rows = _decisions(registry)
    for body in ("We decided the brief is binding.", "We decided the handoff is binding."):
        assert (rows[body]["author_kind"], rows[body]["authority_tier"]) == (
            "agent",
            "agent_authored",
        )
    owner = rows["We decided the owner can approve."]
    assert (owner["author_kind"], owner["authority_tier"], owner["decision_revision"]) == (
        "human",
        "explicit_human",
        1,
    )
    assert _reattribute(registry, bundle, apply=True)["AFFECTED_ROWS"] == 0


def test_reattribute_lists_records_whose_session_is_not_in_the_bundle(setup, monkeypatch):
    """A stored session the bundle has no transcript for was never checked; the report says so."""
    from mira.registry.session_history import BundleFile

    tmp_path, _, registry, sources, transcript, _ = setup
    other = sources / "other.jsonl"
    _write_events(
        transcript,
        [{"type": "user", "origin": "human", "content": "We decided the brief is binding."}],
        spawnedBy="parent-session",
    )
    other.write_text(
        json.dumps({"type": "user", "origin": "human", "content": "We decided the plan holds."})
        + "\n"
    )
    other.with_suffix(".meta.json").write_text(
        json.dumps({"id": "other-session", "spawnedBy": "parent-session"})
    )
    with monkeypatch.context() as patch:
        patch.setattr(BundleFile, "author", _origin_only_author)
        _importer(registry, _bundle(tmp_path / "old", sources), OpeningClassifier()).run(apply=True)
    rows = _decisions(registry)
    assert {row["author_kind"] for row in rows.values()} == {"human"}

    # The new bundle holds only the first session.
    other.unlink()
    other.with_suffix(".meta.json").unlink()
    out = _reattribute(registry, _bundle(tmp_path / "new", sources))
    missing = rows["We decided the plan holds."]
    assert out["AFFECTED_ROWS"] == 1
    assert out["counts"]["records_checked"] == 1
    assert out["counts"]["records_not_in_bundle"] == 1
    assert out["not_in_bundle"] == [
        {"id": missing["id"], "sessions": [{"system": "kory_code_session", "path": "other.jsonl"}]}
    ]
    assert out["unverified"] == out["kept_human"] == []
    assert registry.get(missing["id"])["author_kind"] == "human"


def test_cli_reattribute_dry_run_reads_only_and_apply_writes(setup, monkeypatch, capsys):
    from mira.registry.session_history import BundleFile

    tmp_path, path, registry, sources, transcript, _ = setup
    _write_events(
        transcript,
        [{"type": "user", "origin": "human", "content": "We decided the brief is binding."}],
        spawnedBy="parent-session",
    )
    with monkeypatch.context() as patch:
        patch.setattr(BundleFile, "author", _origin_only_author)
        _importer(registry, _bundle(tmp_path / "old", sources), OpeningClassifier()).run(apply=True)
    bundle = _bundle(tmp_path / "new", sources)
    monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", rp.OPERATOR)
    monkeypatch.setattr("mira.registry.db.default_location", lambda: ("", str(path)), raising=True)
    monkeypatch.setattr("mira.registry.get_registry", lambda: registry)
    assert main(["reattribute", "--user", USER, "--bundle", str(bundle)]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert (dry["apply"], dry["AFFECTED_ROWS"]) == (False, 1)
    [row] = _decisions(registry).values()
    assert row["author_kind"] == "human"
    assert main(["reattribute", "--user", USER, "--bundle", str(bundle), "--apply"]) == 0
    assert json.loads(capsys.readouterr().out)["AFFECTED_ROWS"] == 1
    [row] = _decisions(registry).values()
    assert row["author_kind"] == "agent"


def _old_import(registry, tmp_path, sources, transcript, monkeypatch, content):
    from mira.registry.session_history import BundleFile

    _write_events(
        transcript,
        [{"type": "user", "origin": "human", "content": content}],
        spawnedBy="parent-session",
    )
    with monkeypatch.context() as patch:
        patch.setattr(BundleFile, "author", _origin_only_author)
        _importer(registry, _bundle(tmp_path / "old", sources), OpeningClassifier()).run(apply=True)
    return _bundle(tmp_path / "new", sources)


def test_reattribute_matches_non_ascii_transcripts(setup, monkeypatch):
    """Prefixes compare as text, so a byte-counting LENGTH cannot hide a revision."""
    tmp_path, _, registry, sources, transcript, _ = setup
    bundle = _old_import(
        registry, tmp_path, sources, transcript, monkeypatch, "We decided — “café” first."
    )
    execute = registry.db.execute

    def mysql_length(sql, *args, **kwargs):
        # SQLite counts characters; MySQL's LENGTH counts bytes. Count bytes here.
        sql = sql.replace("LENGTH(original_text)", "LENGTH(CAST(original_text AS BLOB))")
        return execute(sql, *args, **kwargs)

    monkeypatch.setattr(registry.db, "execute", mysql_length)
    out = _reattribute(registry, bundle, apply=True)
    assert (out["counts"]["revisions_matched"], out["AFFECTED_ROWS"]) == (1, 1)


def test_reattribute_failure_partway_leaves_the_record_unchanged(setup, monkeypatch):
    tmp_path, _, registry, sources, transcript, _ = setup
    bundle = _old_import(
        registry, tmp_path, sources, transcript, monkeypatch, "We decided the brief is binding."
    )

    def fail(*args, **kwargs):
        raise RuntimeError("wording failed")

    with monkeypatch.context() as patch:
        patch.setattr("mira.registry.wording.classify_ids", fail)
        with pytest.raises(RuntimeError):
            _reattribute(registry, bundle, apply=True)
    [row] = _decisions(registry).values()
    assert (row["author_kind"], row["authority_tier"], row["decision_revision"]) == (
        "human",
        "explicit_human",
        1,
    )
    authors = registry.db.execute(
        "SELECT actor_kind FROM registry_attributions"
        " WHERE role = 'decision_author' AND object_id = ?",
        (row["id"],),
    )
    assert authors == [("human",)]
    assert _reattribute(registry, bundle, apply=True)["AFFECTED_ROWS"] == 1


def test_reattribute_verifies_a_record_from_a_later_copy_of_its_session(setup, monkeypatch):
    """An unverified record is checked again when the bundle holds another copy of its session."""
    from mira.registry.session_history import BundleFile

    tmp_path, _, registry, _, _, _ = setup
    box, edited, stage = (tmp_path / name / "sessions" for name in ("box", "edited", "stage"))
    for folder in (box, edited, stage):
        folder.mkdir(parents=True)
    events = [{"type": "user", "origin": "human", "content": "We decided the brief is binding."}]
    _write_events(box / "sample.jsonl", events, spawnedBy="parent-session")
    with monkeypatch.context() as patch:
        patch.setattr(BundleFile, "author", _origin_only_author)
        _importer(registry, _bundle(tmp_path / "old", box), OpeningClassifier()).run(apply=True)
    _write_events(
        edited / "sample.jsonl",
        [{"type": "user", "origin": "human", "content": "We decided something else."}],
        spawnedBy="parent-session",
    )
    _write_events(stage / "sample.jsonl", events, spawnedBy="parent-session")
    bundle = tmp_path / "new"
    export_bundle(
        bundle,
        user=USER,
        sources=[("kory_code_session", edited), ("kory_code_session", stage)],
        unavailable=UNAVAILABLE,
    )
    out = _reattribute(registry, bundle, apply=True)
    assert (out["counts"]["records_checked"], out["counts"]["records_unverified"]) == (1, 0)
    assert (out["AFFECTED_ROWS"], out["unverified"]) == (1, [])
    [row] = _decisions(registry).values()
    assert (row["author_kind"], row["authority_tier"]) == ("agent", "agent_authored")


def test_reattribute_never_takes_a_structured_answer_for_a_transcript_revision(setup, monkeypatch):
    from mira.registry.session_history import BundleFile

    tmp_path, _, registry, _, _, _ = setup
    box, stage = (tmp_path / name / "sessions" for name in ("box", "stage"))
    for folder in (box, stage):
        folder.mkdir(parents=True)
    events = [
        {"type": "user", "origin": "human", "content": "We decided the brief is binding."},
        {
            "type": "elicitation_answered",
            "action": "accept",
            "content": "Private question",
            "id": "accept/one",
            "origin": "human",
            "answers": {"one": "Keep it"},
        },
    ]
    _write_events(box / "sample.jsonl", events, spawnedBy="parent-session")
    with monkeypatch.context() as patch:
        patch.setattr(BundleFile, "author", _origin_only_author)
        _importer(registry, _bundle(tmp_path / "old", box), OpeningClassifier()).run(apply=True)
    answers = registry.db.execute(
        "SELECT COUNT(*) FROM registry_source_revisions WHERE source_id LIKE '%/answers/%'"
    )
    assert answers[0][0] == 1
    _write_events(stage / "sample.jsonl", events, spawnedBy="parent-session")
    out = _reattribute(registry, _bundle(tmp_path / "new", stage), apply=True)
    assert (out["counts"]["revisions_matched"], out["counts"]["revisions_unreproduced"]) == (1, 0)
    assert out["AFFECTED_ROWS"] == 1


@pytest.mark.parametrize("first_reproduces", [False, True])
def test_reattribute_reports_the_reason_from_the_copy_that_got_furthest(
    setup, monkeypatch, first_reproduces
):
    from mira.registry.session_history import BundleFile
    from mira.registry.session_reattribution import SessionReattribution

    tmp_path, _, registry, _, _, _ = setup
    box, edited, stage = (tmp_path / name / "sessions" for name in ("box", "edited", "stage"))
    for folder in (box, edited, stage):
        folder.mkdir(parents=True)
    events = [{"type": "user", "origin": "human", "content": "We decided the brief is binding."}]
    _write_events(box / "sample.jsonl", events, spawnedBy="parent-session")
    with monkeypatch.context() as patch:
        patch.setattr(BundleFile, "author", _origin_only_author)
        _importer(registry, _bundle(tmp_path / "old", box), OpeningClassifier()).run(apply=True)
    _write_events(
        edited / "sample.jsonl",
        [{"type": "user", "origin": "human", "content": "We decided something else."}],
        spawnedBy="parent-session",
    )
    _write_events(stage / "sample.jsonl", events, spawnedBy="parent-session")
    roots = [stage, edited] if first_reproduces else [edited, stage]
    bundle = tmp_path / "new"
    export_bundle(
        bundle,
        user=USER,
        sources=[("kory_code_session", root) for root in roots],
        unavailable=UNAVAILABLE,
    )
    verdict = SessionReattribution._verdict

    def no_known_rule(self, file, stored, oid):
        found, where = verdict(self, file, stored, oid)
        # The copy that reproduces the revision fails later, at the author rule.
        return ("unverified:rule_unknown", {}) if found == "spawn_brief" else (found, where)

    monkeypatch.setattr(SessionReattribution, "_verdict", no_known_rule)
    out = _reattribute(registry, bundle, apply=True)
    [row] = _decisions(registry).values()
    assert out["unverified"] == [{"id": row["id"], "reason": "rule_unknown"}]
    assert (out["counts"]["records_checked"], out["counts"]["records_unverified"]) == (1, 1)
    assert (out["AFFECTED_ROWS"], row["author_kind"]) == (0, "human")


# Synthetic copies of the prompts Kory Code writes into a child session (HAI-15672).
PLAN_APPROVED = (
    "[router: phase=implementation]\n"
    "[kory-code] Your plan is approved. Implement it now, as reported. "
    "When the PR is pushed, report again with the PR URL.\n\n"
    "We decided the approved plan is binding."
)
CHANGE_REQUEST = (
    "[router: phase=planning]\n"
    "[kory-code] The owner asked for changes to your plan before you build:\n\n"
    "We decided the export stays weekly.\n\n"
    "Revise the plan, report it again with `POST /api/agent/report`, and end your turn. "
    "Do not edit files until the owner approves.\n\n"
    "We decided the revision note is binding."
)
RESTART_ANSWER = (
    "[router: phase=planning]\n"
    "[Kory Code] You asked this question before Kory Code restarted. The restart ended "
    "that question, so the answer arrives as this message instead.\n\n"
    "We decided the sample rows are copied."
)
KORY_CODE_EVENTS = [
    {
        "type": "user",
        "origin": "human",
        "content": "[kory-code] Authority. Your ticket body.\n\nWe decided the brief is binding.",
    },
    {"type": "text", "content": "Plan reported."},
    {"type": "user", "origin": "human", "content": "We decided the owner typed this."},
    {"type": "user", "origin": "human", "content": PLAN_APPROVED},
    {"type": "user", "origin": "human", "content": CHANGE_REQUEST},
    {"type": "user", "origin": "human", "content": RESTART_ANSWER},
    {
        "type": "user",
        "origin": "human",
        "content": "We decided a quoted [kory-code] tag stays mine.",
    },
    {
        "type": "user",
        "origin": "human",
        "content": "[kory-code] Authority. The coordinator re-briefs you.\n\n"
        "We decided the re-brief is binding.",
    },
]
KORY_CODE_KINDS = {
    "We decided the brief is binding.": "agent",
    "We decided the owner typed this.": "human",
    "We decided the approved plan is binding.": "agent",
    "We decided the export stays weekly.": "human",
    "We decided the revision note is binding.": "agent",
    "We decided the sample rows are copied.": "human",
    "We decided a quoted [kory-code] tag stays mine.": "human",
    "We decided the re-brief is binding.": "agent",
}


def test_kory_code_relay_prompts_are_agent_text_but_relayed_owner_words_stay_theirs(setup):
    """HAI-15672: a later prompt that opens with ``[kory-code]`` is the relay's."""
    tmp_path, _, registry, sources, transcript, _ = setup
    _write_events(transcript, KORY_CODE_EVENTS, spawnedBy="parent-session")
    _importer(registry, _bundle(tmp_path / "b", sources), OpeningClassifier()).run(apply=True)
    kinds = {body: row["author_kind"] for body, row in _decisions(registry).items()}
    assert kinds == KORY_CODE_KINDS
    owner = _decisions(registry)["We decided the export stays weekly."]
    assert owner["authority_tier"] == "explicit_human"


def test_owner_relayed_span_needs_the_whole_template():
    from mira.registry.session_history import owner_relayed

    start, end = owner_relayed(CHANGE_REQUEST)
    assert CHANGE_REQUEST[start:end] == "We decided the export stays weekly."
    # The owner's words end at the first closing line, even if it repeats.
    close = "\n\nRevise the plan, report it again with `POST /api/agent/report`."
    twice = CHANGE_REQUEST + "\n\nWe decided the middle note is binding." + close
    start, end = owner_relayed(twice)
    assert twice[start:end] == "We decided the export stays weekly."
    # Without the relay's closing line, nothing is the owner's.
    assert owner_relayed(CHANGE_REQUEST.split("\n\nRevise")[0]) is None
    assert owner_relayed("We decided [kory-code] The owner asked for changes.") is None


def test_reattribute_relabels_kory_code_prompts_and_keeps_relayed_owner_words(setup, monkeypatch):
    """HAI-15672: an older import stored ``[kory-code]`` prompts as the owner's words."""
    from mira.registry.session_history import BundleFile

    tmp_path, _, registry, sources, transcript, _ = setup
    _write_events(transcript, KORY_CODE_EVENTS, spawnedBy="parent-session")
    with monkeypatch.context() as patch:
        patch.setattr(BundleFile, "author", _origin_only_author)
        _importer(registry, _bundle(tmp_path / "old", sources), OpeningClassifier()).run(apply=True)
    assert {row["author_kind"] for row in _decisions(registry).values()} == {"human"}

    bundle = _bundle(tmp_path / "new", sources)
    dry = _reattribute(registry, bundle)
    assert dict(dry["by_rule"]) == {"spawn_brief": 1, "relay_directive": 3}
    kept = {row["rule"] for row in dry["kept_human"]}
    assert kept == {"human_origin", "owner_relayed"}
    assert dry["counts"]["records_kept_human"] == 4

    _reattribute(registry, bundle, apply=True)
    kinds = {body: row["author_kind"] for body, row in _decisions(registry).items()}
    assert kinds == KORY_CODE_KINDS
    assert _reattribute(registry, bundle)["AFFECTED_ROWS"] == 0


def test_change_request_as_a_spawned_sessions_first_prompt_keeps_owner_words(setup):
    """HAI-15672: the owner span outranks the spawn-brief rule; the rest is still the brief."""
    tmp_path, _, registry, sources, transcript, _ = setup
    close = "\n\nRevise the plan, report it again with `POST /api/agent/report`."
    content = CHANGE_REQUEST + "\n\nWe decided the middle note is binding." + close
    _write_events(
        transcript,
        [{"type": "user", "origin": "human", "content": content}],
        spawnedBy="parent-session",
    )
    _importer(registry, _bundle(tmp_path / "b", sources), OpeningClassifier()).run(apply=True)
    rows = _decisions(registry)
    kinds = {body: row["author_kind"] for body, row in rows.items()}
    assert kinds == {
        "We decided the export stays weekly.": "human",
        "We decided the revision note is binding.": "agent",
        "We decided the middle note is binding.": "agent",
    }
    assert rows["We decided the export stays weekly."]["authority_tier"] == "explicit_human"


def test_quotes_are_checked_without_reading_the_transcript_back(setup, monkeypatch):
    """A long transcript has thousands of passages, and one read of it is slow."""
    tmp_path, _, registry, sources, transcript, classifier = setup
    _write(transcript)
    bundle = _bundle(tmp_path / "bundle", sources)

    def read_back(*_):
        raise AssertionError("read the stored transcript")

    monkeypatch.setattr(ProvenanceStore, "revision", read_back)
    report = _importer(registry, bundle, classifier).run(apply=True)
    assert report["counts"]["by_agent"] == 1


def test_a_transcript_that_loses_a_deadlock_is_stored_whole(setup, monkeypatch):
    tmp_path, _, registry, sources, transcript, classifier = setup
    _write(transcript)
    bundle = _bundle(tmp_path / "bundle", sources)
    importer = _importer(registry, bundle, classifier)
    record, lost = importer._record, []

    def lose(*args):
        done = record(*args)
        if len(lost) < 2:
            lost.append(1)
            raise RegistryBusy()
        return done

    monkeypatch.setattr(importer, "_record", lose)
    report = importer.run(apply=True)
    assert len(lost) == 2 and classifier.calls == 1  # the model is not asked again
    assert report["counts"]["files_read"] == report["counts"]["stored_evidence"] == 1
    assert registry.db.execute("SELECT COUNT(*) FROM registry_decisions") == [(1,)]


def test_a_transcript_that_keeps_losing_is_left_for_the_next_run(setup, monkeypatch):
    tmp_path, _, registry, sources, transcript, classifier = setup
    _write(transcript)
    bundle = _bundle(tmp_path / "bundle", sources)
    importer = _importer(registry, bundle, classifier)

    def lose(*_):
        raise RegistryBusy()

    monkeypatch.setattr(importer, "_record", lose)
    with pytest.raises(RegistryBusy):
        importer.run(apply=True)
    assert registry.db.execute("SELECT status FROM registry_import_runs") == [("incomplete",)]
    assert registry.db.execute("SELECT 1 FROM registry_source_revisions") == []
    report = _importer(registry, bundle, classifier).run(apply=True)
    assert report["counts"]["by_agent"] == 1


# ── a long transcript is committed in slices ────────────────────────

LAYOUTS = ("first", "second", "third")


@pytest.fixture(params=BACKENDS)
def sliced(request, tmp_path, monkeypatch):
    """A transcript of three decisions, stored one candidate to a slice."""
    monkeypatch.setattr(session_history, "SLICE_SECONDS", 0.0)
    sources = tmp_path / "sessions"
    sources.mkdir()
    text = "\n\n".join(f"We decided to use the {n} layout because it fits." for n in LAYOUTS)
    (sources / "long.jsonl").write_text(
        json.dumps({"type": "text", "ts": "2026-01-02T03:04:05Z", "content": text}) + "\n"
    )
    bundle = _bundle(tmp_path / "bundle", sources)

    @contextmanager
    def database():
        if request.param == "sqlite":
            yield {"path": str(tmp_path / "registry.db")}
            return
        with fresh_database(request.param) as url:
            yield {"url": url}

    with database() as where, rp.policy(rp.manifest(session_subjects=[USER])):
        registry = Registry(RegistryDB(**where))
        provider = FakeProvider()

        def importer(of=bundle):
            classifier = DecisionClassifier(
                registry, corpus_id=rp.CORPUS, model="test/pinned", provider=provider
            )
            return _importer(registry, of, classifier)

        try:
            yield registry, provider, importer
        finally:
            registry.db.close()


def _stored(monkeypatch, importer, *, fail_at: int = 0, error: Exception | None = None):
    """Record which candidates this importer stores, failing on the ``fail_at``th."""
    real, seen = importer._record_candidate, []

    def record(run, file, eid, candidate, counts):
        seen.append(candidate.quote)
        if len(seen) == fail_at:
            raise error or RuntimeError("cut")
        real(run, file, eid, candidate, counts)

    monkeypatch.setattr(importer, "_record_candidate", record)
    return seen


def _markers(registry):
    return registry.db.execute(
        "SELECT watermark FROM registry_sync_state WHERE source_system = ?",
        (session_history.PARTIAL,),
    )


def _bodies(registry):
    return [r[0] for r in registry.db.execute("SELECT body FROM registry_decisions")]


def _cut_after_one(monkeypatch, importer):
    first = importer()
    _stored(monkeypatch, first, fail_at=2)
    with pytest.raises(RuntimeError, match="cut"):
        first.run(apply=True)


def test_a_cut_transcript_resumes_after_its_last_slice(sliced, monkeypatch):
    registry, provider, importer = sliced
    _cut_after_one(monkeypatch, importer)
    assert len(_bodies(registry)) == 1
    assert _markers(registry) == [(1.0,)]
    asked = len(provider.calls)

    second = importer()
    seen = _stored(monkeypatch, second)
    report = second.run(apply=True)

    assert [q.split()[5] for q in seen] == ["second", "third"]
    assert len(provider.calls) == asked  # the model is not asked again
    assert len(_bodies(registry)) == 3
    assert registry.db.execute("SELECT COUNT(*) FROM registry_decision_evidence") == [(3,)]
    assert _markers(registry) == []
    assert report["counts"]["files_read"] == 1
    [run] = registry.db.execute("SELECT run_id, status FROM registry_import_runs")
    assert run[1] == "complete"
    coverage = ImportRuns(registry).get(run[0])["coverage"]
    assert coverage["stored_evidence"] == coverage["files_read"] == 1
    assert coverage["extracted_candidates"] == 3
    third = importer()
    assert _stored(monkeypatch, third) == []
    assert third.run(apply=True)["counts"]["files_read"] == 0


def test_a_transcript_stored_in_part_is_not_a_previous_one(sliced, monkeypatch):
    registry, _, importer = sliced
    _cut_after_one(monkeypatch, importer)
    reader = importer()
    namespace = digest(_json_bytes([rp.CORPUS, USER]))
    entries = reader._load(namespace)[0]
    assert reader._new_files(entries, namespace) == entries
    assert reader._previous_transcripts(entries, namespace) == {}
    reader.run(apply=True)
    assert reader._new_files(entries, namespace) == []
    assert list(reader._previous_transcripts(entries, namespace)) == [
        f"{namespace}/{entries[0].source_id}"
    ]


def test_a_count_from_another_candidate_list_starts_over_without_duplicates(sliced, monkeypatch):
    registry, _, importer = sliced
    _cut_after_one(monkeypatch, importer)
    registry.db.execute(
        "UPDATE registry_sync_state SET after_cursor = 'other' WHERE source_system = ?",
        (session_history.PARTIAL,),
    )
    second = importer()
    seen = _stored(monkeypatch, second)
    second.run(apply=True)
    assert len(seen) == 3
    assert len(_bodies(registry)) == 3
    assert registry.db.execute("SELECT COUNT(*) FROM registry_decision_evidence") == [(3,)]
    assert _markers(registry) == []


def _grown(tmp_path):
    """The sliced transcript with one more decision at its end, in a new bundle."""
    transcript = tmp_path / "sessions" / "long.jsonl"
    event = json.loads(transcript.read_text())
    event["content"] += "\n\nWe decided to use the fourth layout because it fits."
    transcript.write_text(json.dumps(event) + "\n")
    return _bundle(tmp_path / "grown", transcript.parent)


def test_a_grown_transcript_clears_the_count_of_its_cut_revision(sliced, monkeypatch, tmp_path):
    registry, _, importer = sliced
    _cut_after_one(monkeypatch, importer)
    importer(_grown(tmp_path)).run(apply=True)
    assert _markers(registry) == []
    assert len(_bodies(registry)) == 4


def test_a_replayed_older_bundle_keeps_the_count_of_a_longer_revision(
    sliced, monkeypatch, tmp_path
):
    registry, _, importer = sliced
    grown = _grown(tmp_path)
    _cut_after_one(monkeypatch, lambda: importer(grown))
    importer().run(apply=True)
    assert _markers(registry) == [(1.0,)]
    resumed = importer(grown)
    seen = _stored(monkeypatch, resumed)
    resumed.run(apply=True)
    # The older bundle finished the first three, so only the fourth is left.
    assert [q.split()[5] for q in seen] == ["fourth"]
    assert len(_bodies(registry)) == 4
    assert _markers(registry) == []


def test_a_candidate_past_the_write_limit_names_itself_and_is_not_retried(
    sliced, monkeypatch, caplog
):
    registry, _, importer = sliced
    first = importer()
    seen = _stored(monkeypatch, first, fail_at=2, error=WriteHeldTooLong())
    with caplog.at_level(logging.ERROR), pytest.raises(WriteHeldTooLong):
        first.run(apply=True)
    assert len(seen) == 2
    [line] = [r.getMessage() for r in caplog.records if "write limit" in r.getMessage()]
    assert "long.jsonl" in line
    assert "began at candidate 2, while on candidate 2 of 3" in line
    assert _markers(registry) == [(1.0,)]


def test_the_servers_own_limit_names_the_candidate(sliced, monkeypatch, caplog):
    registry, _, importer = sliced
    if not registry.db.server:
        pytest.skip("SQLite has no write limit")
    monkeypatch.setattr("mira.registry.db.WRITE_HOLD_SECONDS", 3.0)
    first = importer()
    real = first._record_candidate

    def slow(run, file, eid, candidate, counts):
        real(run, file, eid, candidate, counts)
        if "second" in candidate.quote:
            time.sleep(3.5)

    monkeypatch.setattr(first, "_record_candidate", slow)
    with caplog.at_level(logging.ERROR), pytest.raises(WriteHeldTooLong):
        first.run(apply=True)
    assert "began at candidate 2, while on candidate 2 of 3" in caplog.text
    assert _markers(registry) == [(1.0,)]
    assert len(_bodies(registry)) == 1
