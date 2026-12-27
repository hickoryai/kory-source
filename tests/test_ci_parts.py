"""The parallel CI parts together run the whole suite, and a gap fails the join."""

from __future__ import annotations

from collections import Counter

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


@pytest.mark.parametrize("value", ["0/4", "5/4", "4", "a/b", ""])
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
