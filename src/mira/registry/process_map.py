"""The process map: what a company does, who answers for each job, and the work on it.

A map is imported data. One JSON file describes one map; a second load of the
same ``map.key`` updates it in place by job id. Nothing in this module names an
organization, a role or a brand.

RACI is stored as a standard plus variations. For each job the import works out
the set of lines the most variants share and stores that once with
``variant_id = ''``. Each other variant keeps only the roles where it differs;
``-`` as its letter means the role has no line in that variant.

A role may hold more than one letter on a job (``["A", "R"]``). Inside this
module a role's letters are one string, strongest first: ``"AR"``.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import Counter
from collections.abc import Iterable
from typing import Any
from uuid import uuid4

from mira.registry.db import RegistryDB, is_unique_violation
from mira.registry.model import RegistryError
from mira.registry.tables import work_key

LETTERS = ("R", "A", "C", "I")
# Strongest first. A role holding several letters on a job is stored as one
# string in this order ("AR"), and its single `letter` is the first of them.
STRENGTH = "ARCI"
NO_LINE = "-"
KINDS = ("business", "department")
REF_KINDS = ("standard", "number", "term")
SAID_BY = ("person", "agent")
LINK_STATES = ("placed", "suggested", "none")
MAP_KEY = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
MAX_JOBS = 5000
MAX_ROLES = 500
MAX_VARIANTS = 50
MAX_TEXT = 500
MAX_URL = 2000
MAX_JOB_WORK = 200
MAX_JOB_DECISIONS = 100

# The four RACI gap rules. A job can break several, on the standard or on a variant.
GAP_RULES: tuple[tuple[str, str], ...] = (
    ("no_roles", "A job with no RACI line"),
    ("no_accountable", "A job with no Accountable role"),
    ("many_accountable", "A job with more than one Accountable role"),
    ("no_responsible", "A job with no Responsible role"),
)


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:12]}"


# ── the import file ──────────────────────────────────────────────────


def _text(value: Any, field: str, *, required: bool = False, limit: int = MAX_TEXT) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise RegistryError(f"{field} must be text")
    value = value.strip()
    if required and not value:
        raise RegistryError(f"{field} is required")
    if len(value) > limit:
        raise RegistryError(f"{field} is longer than {limit} characters")
    return value


def _list(value: Any, field: str, limit: int) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise RegistryError(f"{field} must be a list")
    if len(value) > limit:
        raise RegistryError(f"{field} has more than {limit} entries")
    return value


def _dict(value: Any, field: str) -> dict:
    if not isinstance(value, dict):
        raise RegistryError(f"{field} must be an object")
    return value


def file_sha256(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def parse_file(payload: Any) -> dict:
    """Validate an import file and return it in one normal form. Raises ``RegistryError``.

    Nothing is written before the whole file is valid.
    """
    body = _dict(payload, "file")
    head = _dict(body.get("map"), "map")
    key = _text(head.get("key"), "map.key", required=True)
    if not MAP_KEY.fullmatch(key):
        raise RegistryError("map.key must be lower-case letters, digits, '-' or '_'")
    kind = _text(head.get("kind") or "business", "map.kind")
    if kind not in KINDS:
        raise RegistryError(f"map.kind must be one of {', '.join(KINDS)}")
    out: dict[str, Any] = {
        "map": {
            "key": key,
            "name": _text(head.get("name"), "map.name") or key,
            "kind": kind,
            "system": _text(head.get("system"), "map.system"),
        }
    }

    variants: list[str] = []
    for i, name in enumerate(_list(body.get("variants"), "variants", MAX_VARIANTS)):
        name = _text(name, f"variants[{i}]", required=True)
        if name in variants:
            raise RegistryError(f"variant {name!r} is listed twice")
        variants.append(name)
    out["variants"] = variants

    roles: list[dict] = []
    role_names: set[str] = set()
    for i, raw in enumerate(_list(body.get("roles"), "roles", MAX_ROLES)):
        raw = _dict(raw, f"roles[{i}]")
        name = _text(raw.get("name"), f"roles[{i}].name", required=True)
        if name in role_names:
            raise RegistryError(f"role {name!r} is listed twice")
        people = raw.get("people", 0)
        if isinstance(people, bool) or not isinstance(people, int) or people < 0:
            raise RegistryError(f"roles[{i}].people must be a whole number, 0 or more")
        role_names.add(name)
        roles.append(
            {"name": name, "group": _text(raw.get("group"), f"roles[{i}].group"), "people": people}
        )
    out["roles"] = roles

    jobs: list[dict] = []
    job_ids: set[str] = set()
    processes: list[str] = []
    for i, raw in enumerate(_list(body.get("jobs"), "jobs", MAX_JOBS)):
        where = f"jobs[{i}]"
        raw = _dict(raw, where)
        job_id = _text(raw.get("id"), f"{where}.id", required=True)
        if job_id in job_ids:
            raise RegistryError(f"job id {job_id!r} is listed twice")
        job_ids.add(job_id)
        process = _text(raw.get("process"), f"{where}.process", required=True)
        if process not in processes:
            processes.append(process)
        said_by = _text(raw.get("said_by") or "person", f"{where}.said_by")
        if said_by not in SAID_BY:
            raise RegistryError(f"{where}.said_by must be one of {', '.join(SAID_BY)}")
        jobs.append(
            {
                "id": job_id,
                "process": process,
                "activity": _text(raw.get("activity"), f"{where}.activity"),
                "title": _text(raw.get("title"), f"{where}.title", required=True),
                "said_by": said_by,
                "system_state": _text(raw.get("system_state"), f"{where}.system_state"),
                "system": _text(raw.get("system"), f"{where}.system"),
                "raci": _lines(raw.get("raci"), where, role_names, variants),
                "refs": _refs(raw.get("refs"), where),
                "work": _work(raw.get("work"), where),
            }
        )
    out["jobs"] = jobs

    groups: list[dict] = []
    seen_group: set[str] = set()
    seen_process: set[str] = set()
    for i, raw in enumerate(_list(body.get("groups"), "groups", MAX_ROLES)):
        raw = _dict(raw, f"groups[{i}]")
        name = _text(raw.get("name"), f"groups[{i}].name", required=True)
        if name in seen_group:
            raise RegistryError(f"group {name!r} is listed twice")
        seen_group.add(name)
        members = []
        for process in _list(raw.get("processes"), f"groups[{i}].processes", MAX_ROLES):
            process = _text(process, f"groups[{i}].processes", required=True)
            if process not in processes:
                raise RegistryError(f"group {name!r} names process {process!r} with no job")
            if process in seen_process:
                raise RegistryError(f"process {process!r} is in two groups")
            seen_process.add(process)
            members.append(process)
        groups.append(
            {
                "name": name,
                "note": _text(raw.get("note"), f"groups[{i}].note"),
                "processes": members,
            }
        )
    out["groups"] = groups
    return out


def line_letters(line: dict) -> str:
    """The letters of one line, strongest first. Accepts ``letters`` or a lone ``letter``."""
    have = line.get("letters")
    if isinstance(have, (list, tuple)):
        have = "".join(c for c in have if isinstance(c, str))
    text = have if isinstance(have, str) and have else line["letter"]
    if all(c in STRENGTH for c in text):
        return "".join(sorted(set(text), key=STRENGTH.index))
    return text  # NO_LINE ("-") passes through


def _letters(raw: dict, where: str) -> str:
    """Read ``letters`` (a list) and/or ``letter`` from an import line."""
    one = _text(raw.get("letter"), f"{where}.letter")
    many = raw.get("letters")
    if many is None:
        if one not in LETTERS:
            raise RegistryError(f"{where}.letter must be one of R, A, C, I")
        return one
    if not isinstance(many, list) or not many:
        raise RegistryError(f"{where}.letters must be a list of one or more of R, A, C, I")
    if any(not isinstance(x, str) or x not in LETTERS for x in many):
        raise RegistryError(f"{where}.letters must be a list of one or more of R, A, C, I")
    if len(set(many)) != len(many):
        raise RegistryError(f"{where}.letters lists a letter twice")
    letters = "".join(sorted(many, key=STRENGTH.index))
    if one and one != letters[0]:
        raise RegistryError(
            f"{where}.letter {one} and letters {''.join(many)} disagree; "
            f"letter must be the strongest letter, {letters[0]}"
        )
    return letters


def _lines(value: Any, where: str, role_names: set[str], variants: list[str]) -> list[dict]:
    lines: list[dict] = []
    for j, raw in enumerate(_list(value, f"{where}.raci", MAX_ROLES)):
        raw = _dict(raw, f"{where}.raci[{j}]")
        role = _text(raw.get("role"), f"{where}.raci[{j}].role", required=True)
        if role not in role_names:
            raise RegistryError(f"{where}.raci[{j}] names role {role!r} that roles does not list")
        letters = _letters(raw, f"{where}.raci[{j}]")
        named = [
            _text(v, f"{where}.raci[{j}].variants", required=True)
            for v in _list(raw.get("variants"), f"{where}.raci[{j}].variants", MAX_VARIANTS)
        ]
        for v in named:
            if v not in variants:
                raise RegistryError(f"{where}.raci[{j}] names variant {v!r} that variants omits")
        # No variants named means every variant (or the one standard when there are none).
        lines.append({"role": role, "letter": letters[0], "letters": letters, "variants": named})
    # Fail now if one role has two letters in the same variant.
    effective(lines, variants)
    return lines


def _refs(value: Any, where: str) -> list[dict]:
    refs: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for j, raw in enumerate(_list(value, f"{where}.refs", MAX_ROLES)):
        raw = _dict(raw, f"{where}.refs[{j}]")
        kind = _text(raw.get("kind"), f"{where}.refs[{j}].kind")
        if kind not in REF_KINDS:
            raise RegistryError(f"{where}.refs[{j}].kind must be one of {', '.join(REF_KINDS)}")
        title = _text(raw.get("title"), f"{where}.refs[{j}].title", required=True)
        url = _text(raw.get("url"), f"{where}.refs[{j}].url", limit=MAX_URL)
        if url and not re.match(r"^https?://", url, re.IGNORECASE):
            raise RegistryError(f"{where}.refs[{j}].url must start with http:// or https://")
        if (kind, title) in seen:
            raise RegistryError(f"{where}.refs lists {kind} {title!r} twice")
        seen.add((kind, title))
        refs.append({"kind": kind, "title": title, "url": url})
    return refs


def _work(value: Any, where: str) -> list[str]:
    out: list[str] = []
    for j, raw in enumerate(_list(value, f"{where}.work", 5000)):
        ticket = _text(raw, f"{where}.work[{j}]", required=True)
        if not work_key(ticket):
            raise RegistryError(f"{where}.work[{j}] is not a ticket key")
        key = work_key(ticket)
        if key not in out:
            out.append(key)
    return out


# ── standard and variation ───────────────────────────────────────────


def effective(lines: Iterable[dict], variants: list[str]) -> dict[str, dict[str, str]]:
    """Each variant's role-to-letter lines. With no variants, one entry keyed ``''``."""
    names = variants or [""]
    out: dict[str, dict[str, str]] = {v: {} for v in names}
    for line in lines:
        for v in line["variants"] or names:
            mine = line_letters(line)
            have = out[v].get(line["role"])
            if have is not None and have != mine:
                raise RegistryError(
                    f"role {line['role']!r} has letters {have} and {mine}"
                    + (f" in variant {v!r}" if v else "")
                )
            out[v][line["role"]] = mine
    return out


