"""No live seats: structured classification, cache, dry-run and provenance."""

from __future__ import annotations

import json

import pytest

from mira.config import LLMConfig
from mira.llm.kory import KoryProvider, RouterTransportError
from mira.registry import decision_llm
from mira.registry.db import RegistryDB
from mira.registry.decision_llm import DecisionClassifier
from mira.registry.decision_passages import Passage, nominate
from mira.registry.imports import ImportRuns
from mira.registry.provenance import ProvenanceStore
from mira.registry.repository_history import GitReader, RepositoryHistoryImporter
from mira.registry.service import Registry
from mira.registry.session_history import _failure
from tests import registry_policy as rp
from tests.test_extra_repository_decisions import git


class FakeProvider(KoryProvider):
    def __init__(self, *, invalid_quote=False, malformed=False, served_model=None):
        self.calls = []
        self.served_model = served_model
        self.invalid_quote = invalid_quote
        self.malformed = malformed
        self.traces = 0
        super().__init__(
            LLMConfig(model="test/pinned"), transport=self.respond, tracer=self.trace, relay=False
        )

    async def trace(self, call, **kwargs):
        self.traces += 1
        return await call()

    async def respond(self, request):
        prompt = (
            request["body"]["prompt"]
            .split("### Message 2: user\n", 1)[1]
            .split("\n\n## Required output", 1)[0]
        )
        passages = json.loads(prompt)["passages"]
        self.calls.append(passages)
        if self.malformed:
            return {"actual_model": request["body"]["model"], "text": '{"results": []}'}
        response = json.dumps(
            {
                "results": [
                    {
                        "id": p["id"],
                        "is_decision": "Ordinary" not in p["text"],
                        "plain_title": "Keep the format people can use",
                        "plain_summary": "Use a layout that works with the older format.",
                        "statement": "Use the compatible layout."
                        if "Ordinary" not in p["text"]
                        else "",
                        "quote": ("fabricated support" if self.invalid_quote else p["text"])
                        if "Ordinary" not in p["text"]
                        else "",
                        "rationale": "The passage records an adopted compatibility trade-off.",
                        "confidence": 0.85,
                    }
                    for p in passages
                ]
            }
        )

        return {"actual_model": self.served_model or request["body"]["model"], "text": response}


def registry(tmp_path):
    return Registry(RegistryDB(path=str(tmp_path / "r.db")))


def test_classification_cache_batches_replay_negatives_and_model_version(tmp_path, monkeypatch):
    reg = registry(tmp_path)
    provider = FakeProvider()
    classifier = DecisionClassifier(reg, corpus_id="sample", model="test/pinned", provider=provider)
    passages = [
        Passage(0, len(t), t)
        for t in [
            "We use stable keys instead of indexes because clients persist them.",
            "Do not rename fields since clients persist their names.",
            "Ordinary installation instructions.",
        ]
    ]
    plan = classifier.estimate(passages)
    assert plan["candidate_passages"] == 3 and plan["estimated_llm_calls"] == 1
    assert not provider.calls
    result = classifier.classify(passages)
    assert len(result) == 2 and len(provider.calls) == 1
    assert all(c.extractor_model == "test/pinned" and c.rationale for c in result)
    counts = reg.db.execute("SELECT COUNT(*) FROM registry_decision_classifications")
    assert counts == [(3,)]
    classifier = DecisionClassifier(reg, corpus_id="sample", model="test/pinned", provider=provider)
    assert classifier.classify(passages) == result
    assert len(provider.calls) == 1
    assert classifier.estimate(passages)["estimated_llm_calls"] == 0
    assert reg.db.execute("SELECT COUNT(*) FROM registry_decision_classifications") == counts
    other = DecisionClassifier(reg, corpus_id="other", model="test/pinned", provider=provider)
    other.classify(passages)
    assert len(provider.calls) == 2
    changed_model = DecisionClassifier(
        reg, corpus_id="sample", model="test/other", provider=provider
    )
    changed_model.classify(passages)
    assert len(provider.calls) == 3
    monkeypatch.setattr(decision_llm, "EXTRACTOR_VERSION", "next")
    classifier.classify(passages)
    assert len(provider.calls) == 4

    fallback = DecisionClassifier(
        reg, corpus_id="sample", model="test/pinned", provider=provider, allow_model_fallback=True
    )
    assert fallback.estimate(passages)["uncached_passages"] == 3
    fallback.classify(passages)
    assert len(provider.calls) == 5
    assert classifier.estimate(passages)["uncached_passages"] == 0


