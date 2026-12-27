#!/usr/bin/env python3
"""Check, unpack or replace the Kory executable kept in this repository.

    python3 scripts/bundled_kory.py check
    python3 scripts/bundled_kory.py install <directory>
    python3 scripts/bundled_kory.py pack <release archive> <release.json>

``bundled/kory`` holds the Linux x86-64 executable of one Kory App release,
byte for byte, compressed with xz: GitHub refuses a file over 100 MiB.
``manifest.json`` records where it came from and what it must be.

``install`` writes ``kory`` and the link ``router-resource-run`` (the same
program under another name). Tests and the image build both use it. It writes
nothing unless every size and checksum matches.

``pack`` replaces the bundled copy from two files of a Kory App release that
are already on disk. Nothing here uses the network. Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import lzma
import os
import re
import sys
import tarfile
import tempfile
from pathlib import Path

BUNDLE = Path(__file__).resolve().parents[1] / "bundled" / "kory"
TARGET = "x86_64-unknown-linux-gnu"
ARCHIVE = f"kory-{TARGET}.xz"
MODE = 0o755
# GitHub rejects a file over 100 MiB. Stay clear of it.
MAX_ARCHIVE_BYTES = 90 * 1024 * 1024
MAX_EXECUTABLE_BYTES = 400 * 1024 * 1024
_CHUNK = 1024 * 1024
_FILTERS = [
    {"id": lzma.FILTER_X86},
    {"id": lzma.FILTER_LZMA2, "preset": 9},
]


class BundleError(RuntimeError):
    pass


def _matches(value: object, pattern: str) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def read_manifest(bundle: Path = BUNDLE) -> dict:
    try:
        manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BundleError(f"the bundled Kory manifest is unreadable: {exc!r}") from exc
    return _checked(manifest)


def _checked(manifest: dict) -> dict:
    try:
        archive, executable = manifest["archive"], manifest["executable"]
        usable = (
            _matches(manifest["version"], r"[0-9]+\.[0-9]+\.[0-9]+[0-9A-Za-z.+-]*")
            and _matches(manifest["commit"], r"[0-9a-f]{40}")
            and manifest["target"] == TARGET
            and archive["file"] == ARCHIVE
            and all(_matches(part["sha256"], r"[0-9a-f]{64}") for part in (archive, executable))
            and 0 < archive["size"] <= MAX_ARCHIVE_BYTES
            and 0 < executable["size"] <= MAX_EXECUTABLE_BYTES
            and executable["mode"] == f"{MODE:04o}"
        )
    except (KeyError, TypeError) as exc:
        raise BundleError(f"the bundled Kory manifest is incomplete: {exc!r}") from exc
    if not usable:
        raise BundleError("the bundled Kory manifest has an unusable value")
    return manifest


def unpack(out, bundle: Path = BUNDLE) -> dict:
    """Write the executable to ``out``. The caller discards it on an error."""
    manifest = read_manifest(bundle)
    path, expected = bundle / ARCHIVE, manifest["executable"]
    try:
        if path.stat().st_size != manifest["archive"]["size"]:
            raise BundleError("the bundled Kory archive has the wrong size")
        # Both archives are far smaller than the program, so they are read whole.
        if hashlib.sha256(path.read_bytes()).hexdigest() != manifest["archive"]["sha256"]:
            raise BundleError("the bundled Kory archive has the wrong checksum")
        digest, size = hashlib.sha256(), 0
        with lzma.open(path) as stream:
            while chunk := stream.read(_CHUNK):
                size += len(chunk)
                if size > expected["size"]:
                    raise BundleError("the bundled Kory executable has the wrong size")
                digest.update(chunk)
                out.write(chunk)
    except (OSError, EOFError, lzma.LZMAError) as exc:
        raise BundleError(f"the bundled Kory archive is unreadable: {exc}") from exc
    if size != expected["size"]:
        raise BundleError("the bundled Kory executable has the wrong size")
    if digest.hexdigest() != expected["sha256"]:
        raise BundleError("the bundled Kory executable has the wrong checksum")
    return manifest


def install(directory: Path, bundle: Path = BUNDLE) -> dict:
    directory.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=directory)
    try:
        with os.fdopen(handle, "wb") as out:
            manifest = unpack(out, bundle)
        os.chmod(name, MODE)
        os.replace(name, directory / "kory")
    except BaseException:
        os.unlink(name)
        raise
    helper = directory / "router-resource-run"
    helper.unlink(missing_ok=True)
    helper.symlink_to("kory")
    return manifest


def pack(archive: Path, release: Path, bundle: Path = BUNDLE) -> dict:
    record = json.loads(release.read_text(encoding="utf-8"))
    files = record["files"][f"kory-{TARGET}.tar.bz2"]
    if hashlib.sha256(archive.read_bytes()).hexdigest() != files["sha256"]:
        raise BundleError("the archive is not the one release.json describes")
    with tarfile.open(archive) as tar:
        member = tar.getmember("kory")
        if not member.isfile() or member.mode & 0o777 != MODE:
            raise BundleError("the release's kory is not an executable file")
        if member.size > MAX_EXECUTABLE_BYTES:
            raise BundleError("the release's kory is over the size limit")
        data = tar.extractfile(member).read()
    if hashlib.sha256(data).hexdigest() != files["kory_sha256"]:
        raise BundleError("the release's kory does not match release.json")
    packed = lzma.compress(data, check=lzma.CHECK_SHA256, filters=_FILTERS)
    if len(packed) > MAX_ARCHIVE_BYTES:
        raise BundleError(f"the compressed kory is over the size limit: {len(packed)} bytes")
    # Checked before anything is written, so a refused release changes nothing.
    manifest = {
        "version": record["version"],
        "commit": record["commit"],
        "target": TARGET,
        "release_archive_sha256": files["sha256"],
        "archive": {
            "file": ARCHIVE,
            "size": len(packed),
            "sha256": hashlib.sha256(packed).hexdigest(),
        },
        "executable": {
            "size": len(data),
            "sha256": files["kory_sha256"],
            "mode": f"{MODE:04o}",
        },
    }
    _checked(manifest)
    bundle.mkdir(parents=True, exist_ok=True)
    (bundle / ARCHIVE).write_bytes(packed)
    (bundle / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="verify the bundled copy")
    commands.add_parser("install", help="verify it and unpack it").add_argument(
        "directory", type=Path
    )
    packer = commands.add_parser("pack", help="replace it from a downloaded release")
    packer.add_argument("archive", type=Path)
    packer.add_argument("release", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            with open(os.devnull, "wb") as out:
                manifest = unpack(out)
        elif args.command == "install":
            manifest = install(args.directory)
        else:
            manifest = pack(args.archive, args.release)
    except (BundleError, OSError, ValueError, KeyError, tarfile.TarError) as exc:
        sys.stderr.write(f"bundled kory: {exc}\n")
        return 1
    print(f"bundled kory {manifest['version']} ({manifest['commit']}): ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