def split_raci(
    lines: Iterable[dict], variants: list[str]
) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """The standard lines and each variant's differences from them.

    The standard is the line set the most variants share; a tie goes to the
    variant listed first. A variant that matches the standard has no entry.
    """
    per = effective(lines, variants)
    names = variants or [""]
    counts = Counter(json.dumps(sorted(per[v].items())) for v in names)
    best = max(counts.values())
    standard = next(per[v] for v in names if counts[json.dumps(sorted(per[v].items()))] == best)
    overrides: dict[str, dict[str, str]] = {}
    for v in variants:
        diff = {
            role: per[v].get(role, NO_LINE)
            for role in sorted(set(per[v]) | set(standard))
            if per[v].get(role, NO_LINE) != standard.get(role, NO_LINE)
        }
        if diff:
            overrides[v] = diff
    return dict(standard), overrides


def apply_overrides(standard: dict[str, str], override: dict[str, str] | None) -> dict[str, str]:
    out = dict(standard)
    for role, letter in (override or {}).items():
        if letter == NO_LINE:
            out.pop(role, None)
        else:
            out[role] = letter
    return out


def gap_rules(raci: dict[str, str]) -> list[str]:
    """The rules a role-to-letters set breaks. Counts roles, not letters."""
    if not raci:
        return ["no_roles"]
    letters = Counter(ltr for have in raci.values() for ltr in set(have))
    broken = []
    if letters["A"] == 0:
        broken.append("no_accountable")
    if letters["A"] > 1:
        broken.append("many_accountable")
    if letters["R"] == 0:
        broken.append("no_responsible")
    return broken