def test_fallback_rows_record_the_serving_model_and_keep_the_requested_key(tmp_path):
    reg = registry(tmp_path)
    provider = FakeProvider(served_model="test/fallback")
    classifier = DecisionClassifier(
        reg, corpus_id="sample", model="test/pinned", provider=provider, allow_model_fallback=True
    )
    passages = [Passage(0, 28, "We use X because Y is slow.")]
    result = classifier.classify(passages)
    rows = reg.db.execute("SELECT model, result_json FROM registry_decision_classifications")
    assert [(model, json.loads(raw)["actual_model"]) for model, raw in rows] == [
        ("test/pinned", "test/fallback")
    ]
    # The lookup stays on the requested model: a replay spends no seat.
    assert classifier.classify(passages) == result
    assert len(provider.calls) == 1

    # Rows written before the served model was recorded still serve the cache.
    legacy = Passage(0, 22, "We use Z because of W.")
    reg.db.execute(
        "INSERT INTO registry_decision_classifications (corpus_id, passage_sha256, "
        "extractor_version, model, result_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (
            "sample",
            decision_llm.passage_hash(legacy.text),
            "3+model-fallback",
            "test/pinned",
            json.dumps(
                {
                    "is_decision": True,
                    "statement": "Use Z.",
                    "quote": legacy.text,
                    "rationale": "Adopted choice.",
                    "confidence": 0.9,
                }
            ),
            reg.clock(),
        ),
    )
    assert [c.statement for c in classifier.classify([legacy])] == ["Use Z."]
    assert classifier.classify([legacy])[0].plain_summary == ""
    assert len(provider.calls) == 1


def test_invalid_quote_is_rejected_and_rejection_is_cached(tmp_path):
    reg = registry(tmp_path)
    provider = FakeProvider(invalid_quote=True)
    classifier = DecisionClassifier(reg, corpus_id="sample", model="test/pinned", provider=provider)
    passage = Passage(0, 20, "We use a fixed key.")
    assert classifier.classify([passage]) == []
    assert classifier.classify([passage]) == []
    assert len(provider.calls) == 1
    assert (
        "non_verbatim"
        in reg.db.execute("SELECT result_json FROM registry_decision_classifications")[0][0]
    )


@pytest.mark.parametrize(
    "bad_pair",
    [
        {"plain_title": "x" * 71},
        {"plain_title": "Two\nlines"},
        {"plain_summary": "x" * 321},
        {"plain_summary": "Keep the existing release schedule."},
        {"plain_summary": "Shared blue markers appear."},
    ],
)
def test_invalid_plain_wording_leaves_both_decisions_in_the_batch(tmp_path, bad_pair):
    class MixedProvider(FakeProvider):
        async def respond(self, request):
            response = await super().respond(request)
            payload = json.loads(response["text"])
            payload["results"][0]["quote"] = "Keep the existing release schedule."
            payload["results"][0].update(bad_pair)
            return response | {"text": json.dumps(payload)}

    provider = MixedProvider()
    classifier = DecisionClassifier(
        registry(tmp_path), corpus_id="sample", model="test/pinned", provider=provider
    )
    texts = [
        "Keep the existing release schedule. The shared blue markers appear in every form.",
        "Retain archived files for one year.",
    ]
    passages = [Passage(0, len(text), text) for text in texts]

    decisions = classifier.classify(passages)
    assert [decision.quote for decision in decisions] == [
        "Keep the existing release schedule.",
        texts[1],
    ]
    assert decisions[0].plain_title == decisions[0].plain_summary == ""
    assert decisions[1].plain_title == "Keep the format people can use"
    assert decisions[1].plain_summary == "Use a layout that works with the older format."
    assert classifier.classify(passages) == decisions
    assert len(provider.calls) == 1
    assert len(provider.calls[0]) == 2


