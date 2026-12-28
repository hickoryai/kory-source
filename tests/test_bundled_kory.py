"""The Kory executable in bundled/kory: its integrity, and how the real program behaves."""

import hashlib
import io
import json
import platform
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml
from scripts import bundled_kory
from scripts.audit_public_image import BUNDLED_FILES, BUNDLED_KORY, audit_build_input, audit_source

ROOT = Path(__file__).resolve().parents[1]
REPO = "example/app"
runs_here = pytest.mark.skipif(
    (sys.platform, platform.machine()) != ("linux", "x86_64"),
    reason="the bundled kory is a Linux x86-64 program",
)


@pytest.fixture(scope="module")
def kory(tmp_path_factory):
    directory = tmp_path_factory.mktemp("bundled-kory")
    bundled_kory.install(directory)
    return directory / "kory"


def _run(home, *command):
    # Nothing from this machine's own kory settings or logins reaches it.
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "KORY_CREDENTIAL_REFRESH": "off"}
    return subprocess.run(command, env=env, cwd=home, capture_output=True, text=True, timeout=90)


def test_installed_copy_is_the_recorded_executable(kory):
    manifest = bundled_kory.read_manifest()
    with kory.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    assert digest == manifest["executable"]["sha256"]
    assert kory.stat().st_size == manifest["executable"]["size"]
    assert kory.stat().st_mode & 0o777 == 0o755
    assert (kory.parent / "router-resource-run").resolve() == kory.resolve()
    assert sorted(path.name for path in kory.parent.iterdir()) == ["kory", "router-resource-run"]


@runs_here
def test_kory_reports_the_recorded_release_and_has_its_router(kory, tmp_path):
    manifest = bundled_kory.read_manifest()
    version = _run(tmp_path, kory, "--version")
    assert version.returncode == 0, version.stderr
    release, commit = version.stdout.split()[-1].rsplit("+", 1)
    assert release == manifest["version"]
    assert len(commit) >= 7 and manifest["commit"].startswith(commit)
    assert _run(tmp_path, kory, "router", "--help").returncode == 0


@runs_here
def test_the_resource_guard_answers_under_its_own_name_and_runs_a_command(kory, tmp_path):
    guard = kory.parent / "router-resource-run"
    assert "usage: router-resource-run" in _run(tmp_path, guard).stderr
    done = _run(tmp_path, guard, "--", "/bin/sh", "-c", "echo ran; exit 7")
    assert (done.returncode, done.stdout) == (7, "ran\n")


@runs_here
def test_the_router_answers_an_acp_handshake(kory, tmp_path):
    config = tmp_path / "router.yaml"
    config.write_text("router: auto\n")
    script = ROOT / "tests/smoke/router_handshake.py"
    done = _run(tmp_path, sys.executable, script, config, kory)
    assert done.returncode == 0, done.stderr
    assert "router answered initialize" in done.stdout


@pytest.fixture
def built_there(tmp_path, monkeypatch):
    """A stand-in GitHub CLI that confirms only archives from REPO."""
    tools = tmp_path / "tools"
    tools.mkdir()
    gh = tools / "gh"
    gh.write_text(
        f'#!/bin/sh\n[ "$1 $2 $4 $5" = "attestation verify --repo {REPO}" ] && [ -f "$3" ]\n'
    )
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools), prepend=":")


BUILD = b"1.2.3+" + b"a" * 9


def _release(tmp_path, data=b"kory " + BUILD, mode=0o755):
    """A synthetic release archive and its release.json."""
    archive, record = tmp_path / "release.tar.bz2", tmp_path / "release.json"
    with tarfile.open(archive, "w:bz2") as tar:
        info = tarfile.TarInfo("kory")
        info.size, info.mode = len(data), mode
        tar.addfile(info, io.BytesIO(data))
    files = {
        "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "kory_sha256": hashlib.sha256(data).hexdigest(),
    }
    name = f"kory-{bundled_kory.TARGET}.tar.bz2"
    record.write_text(json.dumps({"version": "1.2.3", "commit": "a" * 40, "files": {name: files}}))
    return archive, record


def test_a_changed_bundle_is_refused_and_leaves_nothing(tmp_path, built_there):
    bundle, out = tmp_path / "bundle", tmp_path / "out"
    bundled_kory.pack(*_release(tmp_path), REPO, bundle)
    assert bundled_kory.install(out, bundle)["version"] == "1.2.3"
    good = json.loads((bundle / "manifest.json").read_text())
    packed = (bundle / bundled_kory.ARCHIVE).read_bytes()

    def refused(match, **changes):
        manifest = json.loads(json.dumps(good))
        for key, value in changes.items():
            part, _, name = key.partition("_")
            manifest[part][name] = value
        (bundle / "manifest.json").write_text(json.dumps(manifest))
        target = tmp_path / "refused"
        with pytest.raises(bundled_kory.BundleError, match=match):
            bundled_kory.install(target, bundle)
        assert list(target.iterdir()) == []

    size = good["executable"]["size"]
    refused("executable has the wrong checksum", executable_sha256="0" * 64)
    refused("executable has the wrong size", executable_size=size - 1)
    refused("executable has the wrong size", executable_size=size + 1)
    refused("archive has the wrong checksum", archive_sha256="0" * 64)
    refused("archive has the wrong size", archive_size=len(packed) + 1)
    refused("unusable value", archive_size=bundled_kory.MAX_ARCHIVE_BYTES + 1)
    refused("unusable value", executable_size=bundled_kory.MAX_EXECUTABLE_BYTES + 1)
    refused("unusable value", executable_mode="0644")
    (bundle / bundled_kory.ARCHIVE).write_bytes(packed[:-1] + b"\0")
    refused("archive has the wrong checksum")

    # Records that agree with a changed archive do not make it acceptable.
    for changed, match in ((packed + b"extra", "after its end"), (packed[:-9], "cut short")):
        (bundle / bundled_kory.ARCHIVE).write_bytes(changed)
        digest = hashlib.sha256(changed).hexdigest()
        refused(match, archive_size=len(changed), archive_sha256=digest)
        with pytest.raises(ValueError, match=match):
            audit_build_input(bundle / bundled_kory.ARCHIVE, BUNDLED_KORY)