def job_gaps(
    standard: dict[str, str], overrides: dict[str, dict[str, str]], variants: list[str]
) -> list[dict]:
    """Every gap on a job: the standard first, then each variant that breaks a rule."""
    found = [{"rule": r, "variant": ""} for r in gap_rules(standard)]
    for v in variants:
        if v in overrides:
            found += [
                {"rule": r, "variant": v}
                for r in gap_rules(apply_overrides(standard, overrides[v]))
            ]
    return found


# ── the import ───────────────────────────────────────────────────────


class _Table:
    """Sync one table's rows by natural key: insert, update and delete."""

    def __init__(
        self, db: RegistryDB, table: str, key_cols: tuple[str, ...], cols: tuple[str, ...]
    ):
        self.db, self.table, self.key_cols, self.cols = db, table, key_cols, cols
        self.counts = {"added": 0, "changed": 0, "removed": 0}

    def existing(self, where: str, params: list) -> dict[tuple, dict]:
        names = ("id", *self.key_cols, *self.cols)
        rows = self.db.execute(f"SELECT {', '.join(names)} FROM {self.table} WHERE {where}", params)
        out = {}
        for r in rows:
            row = dict(zip(names, r, strict=True))
            out[tuple(row[c] for c in self.key_cols)] = row
        return out

    def sync(
        self,
        have: dict[tuple, dict],
        want: dict[tuple, dict],
        fixed: dict[str, Any],
        *,
        apply: bool,
        prefix: str,
        touch: dict[str, Any] | None = None,
    ) -> dict[tuple, str]:
        """Make ``have`` match ``want``. Returns each wanted key's row id."""
        ids: dict[tuple, str] = {}
        for key, values in want.items():
            row = have.get(key)
            if row is None:
                self.counts["added"] += 1
                ids[key] = _new_id(prefix)
                if apply:
                    cols = {**fixed, **dict(zip(self.key_cols, key, strict=True)), **values}
                    marks = ", ".join("?" for _ in range(len(cols) + 1))
                    self.db.execute(
                        f"INSERT INTO {self.table} ({', '.join(('id', *cols))}) VALUES ({marks})",
                        [ids[key], *cols.values()],
                    )
                continue
            ids[key] = row["id"]
            changed = {c: v for c, v in values.items() if row.get(c) != v}
            if changed:
                self.counts["changed"] += 1
                if apply:
                    changed |= touch or {}
                    sets = ", ".join(f"{c} = ?" for c in changed)
                    self.db.execute(
                        f"UPDATE {self.table} SET {sets} WHERE id = ?",
                        [*changed.values(), row["id"]],
                    )
        for key, row in have.items():
            if key not in want:
                self.counts["removed"] += 1
                if apply:
                    self.db.execute(f"DELETE FROM {self.table} WHERE id = ?", [row["id"]])
        return ids


