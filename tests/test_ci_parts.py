"""The parallel CI parts together run the whole suite, and a gap fails the join."""

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest
from scripts.check_test_parts import problems

from tests.ci_parts import parse_part, split_files


def test_every_file_gets_one_part_and_the_parts_are_balanced():
    tests = Counter({"slow": 1, "a": 10, "b": 10, "c": 10, "new": 20})
    chosen = split_files(tests, {"slow": 90.0, "a": 30.0, "b": 30.0, "c": 30.0, "gone": 5.0}, 2)
    assert chosen.keys() == tests.keys()
    assert set(chosen.values()) == {1, 2}
    # The unmeasured file counts by its tests (here the longest), so it does not join "slow".
    assert chosen["new"] != chosen["slow"]


@pytest.mark.parametrize("value", ["0/4", "5/4", "4", "a/b", "", "²/4"])
def test_a_wrong_part_is_refused(value):
    with pytest.raises(pytest.UsageError):
        parse_part(value)


def _reports() -> list[dict]:
    return [
        {
            "part": n,
            "parts": 2,
            "exitstatus": 0,
            "collected": ["f1::a", "f2::b"],
            "outcomes": {test: "passed"},
            "phases": {},
        }
        for n, test in ((1, "f1::a"), (2, "f2::b"))
    ]


def test_the_join_accepts_a_complete_run_only():
    assert problems(_reports()) == []
    assert problems([])
    assert "got reports of [1]" in problems(_reports()[:1])[0]

    failed = _reports()
    failed[1]["exitstatus"] = 1
    assert problems(failed) == ["part 2 ended with pytest exit status 1"]

    unlike = _reports()
    unlike[1]["collected"] = ["f1::a"]
    assert problems(unlike) == ["part 2 split or collected the suite differently"]

    lost = _reports()
    lost[1]["outcomes"] = {}
    assert problems(lost) == ["1 tests did not run, such as ['f2::b']"]

    twice = _reports()
    twice[1]["outcomes"]["f1::a"] = "passed"
    assert problems(twice) == ["1 tests ran more than once, such as ['f1::a']"]


def _run_part(folder: Path, part: str, *options: str) -> int:
    root = Path(__file__).parents[1]
    (folder / "pytest.ini").write_text("[pytest]\n")
    report = folder / "reports" / f"{part[0]}.json"
    command = [sys.executable, "-m", "pytest", "-q", "-p", "tests.ci_parts", "--ci-part", part]
    command += ["--ci-report", str(report), "-c", str(folder / "pytest.ini")]
    return subprocess.run(
        [*command, *options, str(folder)], cwd=root, capture_output=True
    ).returncode


def _join(folder: Path, *options: str) -> subprocess.CompletedProcess:
    script = Path(__file__).parents[1] / "scripts" / "check_test_parts.py"
    command = [sys.executable, str(script), str(folder / "reports"), *options]
    return subprocess.run(command, capture_output=True, text=True)


def test_an_empty_part_joins_and_a_test_that_only_set_up_does_not(tmp_path):
    (tmp_path / "test_one.py").write_text(
        "import pytest\n\n\ndef test_a():\n    pass\n\n\n"
        "@pytest.mark.skip\ndef test_b():\n    pass\n"
    )
    assert _run_part(tmp_path, "1/2") == 0
    incomplete = _join(tmp_path, "--seconds")
    assert incomplete.returncode == 1 and incomplete.stdout == ""
    assert _run_part(tmp_path, "2/2") == 0
    assert _join(tmp_path).returncode == 0
    assert list(json.loads(_join(tmp_path, "--seconds").stdout)) == ["test_one.py"]

    assert _run_part(tmp_path, "1/2", "--setup-only") == 0
    assert "1 tests did not run" in _join(tmp_path).stderr


def test_a_skip_in_teardown_neither_counts_as_a_run_nor_hides_a_failure(tmp_path):
    (tmp_path / "test_one.py").write_text(
        "import pytest\n\n\n@pytest.fixture\ndef late():\n    yield\n    pytest.skip('late')\n\n\n"
        "def test_a(late):\n    assert False\n"
    )
    teardowns = tmp_path / "teardowns.txt"
    (tmp_path / "conftest.py").write_text(
        "def pytest_runtest_logreport(report):\n"
        "    if report.when == 'teardown':\n"
        f"        open({str(teardowns)!r}, 'a').write(report.outcome)\n"
    )
    report = tmp_path / "reports" / "1.json"
    assert _run_part(tmp_path, "1/1", "--setup-only") == 0
    assert teardowns.read_text() == "skipped"
    assert json.loads(report.read_text())["outcomes"] == {}
    assert _run_part(tmp_path, "1/1") == pytest.ExitCode.TESTS_FAILED
    assert json.loads(report.read_text())["outcomes"] == {"test_one.py::test_a": "failed"}


def test_a_suite_without_tests_still_fails(tmp_path):
    assert _run_part(tmp_path, "1/2") == pytest.ExitCode.NO_TESTS_COLLECTED