def test_malformed_output_is_not_cached_and_fails_closed(tmp_path):
    reg = registry(tmp_path)
    provider = FakeProvider(malformed=True)
    classifier = DecisionClassifier(reg, corpus_id="sample", model="test/pinned", provider=provider)
    with pytest.raises(RuntimeError, match="every passage"):
        classifier.classify([Passage(0, 10, "We use X.")])
    assert reg.db.execute("SELECT COUNT(*) FROM registry_decision_classifications") == [(0,)]


@pytest.mark.parametrize("failure", ["timeout", "invalid_json", "invalid_results"])
def test_session_classifier_splits_and_retries_uncached_passage(tmp_path, failure):
    class FailingProvider(FakeProvider):
        fail = True

        async def respond(self, request):
            if self.fail and "Use the second key." in request["body"]["prompt"]:
                if failure == "timeout":
                    raise RouterTransportError("synthetic timeout", kind="timeout")
                text = "not JSON" if failure == "invalid_json" else '{"results": []}'
                return {"actual_model": "test/pinned", "text": text}
            return await super().respond(request)

    provider = FailingProvider()
    classifier = DecisionClassifier(
        registry(tmp_path),
        corpus_id="sample",
        model="test/pinned",
        provider=provider,
        allow_model_fallback=True,
        max_concurrency=1,
    )
    texts = ["Use the first key.", "Use the second key."]
    passages = [Passage(0, len(text), text) for text in texts]
    error = (
        decision_llm.ClassificationTimeout
        if failure == "timeout"
        else decision_llm.InvalidClassificationResponse
    )
    assert [candidate.quote for candidate in classifier.classify(passages)] == [texts[0]]
    assert isinstance(classifier.unresolved[decision_llm.passage_hash(texts[1])], error)
    assert classifier.stats["llm_splits"] == 1
    assert classifier.pending(passages) == [passages[1]]

    provider.fail = False
    assert [candidate.quote for candidate in classifier.classify(passages)] == texts
    assert classifier.unresolved == {}
    assert [[passage["text"] for passage in call] for call in provider.calls] == [
        [texts[0]],
        [texts[1]],
    ]


def test_session_classifier_keeps_working_after_account_retries(tmp_path, monkeypatch):
    class ExhaustedProvider(FakeProvider):
        attempts = []

        async def respond(self, request):
            body = request["body"]
            if "first key" in body["prompt"]:
                self.attempts.append(body["model"])
                raise RouterTransportError("seat exhausted", kind="seat_exhausted")
            return await super().respond(request)

    async def no_backoff(_delay):
        return None

    monkeypatch.setattr(decision_llm.asyncio, "sleep", no_backoff)
    provider = ExhaustedProvider(served_model="test/available")
    classifier = DecisionClassifier(
        registry(tmp_path),
        corpus_id="sample",
        model="test/pinned",
        provider=provider,
        allow_model_fallback=True,
        batch_size=1,
        max_concurrency=1,
    )
    texts = ["Use the first key.", "Use the second key."]
    passages = [Passage(0, len(text), text) for text in texts]
    [candidate] = classifier.classify(passages)
    assert candidate.quote == texts[1]
    assert candidate.extractor_model == "test/available"
    assert provider.attempts == ["test/pinned", *(["auto"] * 6)]
    assert classifier.pending(passages) == [passages[0]]
    problem = classifier.unresolved[decision_llm.passage_hash(texts[0])]
    assert isinstance(problem, decision_llm.ClassificationProviderError)
    assert problem.code == "kory_seat_exhausted"


