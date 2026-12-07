"""Stdout previews recorded import errors; the run row keeps the full text."""

import json
import logging

import pytest

from mira.registry.decision_llm import DecisionClassifier
from mira.registry.imports import ImportRuns
from mira.registry.repository_history import (
    GitReader,
    RepositoryHistoryImporter,
    _error_preview,
    data_candidates,
)
from tests import registry_policy as rp
from tests.test_decision_llm import FakeProvider, registry
from tests.test_extra_repository_decisions import git

REPO = "example/sample"


def test_error_preview_keeps_twenty_and_truncates_each_to_300_chars():
    errors = [f"{index}-" + ("z" * 400) for index in range(25)]
    preview = _error_preview(errors)
    assert preview["error_count"] == 25
    assert len(preview["errors"]) == 20
    assert all(len(item) == 300 for item in preview["errors"])
    assert preview["errors"][0].startswith("0-")
    assert preview["errors"][19].startswith("19-")


def test_error_preview_names_workstation_outage_and_missed_worker():
    preview = _error_preview(
        [
            "classification group: import worker: workstation_outage: relay connection reset by peer",
            "Router workstation outage: seat dropped",
            "classification group: import worker: no_worker_before_deadline",
            "time budget reached; resume this scope",
        ]
    )
    assert preview["errors_by_type"] == {
        "workstation_outage": 2,
        "no_worker_before_deadline": 1,
        "time_budget": 1,
    }


def _importer(tmp_path, repo, access):
    reg = registry(tmp_path)
    classifier = DecisionClassifier(
        reg, corpus_id=rp.CORPUS, model="test/pinned", provider=FakeProvider()
    )
    importer = RepositoryHistoryImporter(
        reg,
        GitReader(repo),
        repo=REPO,
        access=access,
        max_commits=0,
        classifier=classifier,
    )
    return reg, importer


def test_dry_run_logs_a_budget_error_and_previews_it(tmp_path, caplog):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "README.md").write_text("We use stable names because clients retain them.\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Fixture")
    with (
        rp.policy(rp.manifest(repositories=[{"id": "sample", "full_name": REPO}])),
        caplog.at_level(logging.WARNING, logger="mira.registry.repository_history"),
    ):
        _, importer = _importer(tmp_path, repo, rp.operator())
        importer.max_seconds = 1e-9
        dry = importer.run()
    assert dry["error_count"] == 1
    assert dry["errors"] == ["time budget reached; resume this scope"]
    assert dry["estimate_complete"] is False
    assert any(
        rec.levelno == logging.WARNING and rec.message == dry["errors"][0] for rec in caplog.records
    )


def test_apply_stdout_previews_errors_and_the_row_keeps_the_full_text(
    tmp_path, caplog, monkeypatch
):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "README.md").write_text("We use stable names because clients retain them.\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Fixture")
    detail = "unit failed " + ("y" * 400)

    def explode(self, frozen, kind, path):
        raise RuntimeError(detail)

    monkeypatch.setattr(RepositoryHistoryImporter, "_collect_unit", explode)
    with (
        rp.policy(rp.manifest(repositories=[{"id": "sample", "full_name": REPO}])),
        caplog.at_level(logging.WARNING, logger="mira.registry.repository_history"),
    ):
        reg, importer = _importer(tmp_path, repo, rp.operator())
        result = importer.run(apply=True)
    assert result["status"] == "incomplete"
    assert result["error_count"] == 2
    assert len(result["errors"]) == 2
    assert all(len(item) == 300 for item in result["errors"])
    stored = ImportRuns(reg).get(result["run_id"])
    assert len(stored["errors"]) == 2
    assert all(detail in item for item in stored["errors"])
    assert result["errors"] == [item[:300] for item in stored["errors"]]
    assert (stored["checkpoint"] or {}).get("done") == []
    assert (
        sum(1 for rec in caplog.records if rec.levelno == logging.WARNING and detail in rec.message)
        == 2
    )