def test_only_a_release_that_matches_its_record_can_be_bundled(tmp_path, built_there):
    archive, record = _release(tmp_path)
    with pytest.raises(bundled_kory.BundleError, match="does not confirm"):
        bundled_kory.pack(archive, record, "example/other", tmp_path / "bundle")
    archive, record = _release(tmp_path, mode=0o644)
    with pytest.raises(bundled_kory.BundleError, match="not an executable"):
        bundled_kory.pack(archive, record, REPO, tmp_path / "bundle")
    archive, record = _release(tmp_path)
    archive.write_bytes(archive.read_bytes() + b"\0")
    with pytest.raises(bundled_kory.BundleError, match="not the one"):
        bundled_kory.pack(archive, record, REPO, tmp_path / "bundle")
    assert not (tmp_path / "bundle").exists()

    # A release with an unusable record leaves the present copy as it was.
    bundled_kory.pack(*_release(tmp_path), REPO, tmp_path / "bundle")
    before = {path.name: path.read_bytes() for path in (tmp_path / "bundle").iterdir()}
    another = b"another " + BUILD + b" 1.2.3+main newest+" + b"a" * 9
    for field, value, match in (
        ("commit", "main", "unusable value"),
        ("version", "newest", "unusable value"),
        # Well-formed, but not what the program says it is.
        ("commit", "b" * 40, "not the version and commit"),
        ("version", "1.2.4", "not the version and commit"),
        ("version", "2.3", "not the version and commit"),
    ):
        archive, record = _release(tmp_path, another)
        record.write_text(json.dumps({**json.loads(record.read_text()), field: value}))
        with pytest.raises(bundled_kory.BundleError, match=match):
            bundled_kory.pack(archive, record, REPO, tmp_path / "bundle")
        assert {path.name: path.read_bytes() for path in (tmp_path / "bundle").iterdir()} == before


def test_an_archive_swapped_after_the_origin_check_is_not_used(tmp_path, built_there):
    archive, record = _release(tmp_path)
    gh = tmp_path / "tools/gh"
    gh.write_text(f'#!/bin/sh\necho swapped > "{archive}"\n')
    bundled_kory.pack(archive, record, REPO, tmp_path / "bundle")
    assert archive.read_text() == "swapped\n"
    bundled_kory.install(tmp_path / "out", tmp_path / "bundle")
    assert (tmp_path / "out/kory").read_bytes() == b"kory " + BUILD


def test_the_source_audit_reads_inside_the_compressed_executable(tmp_path, built_there):
    (tmp_path / "ui/mira").mkdir(parents=True)
    bundle = tmp_path / "bundled/kory"
    bundled_kory.pack(*_release(tmp_path, BUILD + b" synthetic HAI-999999\n"), REPO, bundle)
    assert audit_source(tmp_path) == [(BUNDLED_KORY, "internal-ticket")]
    (bundle / bundled_kory.ARCHIVE).write_bytes(b"not xz")
    with pytest.raises(ValueError, match="wrong size"):
        audit_source(tmp_path)


def test_every_pull_request_gets_the_full_image_check_without_credentials():
    """Forks and Dependabot get no secrets, so no step may need one or be skipped."""
    text = (ROOT / ".github/workflows/reviewer-image.yml").read_text()
    jobs = yaml.safe_load(text)["jobs"]
    assert list(jobs) == ["build"] and "if" not in jobs["build"]
    assert not [step for step in jobs["build"]["steps"] if "if" in step]
    assert "secrets." not in text and "pull_request_target" not in text
    for command in ("build_reviewer_image.sh", "smoke_reviewer_image.sh", "--image /tmp/candidate"):
        assert command in text
    # Neither the image nor its build obtains kory anywhere but this repository.
    names = ("Dockerfile", "scripts/build_reviewer_image.sh", "scripts/resolve_reviewer_deps.py")
    names += ("scripts/bundled_kory.py", ".github/workflows/release.yml")
    for name in names:
        content = (ROOT / name).read_text()
        for address in ("kory-app", "kory-cli", "AGENT_CLI_REPO", "gh release download"):
            assert address not in content, (name, address)
    ignore = (ROOT / ".dockerignore").read_text().splitlines()
    admitted = [line[1:] for line in ignore if line.startswith(("!bundled/kory/", "!scripts/"))]
    assert admitted == [
        "bundled/kory/",
        *sorted(BUNDLED_FILES[:2], reverse=True),
        "scripts/",
        BUNDLED_FILES[2],
    ]
    assert all((ROOT / name).is_file() for name in BUNDLED_FILES)
