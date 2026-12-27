"""Pytest plugin that runs one part of the suite, for the parallel CI jobs.

``python -m pytest -p tests.ci_parts --ci-part 2/4 --ci-suite postgres`` collects
the whole suite, keeps the files of part 2 and reports the others as deselected.
Every part computes the same split from the collected tests and the measured
seconds in ``ci_part_seconds.json``. A file is never divided, so module fixtures
and the order inside a file stay as they are in a full run. A file with no
measurement gets an estimate from its number of tests, so a new file needs no
entry.

``--ci-report`` writes what was collected and what ran. The CI job that joins
the parts reads it with ``scripts/check_test_parts.py``.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

import pytest

SECONDS_FILE = Path(__file__).with_name("ci_part_seconds.json")
DEFAULT_SECONDS_PER_TEST = 0.2


def split_files(tests: Counter[str], seconds: dict[str, float], parts: int) -> dict[str, int]:
    """Give each file a part from 1 to ``parts``: longest first, to the emptiest part."""
    known = [f for f in tests if f in seconds]
    known_tests = sum(tests[f] for f in known)
    per_test = (
        sum(seconds[f] for f in known) / known_tests if known_tests else DEFAULT_SECONDS_PER_TEST
    )
    cost = {f: seconds.get(f, per_test * n) for f, n in tests.items()}
    load = dict.fromkeys(range(1, parts + 1), 0.0)
    chosen: dict[str, int] = {}
    for file in sorted(cost, key=lambda f: (-cost[f], f)):
        part = min(load, key=lambda p: (load[p], p))
        chosen[file] = part
        load[part] += cost[file]
    return chosen


def parse_part(value: str) -> tuple[int, int]:
    found = re.fullmatch(r"([0-9]+)/([0-9]+)", value)
    part, parts = (int(n) for n in found.groups()) if found else (0, 0)
    if not 1 <= part <= parts:
        raise pytest.UsageError(f"--ci-part must look like 2/4, not {value!r}")
    return part, parts


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("ci parts")
    group.addoption("--ci-part", default="1/1", help="Part to run, such as 2/4.")
    group.addoption("--ci-suite", default="", help="Which measured seconds to balance by.")
    group.addoption("--ci-report", default="", help="Write what ran to this JSON file.")


def pytest_configure(config: pytest.Config) -> None:
    config.pluginmanager.register(CiParts(config), "ci-parts-run")


class CiParts:
    def __init__(self, config: pytest.Config) -> None:
        self.part, self.parts = parse_part(config.getoption("--ci-part"))
        self.suite = config.getoption("--ci-suite")
        self.report = config.getoption("--ci-report")
        self.collected: list[str] = []
        self.outcomes: dict[str, str] = {}
        self.phases: dict[str, dict[str, float]] = {}

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config: pytest.Config, items: list) -> None:
        self.collected = [item.nodeid for item in items]
        tests = Counter(nodeid.split("::")[0] for nodeid in self.collected)
        seconds = json.loads(SECONDS_FILE.read_text()).get(self.suite, {})
        chosen = split_files(tests, seconds, self.parts)
        keep, drop = [], []
        for item in items:
            here = chosen[item.nodeid.split("::")[0]] == self.part
            (keep if here else drop).append(item)
        items[:] = keep
        if drop:
            config.hook.pytest_deselected(items=drop)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        phases = self.phases.setdefault(report.nodeid, {})
        phases[report.when] = phases.get(report.when, 0.0) + report.duration
        # A setup that passes is not yet a test that ran.
        before = self.outcomes.get(report.nodeid)
        if (
            report.when == "call"
            or (report.when == "setup" and not report.passed)
            or before is not None
            and (report.failed or (report.skipped and before == "passed"))
        ):
            self.outcomes[report.nodeid] = report.outcome

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        if exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED and self.collected:
            # More parts than files: this part is empty, the suite is not.
            exitstatus = session.exitstatus = pytest.ExitCode.OK
        if not self.report:
            return
        path = Path(self.report)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "part": self.part,
                    "parts": self.parts,
                    "exitstatus": int(exitstatus),
                    "collected": self.collected,
                    "outcomes": self.outcomes,
                    "phases": self.phases,
                }
            )
        )