NODE_COLS = (
    "parent_id",
    "title",
    "sort_order",
    "group_name",
    "group_note",
    "group_order",
    "said_by",
    "system_state",
    "system_name",
)


def import_map(
    db: RegistryDB, payload: Any, *, actor: str, dry_run: bool = True, now: float | None = None
) -> dict:
    """Load one map file, or with ``dry_run`` report what a load would do and write nothing.

    A second load of the same ``map.key`` updates rows by job id. A job that
    has placed work is never deleted; it is reported in ``kept_jobs``.
    """
    data = parse_file(payload)
    now = time.time() if now is None else now
    try:
        with db.transaction():
            report = _import(db, data, actor, not dry_run, now, file_sha256(payload))
    except RegistryError:
        raise
    except Exception as exc:
        if is_unique_violation(exc):
            raise RegistryError("another import of this map is running; try again") from None
        raise
    report["dry_run"] = dry_run
    return report


def _import(db: RegistryDB, data: dict, actor: str, apply: bool, now: float, digest: str) -> dict:
    head = data["map"]
    found = db.execute(
        "SELECT id, name, kind, system_name FROM map_maps WHERE map_key = ?", [head["key"]]
    )
    map_id = found[0][0] if found else _new_id("map")
    if apply and not found:
        db.execute(
            "INSERT INTO map_maps (id, map_key, name, kind, system_name, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [map_id, head["key"], head["name"], head["kind"], head["system"], now, now],
        )
    elif apply and tuple(found[0][1:]) != (head["name"], head["kind"], head["system"]):
        db.execute(
            "UPDATE map_maps SET name = ?, kind = ?, system_name = ?, updated_at = ? WHERE id = ?",
            [head["name"], head["kind"], head["system"], now, map_id],
        )
    scope = ("map_id = ?", [map_id])
    fixed = {"map_id": map_id}
    counts: dict[str, Any] = {}

    variants = _Table(db, "map_variants", ("name",), ("sort_order",))
    variant_ids = variants.sync(
        variants.existing(*scope),
        {(n,): {"sort_order": i} for i, n in enumerate(data["variants"])},
        fixed,
        apply=apply,
        prefix="mvr",
    )
    counts["variants"] = variants.counts

    roles = _Table(db, "map_roles", ("name",), ("group_name", "people", "sort_order"))
    role_ids = roles.sync(
        roles.existing(*scope),
        {
            (r["name"],): {"group_name": r["group"], "people": r["people"], "sort_order": i}
            for i, r in enumerate(data["roles"])
        },
        fixed,
        apply=apply,
        prefix="mrl",
    )
    counts["roles"] = roles.counts

    nodes = _Table(db, "map_nodes", ("node_kind", "ext_id"), NODE_COLS)
    have_nodes = nodes.existing(*scope)
    kept = _kept_jobs(db, map_id, {j["id"] for j in data["jobs"]}, have_nodes)
    want_nodes = _plan_nodes(data)
    _hold(want_nodes, have_nodes, kept)
    node_ids: dict[tuple, str] = {}
    for kind in ("process", "activity", "job"):
        want = {}
        for key, values in want_nodes[kind].items():
            values = dict(values)
            parent = values.pop("_parent", None)
            if parent is not None:
                values["parent_id"] = node_ids[parent]
            want[key] = values
        have = {k: v for k, v in have_nodes.items() if k[0] == kind}
        node_ids |= nodes.sync(
            have,
            want,
            {**fixed, "created_at": now, "updated_at": now},
            apply=apply,
            prefix="mnd",
            touch={"updated_at": now},
        )
    counts["nodes"] = nodes.counts
    if apply:
        # A person-said job has nothing to confirm.
        db.execute(
            "UPDATE map_nodes SET confirmed_by = '', confirmed_at = 0 "
            "WHERE map_id = ? AND said_by <> 'agent' AND confirmed_by <> ''",
            [map_id],
        )

    job_node = {j["id"]: node_ids[("job", j["id"])] for j in data["jobs"]}
    held = {have_nodes[("job", k["id"])]["id"] for k in kept}
    counts["raci"] = _sync_raci(db, data, map_id, job_node, role_ids, variant_ids, apply, held)
    counts["refs"] = _sync_refs(db, data, map_id, job_node, apply, scope, held)
    if apply:
        _drop_orphans(db, map_id)

    placed, skipped, unchanged = _place_work(db, data, map_id, job_node, actor, now, apply)
    counts["work"] = {"placed": len(placed), "skipped": len(skipped), "unchanged": unchanged}
    counts["jobs"] = {"total": len(data["jobs"]) + len(kept), "kept": len(kept)}
    if apply:
        db.execute(
            "INSERT INTO map_imports (id, map_id, actor, file_sha256, counts, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [_new_id("mim"), map_id, actor, digest, json.dumps(counts, sort_keys=True), now],
        )
    return {
        "map": head["key"],
        "created": not found,
        "counts": counts,
        "kept_jobs": kept,
        "work_placed": placed,
        "work_skipped": skipped,
        "file_sha256": digest,
    }