def test_max_units_resume_skips_units_committed_before_finish(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "a.md").write_text("We use stable names because clients retain them.\n")
    (repo / "b.md").write_text("We use stable labels because reports retain them.\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Fixture")
    with rp.policy(rp.manifest(repositories=[{"id": "sample", "full_name": REPO}])):
        reg, importer = _importer(tmp_path, repo, rp.operator())
        importer.max_units = 1
        first = importer.run(apply=True)
        assert first["status"] == "incomplete"
        assert first["units_read"] == {"md": 1}
        assert first["llm_calls_delta"] == 1
        assert first["errors_by_type"] == {}
        stored = ImportRuns(reg).get(first["run_id"])
        assert stored["checkpoint"]["done"] == ["md:a.md"]
        assert stored["checkpoint"]["last_batch"] == {
            "units_read": {"md": 1},
            "llm_calls_delta": 1,
            "errors_by_type": {},
        }
        assert stored["coverage"]["units_read_md"] == 1
        assert reg.db.execute(
            "SELECT source_id FROM registry_source_revisions WHERE import_run_id = ?",
            (first["run_id"],),
        ) == [("example/sample:a.md",)]
        # Pages already committed. A kill before finish leaves the row running.
        reg.db.execute(
            "UPDATE registry_import_runs SET status = 'running' WHERE run_id = ?",
            (first["run_id"],),
        )
        resumed = RepositoryHistoryImporter(
            reg,
            GitReader(repo),
            repo=REPO,
            access=rp.operator(),
            max_commits=0,
            classifier=DecisionClassifier(
                reg, corpus_id=rp.CORPUS, model="test/pinned", provider=FakeProvider()
            ),
        )
        second = resumed.run(apply=True)
        assert second["run_id"] == first["run_id"]
        assert second["status"] == "complete"
        assert second["units_read"] == {"md": 1, "log": 1}
        assert second["llm_calls_delta"] == 0
        assert second["coverage"]["units_read_md"] == 2
        assert second["slice_coverage"]["units_read_md"] == 1
        revisions = [
            row[0]
            for row in reg.db.execute(
                "SELECT source_id FROM registry_source_revisions WHERE import_run_id = ? "
                "ORDER BY source_id",
                (first["run_id"],),
            )
        ]
        assert revisions.count("example/sample:a.md") == 1
        assert revisions.count("example/sample:b.md") == 1
        assert set(ImportRuns(reg).get(second["run_id"])["checkpoint"]["done"]) == {
            "md:a.md",
            "md:b.md",
            "log:",
        }


def test_sql_failed_group_is_recorded_and_resume_skips_it(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "policy.sql").write_text("-- We use stable keys because clients retain them.\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Fixture")
    with rp.policy(rp.manifest(repositories=[{"id": "sample", "full_name": REPO}])):
        reg, importer = _importer(tmp_path, repo, rp.operator())
        cache_reads = []
        original = importer.classifier._cached

        def cached(text):
            cache_reads.append(text)
            return original(text)

        monkeypatch.setattr(importer.classifier, "_cached", cached)
        provider = importer.classifier._supplied_provider
        provider.malformed = True
        first = importer.run(apply=True)
        assert first["status"] == "incomplete"
        assert len(cache_reads) == 2  # estimate + pending; diagnostics add no read
        assert first["coverage"]["candidate_passages"] >= 1
        assert first["errors_by_type"] == {"classification_failure": 1}
        assert first["per_source"]["sql"] == {
            "nominated": 1,
            "grouped": 1,
            "classified_ok": 0,
            "classified_failed": 1,
            "classified_skipped": 0,
            "stored": 0,
            "stored_evidence": 0,
        }
        stored = ImportRuns(reg).get(first["run_id"])
        assert stored["checkpoint"]["failed"]["sql:policy.sql"].endswith(
            "one classification is required for every passage"
        )
        assert "sql:policy.sql" not in stored["checkpoint"]["done"]
        assert reg.db.execute(
            "SELECT COUNT(*) FROM registry_source_revisions WHERE import_run_id = ?",
            (first["run_id"],),
        ) == [(0,)]
        provider.malformed = False
        cache_reads.clear()
        second = importer.run(apply=True)
        assert cache_reads == []
        assert second["run_id"] == first["run_id"]
        assert second["status"] == "incomplete"
        assert second["per_source"]["sql"] == {
            "nominated": 0,
            "grouped": 0,
            "classified_ok": 0,
            "classified_failed": 0,
            "classified_skipped": 0,
            "stored": 0,
            "stored_evidence": 0,
        }
        assert "sql_versions" not in second["coverage"]
        resumed = ImportRuns(reg).get(second["run_id"])
        assert (
            resumed["checkpoint"]["failed"]["sql:policy.sql"]
            == (stored["checkpoint"]["failed"]["sql:policy.sql"])
        )
        assert any(
            "sql:policy.sql" in item and "one classification is required for every passage" in item
            for item in resumed["errors"]
        )


