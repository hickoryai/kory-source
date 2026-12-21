"""Operator command that loads process map files.

``python -m mira.registry.process_map_import FILE [FILE...] [--dry-run]``

Each file is one map (see ``process_map``). Every file is read and validated
before any is loaded, so a bad file in the list loads nothing. ``--dry-run``
runs the same import and writes nothing. The report is JSON on stdout and
never echoes file content.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from mira.registry import process_map
from mira.registry.model import RegistryError


class Refused(Exception):
    """A file or the run is refused. The message names the file and field, never content."""


def read_files(paths: list[str]) -> list[tuple[str, dict]]:
    """Read and validate every file. Raises ``Refused`` on the first bad one."""
    out: list[tuple[str, dict]] = []
    seen: set[str] = set()
    for raw in paths:
        name = Path(raw).name
        try:
            payload = json.loads(Path(raw).read_text(encoding="utf-8"))
        except OSError:
            raise Refused(f"{name}: cannot read the file") from None
        except UnicodeDecodeError:
            raise Refused(f"{name}: cannot read the file") from None
        except ValueError:
            raise Refused(f"{name}: not valid JSON") from None
        try:
            key = process_map.parse_file(payload)["map"]["key"]
        except RegistryError as exc:
            raise Refused(f"{name}: {exc}") from None
        if key in seen:
            raise Refused(f"{name}: map key {key!r} appears in more than one file")
        seen.add(key)
        out.append((name, payload))
    return out


def run(paths: list[str], *, dry_run: bool, db, actor: str) -> list[dict]:
    files = read_files(paths)
    reports = []
    # One transaction: a refused later file rolls back the maps loaded before it.
    with db.transaction():
        for name, payload in files:
            try:
                report = process_map.import_map(db, payload, actor=actor, dry_run=dry_run)
            except RegistryError as exc:
                raise Refused(f"{name}: {exc}") from None
            reports.append({"file": name, "mode": "dry run" if dry_run else "applied", **report})
    return reports


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mira.registry.process_map_import")
    parser.add_argument("files", nargs="+", metavar="FILE")
    parser.add_argument("--dry-run", action="store_true", help="report what a load would do")
    args = parser.parse_args(argv)
    try:
        read_files(args.files)  # refuse a bad file before touching the registry
        from mira.registry import get_registry
        from mira.registry.access import AccessDenied, operator_context

        try:
            access = operator_context()
        except AccessDenied as exc:
            raise Refused(str(exc)) from None
        registry = get_registry()
        assert registry is not None
        result: dict = {
            "maps": run(args.files, dry_run=args.dry_run, db=registry.db, actor=access.principal)
        }
    except Refused as exc:
        sys.stdout.write(json.dumps({"refused": str(exc)}) + "\n")
        return 1
    sys.stdout.write(json.dumps(result, sort_keys=True, default=str) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