def _kept_jobs(
    db: RegistryDB, map_id: str, in_file: set[str], have: dict[tuple, dict]
) -> list[dict]:
    """Jobs the file no longer lists that still have placed work."""
    rows = db.execute(
        "SELECT n.ext_id, l.work_id FROM map_nodes n JOIN map_work_links l ON l.node_id = n.id "
        "WHERE n.map_id = ? AND n.node_kind = 'job' AND l.state = 'placed' ORDER BY n.ext_id, l.work_id",
        [map_id],
    )
    work: dict[str, list[str]] = {}
    for ext, work_id in rows:
        if ext not in in_file:
            work.setdefault(ext, []).append(work_id)
    return [
        {"id": ext, "title": have[("job", ext)]["title"], "work": ids} for ext, ids in work.items()
    ]


def _plan_nodes(data: dict) -> dict[str, dict[tuple, dict]]:
    group_of: dict[str, tuple[dict, int]] = {}
    for gi, group in enumerate(data["groups"]):
        for process in group["processes"]:
            group_of[process] = (group, gi)
    plan: dict[str, dict[tuple, dict]] = {"process": {}, "activity": {}, "job": {}}
    blank = {"group_name": "", "group_note": "", "group_order": 0, "said_by": "person"}
    for i, job in enumerate(data["jobs"]):
        process = job["process"]
        pkey = ("process", process)
        if pkey not in plan["process"]:
            group, gi = group_of.get(process, ({"name": "", "note": ""}, len(data["groups"])))
            plan["process"][pkey] = {
                **blank,
                "parent_id": "",
                "title": process,
                "sort_order": len(plan["process"]),
                "group_name": group["name"],
                "group_note": group["note"],
                "group_order": gi,
                "system_state": "",
                "system_name": "",
            }
        parent = pkey
        if job["activity"]:
            # JSON, not a joined string: a slash in a name must not merge two activities.
            akey = (
                "activity",
                json.dumps([process, job["activity"]], ensure_ascii=False, separators=(",", ":")),
            )
            if akey not in plan["activity"]:
                plan["activity"][akey] = {
                    **blank,
                    "_parent": pkey,
                    "title": job["activity"],
                    "sort_order": len(plan["activity"]),
                    "system_state": "",
                    "system_name": "",
                }
            parent = akey
        plan["job"][("job", job["id"])] = {
            **blank,
            "_parent": parent,
            "title": job["title"],
            "sort_order": i,
            "said_by": job["said_by"],
            "system_state": job["system_state"],
            "system_name": job["system"],
        }
    return plan


