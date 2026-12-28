"""Operator command that reports what Jev changed.

``python -m mira.registry.jev_report [--days 14] [--follow-up-minutes 30]``

Joins the records in ``jev_records`` to later reads by id and to conflict
outcomes, and prints JSON on stdout. It reads only, and prints counts, rates
and timings: no ids and no text. A measure with no data is null.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from collections import Counter, defaultdict
from typing import Any

from mira.registry.db import SEARCH_SECONDS
from mira.tracing import datadog

# An owner's answer to an open conflict. Either one confirms it was real.
_RULED = ("kept_existing", "superseded_existing")


def _rate(part: float, whole: float) -> float | None:
    return round(part / whole, 4) if whole else None


def _percentile(values: list[float], share: float) -> float | None:
    if not values:
        return None
    return round(sorted(values)[math.ceil(share * len(values)) - 1], 1)


def _timeout_plus_busy_rate(outcomes: Counter[str]) -> float | None:
    return _rate(outcomes["timeout"] + outcomes["busy"], sum(outcomes.values()))


def _calls(db: Any, since: float) -> dict:
    rows = db.execute(
        "SELECT mode, outcome, latency_ms, search_ms, pool_size, flagged, promoted, jev_only_ids, "
        "after_first_ms FROM registry_jev_calls WHERE created_at >= ?",
        (since,),
    )
    out: dict[str, Any] = {}
    for mode in ("search", "conflict"):
        mine = [r for r in rows if r[0] == mode]
        latency = [r[2] for r in mine]
        outcomes = Counter(r[1] for r in mine)
        out[mode] = {
            "calls": len(mine),
            "outcomes": dict(sorted(outcomes.items())),
            "timeout_plus_busy_rate": _timeout_plus_busy_rate(outcomes),
            "latency_ms_p50": _percentile(latency, 0.5),
            "latency_ms_p95": _percentile(latency, 0.95),
            "pool": sum(r[4] for r in mine),
            "flagged": sum(r[5] for r in mine),
            "promoted": sum(r[6] for r in mine),
            "jev_only": sum(len(json.loads(r[7])) for r in mine),
        }
    searches = [r for r in rows if r[0] == "search"]
    out["search"]["search_ms_p95"] = _percentile([r[3] for r in searches], 0.95)
    # Rows written before this timing existed have none.
    after = [r[8] for r in searches if r[8] is not None]
    out["search"]["after_first_ms_p50"] = _percentile(after, 0.5)
    out["search"]["after_first_ms_p95"] = _percentile(after, 0.95)
    # The deadline does not count the time spent on Jev.
    out["search"]["at_deadline"] = sum(r[3] - r[2] >= SEARCH_SECONDS * 1000 for r in searches)
    return out


def _follow_ups(db: Any, since: float, window: float) -> dict:
    """Reads by id that name a row of the same caller's recent search.

    A read belongs to that caller's latest search within ``window`` seconds
    that has one of its ids. Other reads are not follow-ups.
    """
    searches: dict[str, list[tuple[float, set, set]]] = defaultdict(list)
    for reader, at, words, only in db.execute(
        "SELECT reader, created_at, word_ids, jev_only_ids FROM registry_jev_calls "
        "WHERE mode = 'search' AND created_at >= ? ORDER BY created_at DESC",
        (since,),
    ):
        searches[reader].append((at, set(json.loads(words)), set(json.loads(only))))
    total = jev_only = 0
    for reader, at, raw in db.execute(
        "SELECT reader, created_at, decision_ids FROM registry_jev_reads WHERE created_at >= ?",
        (since,),
    ):
        ids = set(json.loads(raw))
        for searched, words, only in searches[reader]:
            if 0 <= at - searched <= window and ids & (words | only):
                total += 1
                jev_only += bool(ids & only)
                break
    return {"reads": total, "jev_only_reads": jev_only, "jev_only_share": _rate(jev_only, total)}


def _conflicts(db: Any, since: float) -> dict:
    """Judge turns and confirmed contradictions by how the candidate was found."""
    turns: Counter[str] = Counter()
    compatible: Counter[str] = Counter()
    # A pair judged more than once counts under the source that found it first.
    pairs: dict[frozenset, str] = {}
    for new, old, source, relation in db.execute(
        "SELECT object_id, candidate_id, source, relation FROM registry_conflict_judgments "
        "WHERE created_at >= ? ORDER BY created_at",
        (since,),
    ):
        turns[source] += 1
        if relation == "none":
            compatible[source] += 1
        else:
            pairs.setdefault(frozenset((new, old)), source)
    ruled = {
        frozenset(row)
        for row in db.execute(
            "SELECT source_id, target_id FROM registry_relationships "
            "WHERE type = 'conflicts_with' AND status IN (?, ?)",
            _RULED,
        )
    }
    found = Counter(pairs.values())
    confirmed = Counter(source for pair, source in pairs.items() if pair in ruled)

    def group(sources: list[str]) -> dict:
        judged = sum(turns[s] for s in sources)
        fine = sum(compatible[s] for s in sources)
        return {
            "judge_turns": judged,
            "compatible": fine,
            "compatible_rate": _rate(fine, judged),
            "contradictions": sum(found[s] for s in sources),
            "confirmed": sum(confirmed[s] for s in sources),
        }

    return {
        "by_source": {s: group([s]) for s in sorted(turns)},
        "code_only": group([s for s in turns if s != "jev"]),
        "jev_only": group(["jev"]),
    }


def report(db: Any, *, since: float, follow_up_seconds: float) -> dict:
    calls = _calls(db, since)
    follow_ups = _follow_ups(db, since, follow_up_seconds)
    conflicts = _conflicts(db, since)
    code, only = conflicts["code_only"], conflicts["jev_only"]
    outcomes = Counter(calls["search"]["outcomes"]) + Counter(calls["conflict"]["outcomes"])
    rates = (only["compatible_rate"], code["compatible_rate"])
    p95 = calls["search"]["search_ms_p95"]
    return {
        "measures": {
            "follow_up_reads_naming_a_jev_only_row": {
                "value": follow_ups["jev_only_share"],
                "bar": "0.15 or more",
            },
            "confirmed_contradictions_jev_only_over_code_only": {
                "value": _rate(only["confirmed"], code["confirmed"]),
                "bar": "0.10 or more",
            },
            "compatible_judge_turn_rate_jev_only_over_code_only": {
                "value": None if None in rates else _rate(*rates),
                "bar": "under 2",
            },
            "search_p95_seconds": {
                "value": None if p95 is None else round(p95 / 1000, 3),
                "bar": "under 3",
            },
            "timeout_plus_busy_rate": {
                "value": _timeout_plus_busy_rate(outcomes),
                "bar": "under 0.05",
            },
        },
        "calls": calls,
        "follow_ups": follow_ups,
        "conflicts": conflicts,
    }


@datadog.command("registry.jev_report")
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mira.registry.jev_report")
    parser.add_argument("--days", type=float, default=14, help="how far back to read")
    parser.add_argument(
        "--follow-up-minutes",
        type=float,
        default=30,
        help="how soon after a search a read by id counts as its follow-up",
    )
    args = parser.parse_args(argv)
    from mira.registry import get_registry

    registry = get_registry()
    assert registry is not None
    with registry.work_reader() as reader:
        result = report(
            reader.db,
            since=time.time() - args.days * 86400,
            follow_up_seconds=args.follow_up_minutes * 60,
        )
    sys.stdout.write(json.dumps({"days": args.days, **result}, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