def test_classification_time_budget_is_retried_and_then_stored(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "policy.sql").write_text("-- We use stable keys because clients retain them.\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Fixture")
    with rp.policy(rp.manifest(repositories=[{"id": "sample", "full_name": REPO}])):
        reg, importer = _importer(tmp_path, repo, rp.operator())
        provider = importer.classifier._supplied_provider
        calls = {"n": 0}

        async def transport(request):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError(
                    "classification time budget reached; resume reuses completed batches"
                )
            return await provider.respond(request)

        provider._transport = transport
        first = importer.run(apply=True)
        assert first["status"] == "incomplete"
        assert first["errors_by_type"] == {"time_budget": 1}
        stored = ImportRuns(reg).get(first["run_id"])
        assert (stored["checkpoint"] or {}).get("failed") in (None, {})
        assert "sql:policy.sql" not in ((stored["checkpoint"] or {}).get("done") or [])
        second = importer.run(apply=True)
        assert second["run_id"] == first["run_id"]
        assert second["status"] == "complete"
        assert second["per_source"]["sql"]["stored"] == 1
        assert second["coverage"]["sql_versions"] == 1


def test_failed_file_does_not_block_the_next_file(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "a.md").write_text("We use stable names because clients retain them.\n")
    (repo / "b.md").write_text("We use stable labels because reports retain them.\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Fixture")
    monkeypatch.setattr("mira.registry.repository_history._GROUP_FILES", 1)
    with rp.policy(rp.manifest(repositories=[{"id": "sample", "full_name": REPO}])):
        reg, importer = _importer(tmp_path, repo, rp.operator())
        provider = importer.classifier._supplied_provider
        respond = provider.respond

        async def transport(request):
            if "clients retain them" in request["body"]["prompt"]:
                return {"actual_model": request["body"]["model"], "text": '{"results": []}'}
            return await respond(request)

        provider._transport = transport
        first = importer.run(apply=True)
        assert first["status"] == "incomplete"
        stored = ImportRuns(reg).get(first["run_id"])
        assert stored["checkpoint"]["failed"]["md:a.md"].endswith(
            "one classification is required for every passage"
        )
        assert "md:b.md" in stored["checkpoint"]["done"]
        assert "md:a.md" not in stored["checkpoint"]["done"]
        revisions = [
            row[0]
            for row in reg.db.execute(
                "SELECT source_id FROM registry_source_revisions WHERE import_run_id = ?",
                (first["run_id"],),
            )
        ]
        assert revisions.count("example/sample:b.md") == 1
        assert "example/sample:a.md" not in revisions
        second = importer.run(apply=True)
        assert second["run_id"] == first["run_id"]
        assert second["status"] == "incomplete"
        assert second["units_read"].get("md", 0) == 0
        resumed = ImportRuns(reg).get(second["run_id"])
        assert "md:a.md" in resumed["checkpoint"]["failed"]
        assert any("md:a.md" in item for item in resumed["errors"])
        revisions = [
            row[0]
            for row in reg.db.execute(
                "SELECT source_id FROM registry_source_revisions WHERE import_run_id = ?",
                (first["run_id"],),
            )
        ]
        assert revisions.count("example/sample:b.md") == 1
        assert "example/sample:a.md" not in revisions


OUTAGE = "Router completion failed: import worker: workstation_outage: HTTP 502"