def _hold(plan: dict, have: dict[tuple, dict], kept: list[dict]) -> None:
    """Keep a job with placed work, and the activity and process above it, as they are."""
    by_id = {v["id"]: (k, v) for k, v in have.items()}
    for job in kept:
        key: tuple | None = ("job", job["id"])
        while key and key in have:
            held = have[key]
            plan[key[0]].setdefault(key, {c: held[c] for c in NODE_COLS})
            key = by_id[held["parent_id"]][0] if held["parent_id"] in by_id else None


def _row(letters: str) -> dict:
    """The stored columns for one role's letters: the strongest, and all of them."""
    return {"letter": letters[0], "letters": letters}


def _sync_raci(
    db: RegistryDB,
    data: dict,
    map_id: str,
    job_node: dict[str, str],
    role_ids: dict[tuple, str],
    variant_ids: dict[tuple, str],
    apply: bool,
    kept: set[str],
) -> dict:
    table = _Table(db, "map_raci", ("node_id", "role_id", "variant_id"), ("letter", "letters"))
    # Every row of the map but a kept job's: rows of a dropped job count as removed.
    have = {k: v for k, v in table.existing("map_id = ?", [map_id]).items() if k[0] not in kept}
    for row in have.values():
        # A row written before `letters` existed reads as its single letter.
        row["letters"] = row["letters"] or row["letter"]
    want: dict[tuple, dict] = {}
    for job in data["jobs"]:
        standard, overrides = split_raci(job["raci"], data["variants"])
        node = job_node[job["id"]]
        for role, letter in standard.items():
            want[(node, role_ids[(role,)], "")] = _row(letter)
        for variant, diff in overrides.items():
            for role, letter in diff.items():
                want[(node, role_ids[(role,)], variant_ids[(variant,)])] = _row(letter)
    table.sync(have, want, {"map_id": map_id}, apply=apply, prefix="mrc")
    return table.counts


