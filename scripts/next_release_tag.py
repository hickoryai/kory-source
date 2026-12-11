#!/usr/bin/env python3
"""Decide whether a main commit gets an automatic patch release, and its tag.

The Auto release workflow runs this after CI passes on a push to main. It
prints one line of ``key=value`` pairs for ``$GITHUB_OUTPUT``:

- ``action=release tag=vX.Y.Z`` when the commit should be tagged and released;
- ``action=skip reason=...`` when it should not.

A commit is skipped when it already carries a ``v*`` tag (the workflow ran
before, or someone tagged it), or when it is already contained in the newest
release (a later merge was released first). The next tag is the highest
``vX.Y.Z`` tag with its patch number raised by one; prerelease tags such as
``v0.4.1-beta1`` are ignored when picking it.

``--dry-run`` prints the same decision in words and changes nothing. The
script never changes anything either way: the workflow creates the tag.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass

RELEASE_TAG = re.compile(r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")


@dataclass(frozen=True)
class Decision:
    action: str  # "release" or "skip"
    tag: str = ""
    reason: str = ""

    def output_lines(self) -> list[str]:
        lines = [f"action={self.action}"]
        if self.tag:
            lines.append(f"tag={self.tag}")
        if self.reason:
            lines.append(f"reason={self.reason}")
        return lines


def parse_release_tag(tag: str) -> tuple[int, int, int] | None:
    match = RELEASE_TAG.match(tag.strip())
    if not match:
        return None
    return int(match[1]), int(match[2]), int(match[3])


def latest_release_tag(tags: Iterable[str]) -> str | None:
    """The highest ``vX.Y.Z`` tag, compared numerically."""
    best: tuple[tuple[int, int, int], str] | None = None
    for tag in tags:
        version = parse_release_tag(tag)
        if version is not None and (best is None or version > best[0]):
            best = (version, tag.strip())
    return best[1] if best else None


def next_patch_tag(tags: Iterable[str]) -> str:
    latest = latest_release_tag(tags)
    if latest is None:
        raise ValueError("no vX.Y.Z tag exists; cut the first release by hand")
    major, minor, patch = parse_release_tag(latest)  # type: ignore[misc]
    return f"v{major}.{minor}.{patch + 1}"


def decide(
    all_tags: Iterable[str],
    tags_at_commit: Iterable[str],
    contained_in: Callable[[str], bool],
) -> Decision:
    """Decide for one commit.

    ``contained_in(tag)`` answers whether the commit is an ancestor of (or
    equal to) the commit ``tag`` names.
    """
    tags = [t.strip() for t in all_tags if t.strip()]
    existing = sorted(t.strip() for t in tags_at_commit if t.strip().startswith("v"))
    if existing:
        return Decision("skip", reason=f"commit already tagged {', '.join(existing)}")
    latest = latest_release_tag(tags)
    if latest is not None and contained_in(latest):
        return Decision("skip", reason=f"commit is already in {latest}")
    return Decision("release", tag=next_patch_tag(tags))


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=False)


def _git_lines(*args: str) -> list[str]:
    result = _git(*args)
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.splitlines()


def decide_for_commit(commit: str) -> Decision:
    _git_lines("cat-file", "-e", f"{commit}^{{commit}}")
    return decide(
        _git_lines("tag", "--list", "v*"),
        _git_lines("tag", "--points-at", commit, "--list", "v*"),
        lambda tag: (
            _git("merge-base", "--is-ancestor", commit, f"{tag}^{{commit}}").returncode == 0
        ),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--commit", required=True, help="the main commit CI passed on")
    parser.add_argument("--dry-run", action="store_true", help="print the decision in words only")
    args = parser.parse_args(argv)
    try:
        decision = decide_for_commit(args.commit)
    except (RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.dry_run:
        if decision.action == "release":
            print(f"would tag {args.commit} as {decision.tag} and start the release")
        else:
            print(f"would skip {args.commit}: {decision.reason}")
    else:
        print("\n".join(decision.output_lines()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