def test_sync_classify_reports_worker_failure_without_a_missing_event_loop(tmp_path):
    """The session importer calls classify with no running loop.

    The probe that detects that must not stay on the failure the operator sees.
    """

    class WorkerDown(FakeProvider):
        async def respond(self, request):
            raise RouterTransportError(
                "import worker: no_worker_before_deadline",
                kind="router_failed",
            )

    classifier = DecisionClassifier(
        registry(tmp_path),
        corpus_id="sample",
        model="test/pinned",
        provider=WorkerDown(),
        allow_model_fallback=True,
        max_concurrency=1,
    )
    classifier.import_run_id = "run-1"
    passage = Passage(0, 28, "Use the compatible layout.")
    with pytest.raises(decision_llm.ClassificationProviderError) as caught:
        classifier.classify([passage])

    failure = _failure(caught.value, (1, 1, "classify"))
    classes = []
    messages = []
    node = failure
    while isinstance(node, dict):
        classes.append(node["class"])
        messages.append(node["message"])
        node = node.get("cause")
    assert failure["stage"] == "classify"
    assert "RuntimeError" not in classes
    assert all("no running event loop" not in message for message in messages)
    assert any("no_worker_before_deadline" in message for message in messages)


def test_session_account_outage_reduces_retry_budget_across_transcripts(tmp_path, monkeypatch):
    class ExhaustedProvider(FakeProvider):
        attempts = []
        available = False

        async def respond(self, request):
            self.attempts.append(request["body"]["model"])
            if not self.available:
                raise RouterTransportError("seat exhausted", kind="seat_exhausted")
            return await super().respond(request)

    async def no_backoff(_delay):
        return None

    monkeypatch.setattr(decision_llm.asyncio, "sleep", no_backoff)
    provider = ExhaustedProvider(served_model="test/available")
    classifier = DecisionClassifier(
        registry(tmp_path),
        corpus_id="sample",
        model="test/pinned",
        provider=provider,
        allow_model_fallback=True,
        batch_size=1,
        max_concurrency=1,
    )
    passages = [Passage(0, len(text), text) for text in ("First.", "Second.", "Third.")]
    classifier.import_run_id = "run"
    assert classifier.classify(passages[:2]) == []
    assert len(classifier.unresolved) == 2
    assert provider.attempts == ["test/pinned", *(["auto"] * 7)]
    assert classifier.classify([passages[2]]) == []
    assert len(classifier.unresolved) == 1
    assert provider.attempts[-1:] == ["auto"]
    assert len(provider.attempts) == 9

    provider.available = True
    assert len(classifier.classify(passages[:2])) == 2
    assert provider.attempts[-2:] == ["auto", "test/pinned"]

    classifier.import_run_id = "run"  # A resumed invocation gets a fresh budget.
    provider.available = False
    assert classifier.classify([passages[2]]) == []
    assert provider.attempts[-7:] == ["test/pinned", *(["auto"] * 6)]


def test_batch_bounds_and_content_deduplication(tmp_path):
    reg = registry(tmp_path)
    provider = FakeProvider()
    classifier = DecisionClassifier(reg, corpus_id="sample", model="test/pinned", provider=provider)
    texts = [f"We use approach {i} because it fits." for i in range(35)]
    passages = [Passage(0, len(t), t) for t in texts]
    assert classifier.estimate(passages + passages)["estimated_llm_calls"] == 3
    assert len(classifier.classify(passages + passages)) == 70
    assert len(provider.calls) == 3