def _md_repo(tmp_path, names):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    for name in names:
        (repo / f"{name}.md").write_text(f"We use stable {name} names because clients keep them.\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Fixture")
    return repo


def _fail_for(provider, names):
    respond = provider.respond

    async def transport(request):
        if any(f"stable {name} names" in request["body"]["prompt"] for name in names):
            raise RuntimeError(OUTAGE)
        return await respond(request)

    provider._transport = transport


@pytest.mark.parametrize(
    "message",
    [
        "classification group: traced decision classification failed: NonRetriableLLMError: "
        "Router completion failed: import worker: workstation_outage",
        "classification group: import worker: no_worker_before_deadline",
        "classification group: NonRetriableLLMError: router_acp_failed",
        "classification group: OperationalError: the connection is lost",
        "classification group: traced decision classification failed: NonRetriableLLMError: "
        "Pinned model was not used: requested pinned-model, actual other-model",
    ],
)
def test_transport_failures_are_retryable(message):
    from mira.registry.repository_history import _retryable

    assert _retryable(message)


def test_content_failures_are_not_retryable():
    from mira.registry.repository_history import _retryable

    assert not _retryable(
        "classification group: invalid decision classification response: "
        "one classification is required for every passage"
    )


def test_outage_group_is_not_marked_failed_and_the_next_batch_stores_it(tmp_path, monkeypatch):
    repo = _md_repo(tmp_path, ["a", "b"])
    monkeypatch.setattr("mira.registry.repository_history._GROUP_FILES", 1)
    with rp.policy(rp.manifest(repositories=[{"id": "sample", "full_name": REPO}])):
        reg, importer = _importer(tmp_path, repo, rp.operator())
        provider = importer.classifier._supplied_provider
        respond = provider.respond
        _fail_for(provider, ["a"])
        first = importer.run(apply=True)
        assert first["status"] == "incomplete"
        assert first["errors_by_type"] == {"workstation_outage": 1}
        stored = ImportRuns(reg).get(first["run_id"])
        assert "failed" not in stored["checkpoint"]
        assert "md:a.md" not in stored["checkpoint"]["done"]
        assert "md:b.md" in stored["checkpoint"]["done"]
        assert any(OUTAGE in item for item in stored["errors"])
        provider._transport = respond
        second = importer.run(apply=True)
        assert second["run_id"] == first["run_id"]
        assert second["status"] == "complete"
        assert second["units_read"]["md"] == 1
        assert "md:a.md" in ImportRuns(reg).get(second["run_id"])["checkpoint"]["done"]


def test_resume_retries_outage_entries_recorded_as_failed_by_an_older_batch(tmp_path):
    repo = _md_repo(tmp_path, ["a"])
    with rp.policy(rp.manifest(repositories=[{"id": "sample", "full_name": REPO}])):
        reg, importer = _importer(tmp_path, repo, rp.operator())
        provider = importer.classifier._supplied_provider
        respond = provider.respond
        _fail_for(provider, ["a"])
        first = importer.run(apply=True)
        legacy = f"classification group: traced decision classification failed: {OUTAGE}"
        content = "classification group: one classification is required for every passage"
        checkpoint = {
            **ImportRuns(reg).get(first["run_id"])["checkpoint"],
            "failed": {"md:a.md": legacy, "md:gone.md": content},
        }
        reg.db.execute(
            "UPDATE registry_import_runs SET checkpoint = ? WHERE run_id = ?",
            (json.dumps(checkpoint, sort_keys=True), first["run_id"]),
        )
        provider._transport = respond
        second = importer.run(apply=True)
        assert second["run_id"] == first["run_id"]
        assert second["units_read"]["md"] == 1
        resumed = ImportRuns(reg).get(second["run_id"])
        assert resumed["checkpoint"]["failed"] == {"md:gone.md": content}
        assert "md:a.md" in resumed["checkpoint"]["done"]
        assert f"md:a.md: {legacy}" in resumed["errors"]


WORKER_TIMEOUT = "import worker: timeout: http 504: session/prompt: session/prompt timed out"