def _sync_refs(
    db: RegistryDB,
    data: dict,
    map_id: str,
    job_node: dict[str, str],
    apply: bool,
    scope: tuple,
    kept: set[str],
) -> dict:
    table = _Table(db, "map_refs", ("node_id", "ref_kind", "title"), ("url", "sort_order"))
    have = {k: v for k, v in table.existing(*scope).items() if k[0] not in kept}
    want = {
        (job_node[j["id"]], r["kind"], r["title"]): {"url": r["url"], "sort_order": i}
        for j in data["jobs"]
        for i, r in enumerate(j["refs"])
    }
    table.sync(have, want, {"map_id": map_id}, apply=apply, prefix="mrf")
    return table.counts


def _drop_orphans(db: RegistryDB, map_id: str) -> None:
    """Remove lines that point at a deleted job, role or variant."""
    live_nodes = "SELECT id FROM map_nodes WHERE map_id = ?"
    for table in ("map_raci", "map_refs"):
        db.execute(
            f"DELETE FROM {table} WHERE map_id = ? AND node_id NOT IN ({live_nodes})",
            [map_id, map_id],
        )
    db.execute(
        f"DELETE FROM map_work_links WHERE map_id = ? AND node_id <> '' AND node_id NOT IN ({live_nodes})",
        [map_id, map_id],
    )
    db.execute(
        "DELETE FROM map_raci WHERE map_id = ? AND role_id NOT IN (SELECT id FROM map_roles WHERE map_id = ?)",
        [map_id, map_id],
    )
    db.execute(
        "DELETE FROM map_raci WHERE map_id = ? AND variant_id <> '' "
        "AND variant_id NOT IN (SELECT id FROM map_variants WHERE map_id = ?)",
        [map_id, map_id],
    )


def _place_work(
    db: RegistryDB,
    data: dict,
    map_id: str,
    job_node: dict[str, str],
    actor: str,
    now: float,
    apply: bool,
) -> tuple[list[dict], list[dict], int]:
    """Place each ``work`` ticket that exists and has no placed job in this map."""
    wanted = [(w, j["id"]) for j in data["jobs"] for w in j["work"]]
    if not wanted:
        return [], [], 0
    corpus: dict[str, str] = {}
    keys = sorted({w for w, _ in wanted})
    for start in range(0, len(keys), 500):
        batch = keys[start : start + 500]
        marks = ", ".join("?" for _ in batch)
        corpus.update(
            {
                r[0]: r[1]
                for r in db.execute(
                    f"SELECT id, corpus_id FROM registry_work WHERE id IN ({marks})", batch
                )
            }
        )
    links = {
        r[0]: (r[1], r[2], r[3])
        for r in db.execute(
            "SELECT work_id, node_id, state, id FROM map_work_links WHERE map_id = ?", [map_id]
        )
    }
    placed: list[dict] = []
    skipped: list[dict] = []
    unchanged = 0
    claimed: set[str] = set()
    for work_id, job_id in wanted:
        node = job_node[job_id]
        if work_id not in corpus:
            skipped.append({"work": work_id, "job": job_id, "reason": "no_ticket"})
            continue
        have = links.get(work_id)
        if work_id in claimed or (have and have[1] == "placed" and have[0] != node):
            skipped.append({"work": work_id, "job": job_id, "reason": "already_placed"})
            continue
        claimed.add(work_id)
        if have and have[1] == "placed":
            unchanged += 1
            continue
        placed.append({"work": work_id, "job": job_id})
        if not apply:
            continue
        if have:
            db.execute(
                "UPDATE map_work_links SET node_id = ?, state = 'placed', actor = ?, reason = 'import', "
                "updated_at = ? WHERE id = ?",
                [node, actor, now, have[2]],
            )
        else:
            db.execute(
                "INSERT INTO map_work_links (id, map_id, node_id, work_id, state, actor, reason, "
                "corpus_id, created_at, updated_at) VALUES (?, ?, ?, ?, 'placed', ?, 'import', ?, ?, ?)",
                [_new_id("mwl"), map_id, node, work_id, actor, corpus[work_id], now, now],
            )
    return placed, skipped, unchanged