def test_classification_honors_the_untraced_opt_out(tmp_path, monkeypatch):
    monkeypatch.delenv("LLM_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("MIRA_KORY_ALLOW_UNTRACED", raising=False)
    passage = Passage(0, 20, "We use a fixed key.")

    def carrier(fake: FakeProvider) -> KoryProvider:
        return KoryProvider(
            LLMConfig(model="test/pinned"),
            transport=fake.respond,
            tracer=None,
            relay=False,
        )

    closed_transport = FakeProvider()
    closed = DecisionClassifier(
        registry(tmp_path),
        corpus_id="sample",
        model="test/pinned",
        provider=carrier(closed_transport),
    )
    with pytest.raises(RuntimeError, match="LLM tracing is required but unavailable") as raised:
        closed.classify([passage])
    assert closed_transport.calls == []
    assert getattr(raised.value.__cause__, "code", None) == "kory_tracing_unavailable"

    monkeypatch.setenv("MIRA_KORY_ALLOW_UNTRACED", "1")
    opened_transport = FakeProvider()
    opened = DecisionClassifier(
        registry(tmp_path / "open"),
        corpus_id="sample",
        model="test/pinned",
        provider=carrier(opened_transport),
    )
    assert opened.classify([passage])
    assert len(opened_transport.calls) == 1
    assert opened_transport.traces == 0
    assert opened._provider()._resolve_tracer() is None
    with pytest.raises(ValueError, match="pinned"):
        DecisionClassifier(opened.registry, corpus_id="sample", model="auto")


def test_real_importer_dry_run_has_no_calls_and_cache_prevents_duplicate_rows(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    prose = "We use stable keys instead of positions because clients retain references."
    (repo / "README.md").write_text(
        "# Compatibility\n\n" + prose + "\n\nOrdinary installation instructions.\n"
    )
    (repo / "policy.yaml").write_text('reason: "Compatibility with existing clients"\n')
    (repo / "schema.sql").write_text(
        "-- Do not rename keys since clients retain references.\nSELECT 1;\n"
    )
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Add generic examples")
    reg = registry(tmp_path)
    provider = FakeProvider()
    with rp.policy(rp.manifest(repositories=[{"id": "sample", "full_name": "example/sample"}])):
        classifier = DecisionClassifier(
            reg, corpus_id=rp.CORPUS, model="test/pinned", provider=provider
        )
        importer = RepositoryHistoryImporter(
            reg,
            GitReader(repo),
            repo="example/sample",
            access=rp.operator(),
            max_commits=0,
            classifier=classifier,
        )
        plan = importer.run()
        assert plan["candidate_passages"] == 3 and plan["estimated_llm_calls"] == 1
        assert not provider.calls
        assert reg.db.execute("SELECT COUNT(*) FROM registry_decision_classifications") == [(0,)]
        assert not reg._select(kind="decision")
        assert importer.run(apply=True)["status"] == "complete"
        rows = reg._select(kind="decision")
        assert len(rows) == 3
        for row in rows:
            assert row["status"] == "recorded" and row["model"] == "test/pinned"
            assert row["decided_by"] == "Original Author <original@example.test>"
            assert row["decided_at"] > 0 and "#L" in row["source_url"]
            assert row["rationale"]
            evidence = ProvenanceStore(reg).evidence_for(row["id"], rp.reader())
            assert evidence["quotes"]
            assert any(
                a["role"] == "extractor" and a["original_model"] == "test/pinned"
                for a in evidence["attributions"]
            )
        tables = (
            "registry_import_runs",
            "registry_decision_classifications",
            "registry_decisions",
            "registry_source_revisions",
            "registry_decision_evidence",
            "registry_attributions",
            "registry_anchor_evidence",
        )
        counts = {t: reg.db.execute(f"SELECT COUNT(*) FROM {t}") for t in tables}
        calls = len(provider.calls)
        assert importer.run(apply=True)["status"] == "complete"
        assert len(provider.calls) == calls
        assert counts == {t: reg.db.execute(f"SELECT COUNT(*) FROM {t}") for t in tables}
        assert importer.run()["estimated_llm_calls"] == 0


def test_cache_survives_failed_evidence_materialization(tmp_path, monkeypatch):
    reg = registry(tmp_path)
    provider = FakeProvider()
    classifier = DecisionClassifier(reg, corpus_id="sample", model="test/pinned", provider=provider)
    passage = nominate("We use immutable keys because references must survive.")[0]
    classifier.classify([passage])
    with pytest.raises(RuntimeError), reg.db.transaction():
        raise RuntimeError("materialization failed after classification commit")
    assert classifier.classify([passage])
    assert len(provider.calls) == 1


def test_adjacent_comment_lines_preserve_choice_and_rationale_context():
    from mira.registry.repository_history import candidate_passages

    source = "# Use stable names.\n# This matters because old clients retain them.\nvalue = 1\n"
    [passage] = candidate_passages(source, "sample.py")
    assert "Use stable names." in passage.text and "because old clients" in passage.text
    assert source[passage.start : passage.end] == passage.text


def test_non_router_injection_and_malformed_negative_are_refused(tmp_path):
    with pytest.raises(TypeError, match="KoryProvider"):
        DecisionClassifier(
            registry(tmp_path), corpus_id="sample", model="test/pinned", provider=object()
        )
    with pytest.raises(ValueError, match="non-decisions"):
        DecisionClassifier._validate(
            {
                "is_decision": False,
                "statement": "invented",
                "quote": "not present",
                "rationale": "",
                "confidence": 0.5,
            },
            "source",
        )


def _history_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    for i in range(3):
        (repo / "README.md").write_text(f"# Compatibility\n\nWe use version {i} because it fits.\n")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "We chose the log policy" if i == 0 else f"Fixture revision {i}")
    return repo


def test_history_revisions_share_one_classification_batch(tmp_path):
    repo = _history_repo(tmp_path)
    reg = registry(tmp_path)
    provider = FakeProvider()
    with rp.policy(rp.manifest(repositories=[{"id": "sample", "full_name": "example/sample"}])):
        importer = RepositoryHistoryImporter(
            reg,
            GitReader(repo),
            repo="example/sample",
            access=rp.operator(),
            max_commits=0,
            classifier=DecisionClassifier(
                reg, corpus_id=rp.CORPUS, model="test/pinned", provider=provider
            ),
        )
        plan = importer.run()
        assert plan["candidate_passages"] == 4
        assert plan["estimated_llm_calls"] == 1  # README revisions and log packed together
        assert importer.run(apply=True)["status"] == "complete"
        assert len(provider.calls) == 1 and len(provider.calls[0]) == 4


def test_failed_history_group_is_recorded_and_not_retried(tmp_path):
    class FailingLogProvider(FakeProvider):
        async def respond(self, request):
            if "We chose the log policy" in request["body"]["prompt"]:
                raise RuntimeError("synthetic router failure")
            return await super().respond(request)

    repo = _history_repo(tmp_path)
    reg = registry(tmp_path)
    provider = FailingLogProvider()
    with rp.policy(rp.manifest(repositories=[{"id": "sample", "full_name": "example/sample"}])):
        importer = RepositoryHistoryImporter(
            reg,
            GitReader(repo),
            repo="example/sample",
            access=rp.operator(),
            max_commits=0,
            classifier=DecisionClassifier(
                reg, corpus_id=rp.CORPUS, model="test/pinned", provider=provider
            ),
        )
        first = importer.run(apply=True)
        assert first["status"] == "incomplete"
        assert not provider.calls
        assert provider.traces == 1
        stored = ImportRuns(reg).get(first["run_id"])
        assert stored["checkpoint"]["failed"]["md:README.md"].endswith("synthetic router failure")
        assert "log:" in stored["checkpoint"]["failed"]
        second = importer.run(apply=True)
        assert second["run_id"] == first["run_id"]
        assert second["status"] == "incomplete"
        assert not provider.calls
        assert provider.traces == 1
        resumed = ImportRuns(reg).get(second["run_id"])
        assert "md:README.md" in resumed["checkpoint"]["failed"]
        assert any("synthetic router failure" in item for item in resumed["errors"])


def test_blame_is_batched_and_bounded_paths_and_history_are_applied(tmp_path):
    from collections import Counter

    class CountingReader(GitReader):
        def __init__(self, path):
            super().__init__(path)
            self.calls = Counter()
            self.logs = []

        def git(self, *args):
            self.calls[args[0]] += 1
            if args[0] == "log":
                self.logs.append(args)
            return super().git(*args)

    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "README.md").write_text(
        "# Choices\n\nWe use X because it fits.\n\nWe use Y because it fits.\n\nWe keep Z because it fits.\n"
    )
    (repo / "other.md").write_text("We use excluded data because this path is outside the sample.")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Fixture")
    reg = registry(tmp_path)
    reader = CountingReader(repo)
    with rp.policy(rp.manifest(repositories=[{"id": "sample", "full_name": "example/sample"}])):
        classifier = DecisionClassifier(
            reg, corpus_id=rp.CORPUS, model="test/pinned", provider=FakeProvider()
        )
        importer = RepositoryHistoryImporter(
            reg,
            reader,
            repo="example/sample",
            access=rp.operator(),
            max_commits=2,
            paths=["README.md"],
            classifier=classifier,
        )
        result = importer.run(apply=True)
        from mira.registry.imports import read_cursors

        unbounded_subset = RepositoryHistoryImporter(
            reg,
            reader,
            repo="example/sample",
            access=rp.operator(),
            max_commits=0,
            paths=["README.md"],
            classifier=classifier,
        ).run(apply=True)
        assert unbounded_subset["status"] == "incomplete"
        assert not read_cursors(reg, "git")
    assert result["status"] == "incomplete"  # scope is deliberately bounded
    assert reader.calls["blame"] == 1  # the repeated revision reuses the cached line origins
    assert any("--follow" in args and "--max-count=2" in args for args in reader.logs)
    assert result["coverage"]["skipped_excluded_path_filter"] == 1
    assert len(reg._select(kind="decision")) == 3