def _fail_timeout(provider):
    async def transport(request):
        raise RuntimeError(WORKER_TIMEOUT)

    provider._transport = transport


def test_shortened_worker_timeout_does_not_stop_the_batch(tmp_path, monkeypatch):
    repo = _md_repo(tmp_path, ["a", "b", "c", "d", "e"])
    monkeypatch.setattr("mira.registry.repository_history._GROUP_FILES", 1)
    with rp.policy(rp.manifest(repositories=[{"id": "sample", "full_name": REPO}])):
        reg, importer = _importer(tmp_path, repo, rp.operator())
        importer.max_seconds = 40
        _fail_timeout(importer.classifier._supplied_provider)
        result = importer.run(apply=True)
        assert result["per_source"]["md"]["nominated"] == 5
        assert result["errors_by_type"].get("time_budget", 0) >= 5
        assert "retryable_stop" not in result["errors_by_type"]
        assert "failed" not in (ImportRuns(reg).get(result["run_id"])["checkpoint"] or {})


def test_full_length_worker_timeout_still_stops_after_three_groups(tmp_path, monkeypatch):
    repo = _md_repo(tmp_path, ["a", "b", "c", "d", "e"])
    monkeypatch.setattr("mira.registry.repository_history._GROUP_FILES", 1)
    with rp.policy(rp.manifest(repositories=[{"id": "sample", "full_name": REPO}])):
        reg, importer = _importer(tmp_path, repo, rp.operator())
        importer.max_seconds = 10_000
        _fail_timeout(importer.classifier._supplied_provider)
        result = importer.run(apply=True)
        assert result["status"] == "incomplete"
        assert result["per_source"]["md"]["nominated"] == 3
        assert result["errors_by_type"] == {"classification_failure": 3, "retryable_stop": 1}
        stored = ImportRuns(reg).get(result["run_id"])
        assert "failed" not in stored["checkpoint"]
        assert stored["checkpoint"]["done"] == []


def test_batch_stops_after_three_consecutive_retryable_failures(tmp_path, monkeypatch):
    repo = _md_repo(tmp_path, ["a", "b", "c", "d", "e"])
    monkeypatch.setattr("mira.registry.repository_history._GROUP_FILES", 1)
    with rp.policy(rp.manifest(repositories=[{"id": "sample", "full_name": REPO}])):
        reg, importer = _importer(tmp_path, repo, rp.operator())
        _fail_for(importer.classifier._supplied_provider, ["a", "b", "c", "d", "e"])
        result = importer.run(apply=True)
        assert result["status"] == "incomplete"
        assert result["per_source"]["md"]["nominated"] == 3
        assert result["errors_by_type"] == {"workstation_outage": 3, "retryable_stop": 1}
        stored = ImportRuns(reg).get(result["run_id"])
        assert "failed" not in stored["checkpoint"]
        assert stored["checkpoint"]["done"] == []


def test_a_stored_group_resets_the_consecutive_failure_count(tmp_path, monkeypatch):
    repo = _md_repo(tmp_path, ["a", "b", "c", "d", "e"])
    monkeypatch.setattr("mira.registry.repository_history._GROUP_FILES", 1)
    with rp.policy(rp.manifest(repositories=[{"id": "sample", "full_name": REPO}])):
        reg, importer = _importer(tmp_path, repo, rp.operator())
        _fail_for(importer.classifier._supplied_provider, ["a", "b", "d", "e"])
        result = importer.run(apply=True)
        assert result["per_source"]["md"]["nominated"] == 5
        assert result["errors_by_type"] == {"workstation_outage": 4}
        assert ImportRuns(reg).get(result["run_id"])["checkpoint"]["done"] == ["log:", "md:c.md"]


