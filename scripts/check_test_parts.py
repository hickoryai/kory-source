#!/usr/bin/env python3
"""Join the reports of one test run's parallel parts (``tests/ci_parts.py``).

Exits 1 unless every part is there, passed and collected the same tests, and
every collected test ran in exactly one part. ``--seconds`` instead prints the
measured seconds per file of a complete run, for one suite of
``tests/ci_part_seconds.json``.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path


def problems(reports: list[dict]) -> list[str]:
    if not reports:
        return ["no part left a report"]
    found = []
    parts = reports[0]["parts"]
    present = sorted(r["part"] for r in reports)
    if present != list(range(1, parts + 1)):
        found.append(f"expected parts 1 to {parts}, got reports of {present}")
    collected = Counter(reports[0]["collected"])
    if not collected:
        found.append("no test was collected")
    for r in reports:
        if r["exitstatus"] != 0:
            found.append(f"part {r['part']} ended with pytest exit status {r['exitstatus']}")
        if r["parts"] != parts or Counter(r["collected"]) != collected:
            found.append(f"part {r['part']} split or collected the suite differently")
    ran = Counter(t for r in reports for t in r["outcomes"])
    for label, tests in (("did not run", collected - ran), ("ran more than once", ran - collected)):
        if tests:
            found.append(f"{tests.total()} tests {label}, such as {sorted(tests)[:3]}")
    return found


def file_seconds(reports: list[dict]) -> dict[str, float]:
    total: Counter[str] = Counter()
    for r in reports:
        for test, phases in r["phases"].items():
            total[test.split("::")[0]] += sum(phases.values())
    return {f: round(s, 1) for f, s in sorted(total.items())}


def summary(reports: list[dict]) -> str:
    lines = ["| Part | Passed | Skipped | Setup s | Test s |", "|---|---|---|---|---|"]
    whole: Counter[str] = Counter()
    for r in sorted(reports, key=lambda r: r["part"]):
        counts = Counter(r["outcomes"].values())
        whole += counts
        setup = sum(p.get("setup", 0) for p in r["phases"].values())
        rest = sum(sum(p.values()) for p in r["phases"].values()) - setup
        lines.append(
            f"| {r['part']}/{r['parts']} | {counts['passed']} | {counts['skipped']} "
            f"| {setup:.0f} | {rest:.0f} |"
        )
    lines.append(f"| all | {whole['passed']} | {whole['skipped']} | | |")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="Folder with the parts' JSON reports.")
    parser.add_argument("--seconds", action="store_true", help="Print the seconds per file.")
    args = parser.parse_args()
    reports = [json.loads(p.read_text()) for p in sorted(args.folder.rglob("*.json"))]
    found = problems(reports)
    if args.seconds:
        if not found:
            print(json.dumps(file_seconds(reports), indent=2))
    elif reports:
        print(summary(reports))
    for line in found:
        print(f"Error: {line}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