def test_expired_runtime_budget_stops_before_spending_a_seat(tmp_path):
    import time

    provider = FakeProvider()
    classifier = DecisionClassifier(
        registry(tmp_path), corpus_id="sample", model="test/pinned", provider=provider
    )
    classifier.deadline = time.monotonic() - 1
    with pytest.raises(RuntimeError, match="time budget reached"):
        classifier.classify([Passage(0, 9, "We use X.")])
    assert not provider.calls


def test_small_files_pack_together_and_shared_passages_are_classified_once(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    for index in range(10):
        (repo / f"sample{index}.py").write_text(
            f"# We use approach {index % 5} because it fits.\nvalue = 1\n"
        )
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Generic fixtures")
    reg = registry(tmp_path)
    provider = FakeProvider()
    with rp.policy(rp.manifest(repositories=[{"id": "sample", "full_name": "example/sample"}])):
        classifier = DecisionClassifier(
            reg, corpus_id=rp.CORPUS, model="test/pinned", provider=provider
        )
        result = RepositoryHistoryImporter(
            reg,
            GitReader(repo),
            repo="example/sample",
            access=rp.operator(),
            max_commits=0,
            classifier=classifier,
        ).run(apply=True)
    assert result["status"] == "complete"
    assert len(provider.calls) == 1 and len(provider.calls[0]) == 5
    assert result["coverage"]["candidate_passages"] == 10
    assert result["coverage"]["uncached_passages"] == 5
    assert len(reg._select(kind="decision")) == 10  # provenance remains per source file


class FakeStandardProvider:
    """A configured non-router provider, built by ``create_llm``."""

    def __init__(self, config: LLMConfig) -> None:
        self.config = config
        self.calls: list[list[dict]] = []

    async def complete(self, messages, json_mode=True, temperature=None, max_tokens=None):
        passages = json.loads(messages[1]["content"])["passages"]
        self.calls.append(passages)
        results = [
            {
                "id": p["id"],
                "is_decision": True,
                "statement": "Use the compatible layout.",
                "plain_title": "Keep the format people can use",
                "plain_summary": "Use a layout that works with the older format.",
                "quote": p["text"],
                "rationale": "The passage records an adopted trade-off.",
                "confidence": 0.9,
            }
            for p in passages
        ]
        return json.dumps({"results": results})


def _standard_config(monkeypatch, tmp_path, provider: str):
    import mira.config

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        mira.config,
        "_global_defaults",
        {"llm": {"provider": provider, "model": "vendor/model", "api_key": "test-key"}},
    )


