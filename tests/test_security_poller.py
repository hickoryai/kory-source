"""Regression tests for the OSV poller's threading, ordering and spans.

Database work must run on a worker thread so a slow database never blocks the
HTTP event loop, while ordering, failure handling, repository-disable checks
and results stay as they were.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from typing import Any

import pytest

from mira.core.repository_control import RepositoryControl, RepositoryKey
from mira.security import poller
from mira.security.osv import VulnEntry


class FakeControls:
    """A dashboard control reader; ``disabled`` may change mid-scan."""

    def __init__(self, events: list) -> None:
        self.events = events
        self.disabled: set[RepositoryKey] = set()
        self.listing_disabled: set[RepositoryKey] = set()
        self.changed_at: dict[RepositoryKey, float] = {}

    def repository_controls(self) -> dict[RepositoryKey, RepositoryControl]:
        self.events.append(("controls", threading.get_ident()))
        return {key: RepositoryControl(enabled=False) for key in self.listing_disabled}

    def repository_control(self, key: RepositoryKey) -> RepositoryControl:
        self.events.append(("control", key.slug, threading.get_ident()))
        return RepositoryControl(
            enabled=key not in self.disabled, changed_at=self.changed_at.get(key, 0)
        )


class Package:
    def __init__(self, name: str, version: str, kind: str = "npm") -> None:
        self.name = name
        self.kind = kind
        self.version = version
        self.file_path = "package-lock.json"


@pytest.fixture
def env(monkeypatch):
    from mira.dashboard import api
    from mira.index import pg_store

    events: list = []
    created: list[tuple[str, str]] = []
    packages: dict[tuple[str, str], list[Package]] = {}
    failures: dict[tuple[str, str], Exception] = {}
    controls = FakeControls(events)

    class FakeStore:
        def __init__(self, owner: str, repo: str, url: str) -> None:
            created.append((owner, repo))
            events.append(("open", f"{owner}/{repo}", threading.get_ident()))
            self.slug = f"{owner}/{repo}"
            self.key = (owner, repo)

        def list_manifest_packages(self) -> list[Package]:
            events.append(("list", self.slug, threading.get_ident()))
            return packages.get(self.key, [])

        def prune_stale_vulnerabilities(self, active: set) -> int:
            events.append(("prune", self.slug, threading.get_ident()))
            if (failure := failures.get(("prune", *self.key))) is not None:
                raise failure
            return 0

        def replace_vulnerabilities_for_package(self, name, ecosystem, version, vulns) -> int:
            events.append(("replace", self.slug, name, version, threading.get_ident()))
            if (failure := failures.get(("replace", *self.key))) is not None:
                raise failure
            return len(vulns)

    def org_rows(url: str) -> list[dict]:
        events.append(("list_org", threading.get_ident()))
        return [
            {
                "owner": owner,
                "repo": repo,
                "kind": p.kind,
                "name": p.name,
                "version": p.version,
                "file_path": p.file_path,
            }
            for (owner, repo), pkgs in packages.items()
            for p in pkgs
        ]

    async def osv(queries):
        events.append(("query", tuple(q.name for q in queries), threading.get_ident()))
        if controls_hook := env_state.get("during_query"):
            controls_hook()
        return {
            (q.ecosystem, q.name, q.version): [
                VulnEntry(f"GHSA-{q.name}", "synthetic", "high", "", "")
            ]
            for q in queries
        }

    spans: list[tuple[str, str | None, dict]] = []

    @contextlib.contextmanager
    def record_span(name, *, resource=None, tags=None, **_):
        spans.append((name, resource, dict(tags or {})))
        yield None

    env_state: dict[str, Any] = {}
    monkeypatch.setenv("DATABASE_URL", "postgresql://synthetic/test")
    monkeypatch.setattr(pg_store, "PgIndexStore", FakeStore)
    monkeypatch.setattr(pg_store, "list_packages_org_wide", org_rows)
    monkeypatch.setattr(api, "_app_db", controls)
    monkeypatch.setattr(poller, "query_batch", osv)
    monkeypatch.setattr(poller.datadog, "span", record_span)
    env_state.update(
        events=events,
        created=created,
        packages=packages,
        failures=failures,
        controls=controls,
        spans=spans,
        loop_thread=threading.get_ident(),
    )
    return env_state


def _kinds(events: list) -> list[str]:
    return [e[0] for e in events]


# ── Off-loop execution ──


async def test_org_wide_database_work_runs_off_the_event_loop(env):
    env["packages"][("o", "a")] = [Package("left", "1.0.0")]
    env["packages"][("o", "b")] = [Package("right", "2.0.0")]

    assert await poller.poll_org_wide() == {"high": 2}

    loop = env["loop_thread"]
    database = [e for e in env["events"] if e[0] != "query"]
    assert database, "expected database calls"
    assert all(e[-1] != loop for e in database), database
    # The OSV HTTP call stays on the loop.
    assert [e[-1] for e in env["events"] if e[0] == "query"] == [loop]


async def test_repo_database_work_runs_off_the_event_loop(env):
    env["packages"][("o", "r")] = [Package("left", "1.0.0")]

    assert await poller.poll_repo("o", "r") == {"high": 1}

    loop = env["loop_thread"]
    database = [e for e in env["events"] if e[0] != "query"]
    assert {e[0] for e in database} == {"control", "open", "list", "prune", "replace"}
    assert all(e[-1] != loop for e in database), database


async def test_slow_database_stage_does_not_block_other_tasks(env, monkeypatch):
    import time

    env["packages"][("o", "r")] = [Package("left", "1.0.0")]
    from mira.index import pg_store

    base = pg_store.PgIndexStore

    class SlowStore(base):  # type: ignore[misc, valid-type]
        def prune_stale_vulnerabilities(self, active: set) -> int:
            time.sleep(0.3)
            return super().prune_stale_vulnerabilities(active)

    monkeypatch.setattr(pg_store, "PgIndexStore", SlowStore)
    ticks = 0

    async def heartbeat() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    beat = asyncio.create_task(heartbeat())
    try:
        assert await poller.poll_repo("o", "r") == {"high": 1}
    finally:
        beat.cancel()
    assert ticks >= 5


# ── Store reuse and ordering ──


async def test_org_wide_opens_one_store_per_repo_and_keeps_order(env):
    env["packages"][("o", "a")] = [Package("one", "1.0.0"), Package("two", "1.0.0")]
    env["packages"][("o", "b")] = [Package("one", "1.0.0"), Package("three", "3.0.0")]

    assert await poller.poll_org_wide() == {"high": 4}

    assert sorted(env["created"]) == [("o", "a"), ("o", "b")]
    kinds = [k for k in _kinds(env["events"]) if k in {"list_org", "prune", "query", "replace"}]
    assert kinds == [
        "list_org",
        "prune",
        "prune",
        "query",
        "replace",
        "replace",
        "replace",
        "replace",
    ]
    # Persist follows (package, repo) discovery order, as before.
    assert [(e[1], e[2]) for e in env["events"] if e[0] == "replace"] == [
        ("o/a", "one"),
        ("o/b", "one"),
        ("o/a", "two"),
        ("o/b", "three"),
    ]


async def test_repo_uses_one_store_and_keeps_order(env):
    env["packages"][("o", "r")] = [Package("one", "1.0.0"), Package("two", "2.0.0")]

    assert await poller.poll_repo("o", "r") == {"high": 2}

    assert env["created"] == [("o", "r")]
    assert _kinds(env["events"]) == [
        "control",
        "open",
        "list",
        "control",
        "prune",
        "query",
        "control",
        "replace",
        "control",
        "replace",
    ]


async def test_org_and_repo_polls_share_one_writer(env):
    env["packages"][("o", "r")] = [Package("left", "1.0.0")]
    org, repo = await asyncio.gather(poller.poll_org_wide(), poller.poll_repo("o", "r"))
    assert org == repo == {"high": 1}
    writes = [event for event in env["events"] if event[0] in {"prune", "replace"}]
    assert len(writes) == 4
    assert len({event[-1] for event in writes}) == 1


async def test_repo_uses_platform_storage_owner(env):
    env["packages"][("_gitlab/o", "r")] = [Package("one", "1.0.0")]

    assert await poller.poll_repo("o", "r", "gitlab") == {"high": 1}
    assert env["created"] == [("_gitlab/o", "r")]


# ── Failure semantics ──


async def test_org_wide_prune_failure_is_logged_and_scan_continues(env, caplog):
    env["packages"][("o", "a")] = [Package("one", "1.0.0")]
    env["packages"][("o", "b")] = [Package("two", "1.0.0")]
    env["failures"][("prune", "o", "a")] = RuntimeError("synthetic")

    assert await poller.poll_org_wide() == {"high": 2}
    assert "Failed to prune stale vulns for o/a" in caplog.text
    assert {e[1] for e in env["events"] if e[0] == "replace"} == {"o/a", "o/b"}


async def test_org_wide_persist_failure_propagates_and_stops(env):
    env["packages"][("o", "a")] = [Package("one", "1.0.0")]
    env["packages"][("o", "b")] = [Package("two", "1.0.0")]
    env["failures"][("replace", "o", "a")] = RuntimeError("synthetic")

    with pytest.raises(RuntimeError, match="synthetic"):
        await poller.poll_org_wide()
    assert [e[1] for e in env["events"] if e[0] == "replace"] == ["o/a"]


async def test_repo_prune_failure_propagates_before_query(env):
    env["packages"][("o", "r")] = [Package("one", "1.0.0")]
    env["failures"][("prune", "o", "r")] = RuntimeError("synthetic")

    with pytest.raises(RuntimeError, match="synthetic"):
        await poller.poll_repo("o", "r")
    assert "query" not in _kinds(env["events"])


async def test_run_forever_survives_a_failed_cycle_and_keeps_interval(env, monkeypatch):
    import asyncio

    calls = 0
    sleeps: list[float] = []

    async def failing() -> dict:
        nonlocal calls
        calls += 1
        raise RuntimeError("synthetic")

    async def stop_after_two(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(poller, "poll_org_wide", failing)
    monkeypatch.setattr(poller.asyncio, "sleep", stop_after_two)
    with pytest.raises(asyncio.CancelledError):
        await poller.run_forever()
    assert calls == 2
    assert sleeps == [poller.POLL_INTERVAL_SECONDS] * 2


# ── Repository disable ──


async def test_org_wide_skips_repo_disabled_at_listing(env):
    env["packages"][("o", "a")] = [Package("one", "1.0.0")]
    env["packages"][("o", "b")] = [Package("two", "1.0.0")]
    env["controls"].listing_disabled.add(RepositoryKey("github", "o", "b"))

    assert await poller.poll_org_wide() == {"high": 1}
    assert env["created"] == [("o", "a")]
    assert [e[1] for e in env["events"] if e[0] == "query"] == [("one",)]


async def test_org_wide_skips_repo_disabled_during_query(env):
    env["packages"][("o", "a")] = [Package("one", "1.0.0")]
    env["packages"][("o", "b")] = [Package("two", "1.0.0")]
    env["during_query"] = lambda: env["controls"].disabled.add(RepositoryKey("github", "o", "b"))

    assert await poller.poll_org_wide() == {"high": 1}
    assert [e[1] for e in env["events"] if e[0] == "replace"] == ["o/a"]


async def test_repo_disabled_before_scan_opens_nothing(env):
    env["packages"][("o", "r")] = [Package("one", "1.0.0")]
    env["controls"].disabled.add(RepositoryKey("github", "o", "r"))

    assert await poller.poll_repo("o", "r") == {}
    assert env["created"] == []
    assert "query" not in _kinds(env["events"])


async def test_repo_disabled_during_query_persists_nothing(env):
    env["packages"][("o", "r")] = [Package("one", "1.0.0")]
    env["during_query"] = lambda: env["controls"].disabled.add(RepositoryKey("github", "o", "r"))

    assert await poller.poll_repo("o", "r") == {}
    assert "replace" not in _kinds(env["events"])


@pytest.mark.parametrize("reenable", [False, True], ids=["disable", "disable-reenable"])
async def test_repo_control_change_after_first_write_stops_scan(env, monkeypatch, reenable):
    from mira.index import pg_store

    env["packages"][("o", "r")] = [Package("one", "1.0.0"), Package("two", "2.0.0")]
    controls = env["controls"]
    key = RepositoryKey("github", "o", "r")
    loop = asyncio.get_running_loop()
    replace = pg_store.PgIndexStore.replace_vulnerabilities_for_package

    async def change_control() -> None:
        controls.disabled.add(key)
        controls.changed_at[key] = 11.0
        if reenable:
            controls.disabled.remove(key)
            controls.changed_at[key] = 12.0

    def replace_and_change_control(store, name, ecosystem, version, vulns):
        assert threading.get_ident() != env["loop_thread"]
        count = replace(store, name, ecosystem, version, vulns)
        if name == "one":
            asyncio.run_coroutine_threadsafe(change_control(), loop).result(timeout=5)
        return count

    monkeypatch.setattr(
        pg_store.PgIndexStore, "replace_vulnerabilities_for_package", replace_and_change_control
    )

    counts = await poller.poll_repo("o", "r", queued_at=10.0)

    assert [e[2] for e in env["events"] if e[0] == "replace"] == ["one"]
    assert counts == {"high": 1}


async def test_repo_with_no_packages_skips_prune_and_query(env):
    assert await poller.poll_repo("o", "r") == {}
    assert _kinds(env["events"]) == ["control", "open", "list"]


async def test_non_server_database_does_nothing(env, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "sqlite:///synthetic.db")

    assert await poller.poll_org_wide() == {}
    assert await poller.poll_repo("o", "r") == {}
    assert env["events"] == []
    assert env["spans"] == []


# ── Spans ──


async def test_org_wide_spans_use_fixed_names_and_stages(env):
    env["packages"][("o", "a")] = [Package("one", "1.0.0")]

    await poller.poll_org_wide()

    assert env["spans"] == [
        (poller.POLL_SPAN, "org", {"mira.kind": "org"}),
        (poller.STAGE_SPAN, "list", {"mira.stage": "list"}),
        (poller.STAGE_SPAN, "prune", {"mira.stage": "prune"}),
        (poller.STAGE_SPAN, "query", {"mira.stage": "query"}),
        (poller.STAGE_SPAN, "persist", {"mira.stage": "persist"}),
    ]


async def test_repo_spans_use_fixed_names_and_stages(env):
    env["packages"][("o", "r")] = [Package("one", "1.0.0")]

    await poller.poll_repo("o", "r")

    assert [(name, resource) for name, resource, _ in env["spans"]] == [
        (poller.POLL_SPAN, "repo"),
        (poller.STAGE_SPAN, "list"),
        (poller.STAGE_SPAN, "prune"),
        (poller.STAGE_SPAN, "query"),
        (poller.STAGE_SPAN, "persist"),
    ]


def test_span_names_are_fixed_and_tags_allow_listed():
    from mira.tracing import datadog

    assert poller.POLL_SPAN == "mira.security.vuln_poll"
    assert poller.STAGE_SPAN == "mira.security.vuln_poll_stage"
    for tag in ("mira.kind", "mira.stage", "mira.outcome"):
        assert tag in datadog.CUSTOM_TAGS


class RecordingSpan:
    def __init__(self) -> None:
        self.tags: dict[str, str] = {}

    def set_tag(self, key: str, value: str) -> None:
        self.tags[key] = value

    def set_metric(self, key: str, value: float) -> None:
        self.tags[key] = str(value)


@pytest.mark.parametrize(
    "setup, expected",
    [
        (lambda env: env["packages"].update({("o", "r"): [Package("one", "1.0.0")]}), "found"),
        (lambda env: None, "empty"),
        (
            lambda env: env["controls"].disabled.add(RepositoryKey("github", "o", "r")),
            "disabled",
        ),
    ],
)
async def test_repo_poll_span_records_outcome(env, monkeypatch, setup, expected):
    recorded: list[RecordingSpan] = []

    @contextlib.contextmanager
    def outcome_span(name, *, resource=None, tags=None, **_):
        span = RecordingSpan()
        if name == poller.POLL_SPAN:
            recorded.append(span)
        yield span

    monkeypatch.setattr(poller.datadog, "span", outcome_span)
    setup(env)

    await poller.poll_repo("o", "r")
    assert recorded[0].tags["mira.outcome"] == expected
