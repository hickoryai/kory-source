"""The running version comes from the release build, not a source literal."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from importlib.metadata import version as package_version
from pathlib import Path

import pytest
import yaml

import mira

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("built", ["0.12.48", "v0.12.48", " 0.12.48\n"])
def test_build_value_wins(monkeypatch: pytest.MonkeyPatch, built: str) -> None:
    monkeypatch.setenv(mira.VERSION_ENV, built)
    assert mira.resolve_version() == "0.12.48"


def test_without_build_value_uses_package_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(mira.VERSION_ENV, raising=False)
    assert mira.resolve_version() == package_version("mira-reviewer")


def test_without_build_value_or_metadata_reports_dev(monkeypatch: pytest.MonkeyPatch) -> None:
    from importlib import metadata

    def missing(_name: str) -> str:
        raise metadata.PackageNotFoundError(_name)

    monkeypatch.delenv(mira.VERSION_ENV, raising=False)
    monkeypatch.setattr(metadata, "version", missing)
    assert mira.resolve_version() == mira.DEV_VERSION


def test_api_and_dashboard_label_report_the_build_version() -> None:
    """A process started with the image's build value reports it from the
    FastAPI app, `/api/version` and the CLI; the dashboard renders `v` plus
    the endpoint's value."""
    probe = (
        "import json\n"
        "import mira\n"
        "from mira.dashboard import api\n"
        "from mira.dashboard.routers.core import get_version\n"
        "print(json.dumps({'pkg': mira.__version__, 'app': api.app.version,"
        " 'endpoint': get_version()['version']}))\n"
    )
    env = {**os.environ, mira.VERSION_ENV: "0.12.48"}
    out = subprocess.run(
        [sys.executable, "-c", probe], env=env, capture_output=True, text=True, check=True
    )
    reported = json.loads(out.stdout.strip().splitlines()[-1])
    assert reported == {"pkg": "0.12.48", "app": "0.12.48", "endpoint": "0.12.48"}

    cli = subprocess.run(
        [sys.executable, "-c", "from mira.cli import main; main()", "--version"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "0.12.48" in cli.stdout

    layout = (ROOT / "ui/mira/src/components/dashboard/layout.tsx").read_text()
    assert "/api/version" in layout
    assert "v{version}" in (ROOT / "ui/mira/src/components/dashboard/product-menu.tsx").read_text()
    label = "v" + reported["endpoint"]
    assert label == "v0.12.48"


def test_no_version_literal_in_runtime_or_ui() -> None:
    literal = re.compile(r"""["']v?\d+\.\d+\.\d+["']""")
    assert not literal.search((ROOT / "src/mira/__init__.py").read_text())
    api = (ROOT / "src/mira/dashboard/api.py").read_text()
    assert "version=__version__" in api
    layout = (ROOT / "ui/mira/src/components/dashboard/layout.tsx").read_text()
    assert not re.search(r"v\d+\.\d+\.\d+", layout)


def test_release_builds_pass_the_tag_version_into_the_image() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    final_stage = dockerfile[dockerfile.rindex("\nFROM ") :]
    assert "ARG KORY_SOURCE_VERSION=" in final_stage
    assert "ENV KORY_SOURCE_VERSION=${KORY_SOURCE_VERSION}" in final_stage

    script = (ROOT / "scripts/build_reviewer_image.sh").read_text()
    assert '--build-arg "KORY_SOURCE_VERSION=$KORY_SOURCE_VERSION"' in script

    release = (ROOT / ".github/workflows/release.yml").read_text()
    build = release[release.index("name: Build candidate locally") :]
    build = build[: build.index("scripts/build_reviewer_image.sh")]
    assert "KORY_SOURCE_VERSION: ${{ steps.meta.outputs.version }}" in build

    beta = (ROOT / ".github/workflows/release-beta.yml").read_text()
    assert "KORY_SOURCE_VERSION=${{ steps.meta.outputs.version }}" in beta


def test_release_asks_for_a_deployment_only_after_publishing() -> None:
    """The deployment trigger runs after the publish job and only asks.

    It signs in with workload identity, so it carries no key or secret.
    Nothing about a deployment is in the repository: the job is skipped until
    the repository variables are set.
    """
    release_text = (ROOT / ".github/workflows/release.yml").read_text()
    jobs = yaml.safe_load(release_text)["jobs"]
    job = jobs["trigger-deploy"]

    assert job["needs"] == "build-and-push"
    assert job["environment"] == "prod-deploy-trigger"
    assert job["permissions"] == {"contents": "read", "id-token": "write"}
    condition = job["if"]
    assert "startsWith(github.ref, 'refs/tags/v')" in condition
    for name in (
        "DEPLOY_TRIGGER_WORKLOAD_IDENTITY_PROVIDER",
        "DEPLOY_TRIGGER_SERVICE_ACCOUNT",
        "DEPLOY_TRIGGER_RUN_URL",
    ):
        assert f"vars.{name} != ''" in condition

    auth, start = job["steps"]
    assert auth["uses"].startswith("google-github-actions/auth@")
    assert set(auth["with"]) == {
        "workload_identity_provider",
        "service_account",
        "token_format",
        "create_credentials_file",
    }
    job_text = yaml.safe_dump(job)
    assert "secrets." not in job_text
    assert "credentials_json" not in job_text
    # It starts the job as defined: no overrides, no publish or tag commands.
    assert "--data '{}'" in start["run"]
    # The token goes only to a Cloud Run API address, checked before the call,
    # and a failed call prints the error body.
    run = start["run"]
    assert run.index("run\\.googleapis\\.com/") < run.index("curl ")
    assert "cat /tmp/run.json" in run
    for forbidden in ("overrides", "docker", "gh release", "git tag", "git push"):
        assert forbidden not in start["run"]
    # The publish job does not depend on the trigger.
    assert jobs["build-and-push"]["needs"] == "tests"