def test_llm_transport_classifies_on_the_configured_standard_provider(tmp_path, monkeypatch):
    import mira.llm

    _standard_config(monkeypatch, tmp_path, "openai")
    monkeypatch.setenv("REGISTRY_EXTRACTION_TRANSPORT", "llm")
    monkeypatch.delenv("LLM_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("MIRA_KORY_ALLOW_UNTRACED", raising=False)
    built: list[FakeStandardProvider] = []

    def create(config: LLMConfig) -> FakeStandardProvider:
        built.append(FakeStandardProvider(config))
        return built[-1]

    monkeypatch.setattr(mira.llm, "create_llm", create)
    classifier = DecisionClassifier(registry(tmp_path), corpus_id="sample", model="vendor/pinned")
    assert classifier.llm_transport and not classifier.worker_transport
    classifier.validate_configuration()
    [candidate] = classifier.classify([Passage(0, 19, "We use a fixed key.")])
    assert candidate.extractor_model == "vendor/pinned"
    assert built and built[0].config.model == "vendor/pinned"
    assert built[0].config.provider == "openai"
    [(result,)] = classifier.registry.db.execute(
        "SELECT result_json FROM registry_decision_classifications"
    )
    assert json.loads(result)["actual_model"] == "vendor/pinned"


def test_llm_transport_refuses_a_router_provider(tmp_path, monkeypatch):
    _standard_config(monkeypatch, tmp_path, "kory")
    monkeypatch.setenv("REGISTRY_EXTRACTION_TRANSPORT", "llm")
    classifier = DecisionClassifier(registry(tmp_path), corpus_id="sample", model="vendor/pinned")
    with pytest.raises(RuntimeError, match="REGISTRY_EXTRACTION_TRANSPORT=llm"):
        classifier.validate_configuration()


def test_default_transport_is_router(tmp_path, monkeypatch):
    monkeypatch.delenv("REGISTRY_EXTRACTION_TRANSPORT", raising=False)
    classifier = DecisionClassifier(registry(tmp_path), corpus_id="sample", model="test/pinned")
    assert not classifier.llm_transport and not classifier.worker_transport


def test_untraced_router_startup_warning(monkeypatch, caplog):
    import logging

    from mira.llm.kory import untraced_startup_warning
    from mira.review_api import service

    monkeypatch.delenv("LLM_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("MIRA_KORY_ALLOW_UNTRACED", raising=False)
    assert "LLM_OTLP_ENDPOINT is unset" in (untraced_startup_warning("kory") or "")
    assert untraced_startup_warning("openai") is None
    monkeypatch.setenv("MIRA_KORY_ALLOW_UNTRACED", "1")
    assert untraced_startup_warning("kory") is None
    monkeypatch.delenv("MIRA_KORY_ALLOW_UNTRACED")
    monkeypatch.setenv("LLM_OTLP_ENDPOINT", "https://otel.example.com")
    assert untraced_startup_warning("kory") is None

    monkeypatch.delenv("LLM_OTLP_ENDPOINT")

    class Config:
        class llm:  # noqa: N801
            provider = "kory"

    monkeypatch.setattr("mira.config.load_config", lambda: Config)
    with caplog.at_level(logging.WARNING, logger="mira.review_api.service"):
        service.warn_untraced_router()
    assert [r.message for r in caplog.records if "LLM_OTLP_ENDPOINT" in r.getMessage()]
