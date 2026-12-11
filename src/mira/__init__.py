"""Mira — AI-powered PR reviewer."""

import os

# The image build sets this from the release tag (the Dockerfile's
# KORY_SOURCE_VERSION build argument), so a running image reports the version
# it was released as. The literal in pyproject.toml is not that version.
VERSION_ENV = "KORY_SOURCE_VERSION"
DEV_VERSION = "0.0.0+dev"


def resolve_version() -> str:
    """Return the running version: the build's value, else the installed
    package metadata, else a development marker. A leading `v` is dropped,
    so the dashboard renders `v0.12.48`, not `vv0.12.48`."""
    built = os.environ.get(VERSION_ENV, "").strip()
    if built:
        return built[1:] if built[:1] in ("v", "V") else built
    try:
        from importlib.metadata import PackageNotFoundError, version

        return version("mira-reviewer")
    except PackageNotFoundError:
        return DEV_VERSION


__version__ = resolve_version()