def test_deleted_historical_path_is_counted_but_git_failures_raise(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    path = repo / "policy.sql"
    path.write_text("-- We use stable keys because clients retain them.\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Fixture")
    path.unlink()
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Remove policy")
    deleted = git(repo, "rev-parse", "HEAD")
    path.write_text("-- We keep stable keys because old clients need them.\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Restore policy")
    reader = GitReader(repo)
    assert reader.show(deleted, "policy.sql") is None
    with pytest.raises(RuntimeError, match="git rev-parse failed"):
        reader.show("missing-revision", "policy.sql")
    with rp.policy(rp.manifest(repositories=[{"id": "sample", "full_name": REPO}])):
        _, importer = _importer(tmp_path, repo, rp.operator())
        result = importer.run(apply=True)
        assert result["status"] == "complete"
        assert result["coverage"]["skipped_history_absent_path"] == 1
        assert result["coverage"]["sql_versions"] == 2
    original = reader.git

    def broken(*args):
        if args[0] == "show":
            raise RuntimeError("synthetic object read failure")
        return original(*args)

    monkeypatch.setattr(reader, "git", broken)
    with pytest.raises(RuntimeError, match="synthetic object read failure"):
        reader.show("HEAD", "policy.sql")


def test_failed_group_retains_successful_sibling_classification_counts(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "policy.sql").write_text(
        "-- We use stable keys because clients retain them.\nSELECT 1;\n"
        "-- We use stable labels because reports retain them.\n"
    )
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Fixture")
    with rp.policy(rp.manifest(repositories=[{"id": "sample", "full_name": REPO}])):
        _, importer = _importer(tmp_path, repo, rp.operator())
        classifier = importer.classifier
        classifier.batch_size = 1
        provider = classifier._supplied_provider

        async def transport(request):
            if "stable labels" in request["body"]["prompt"]:
                raise RuntimeError("synthetic failed sibling")
            return await provider.respond(request)

        provider._transport = transport
        result = importer.run(apply=True)
        sql = result["per_source"]["sql"]
        assert sql["nominated"] == sql["grouped"] == 2
        assert sql["classified_ok"] == sql["classified_failed"] == 1
        assert sql["stored"] == sql["stored_evidence"] == 0
        assert result["errors_by_type"] == {"classification_failure": 1}


@pytest.mark.parametrize(
    "text",
    [
        '{"reason": "We use stable keys because clients retain them: [yes] #value"}',
        '{\n// rationale\n"reason": "We use stable keys because clients retain them.",\n}',
        '{"reasons": [{"reason": "We use URLs like https://example.test/a/*b*/.",},],}',
    ],
)
def test_json_and_jsonc_keep_exact_quotes_without_yaml(text, monkeypatch):
    import mira.registry.repository_history as history

    def no_yaml(*args, **kwargs):
        raise AssertionError("JSON must never be parsed as YAML")

    monkeypatch.setattr(history.yaml, "compose", no_yaml)
    found = data_candidates(text, ".json", nominate_values=True)
    assert len(found) == 1
    assert found[0].quote == text[found[0].start : found[0].end]
    assert found[0].quote.startswith('"We use')


def test_invalid_json_is_still_an_error():
    with pytest.raises(ValueError):
        data_candidates('{"reason": unquoted}', ".json")


@pytest.mark.parametrize("router_url", [None, "https://router.example.test"])
def test_apply_fails_before_inventory_or_run_creation_without_router_configuration(
    tmp_path, monkeypatch, router_url
):
    for name in ("MIRA_ROUTER_ACP_URL", "MIRA_ROUTER_ACP_TOKEN", "MIRA_ROUTER_ACP_SESSION"):
        monkeypatch.delenv(name, raising=False)
    if router_url:
        monkeypatch.setenv("MIRA_ROUTER_ACP_URL", router_url)
    with rp.policy(rp.manifest(repositories=[{"id": "sample", "full_name": REPO}])):
        reg = registry(tmp_path)
        classifier = DecisionClassifier(reg, corpus_id=rp.CORPUS, model="test/pinned")
        importer = RepositoryHistoryImporter(
            reg,
            GitReader(tmp_path / "not-a-checkout"),
            repo=REPO,
            access=rp.operator(),
            classifier=classifier,
        )
        with pytest.raises(RuntimeError, match="router.*not configured"):
            importer.run(apply=True)
        assert reg.db.execute("SELECT COUNT(*) FROM registry_import_runs") == [(0,)]
        assert classifier.stats["llm_calls"] == 0
