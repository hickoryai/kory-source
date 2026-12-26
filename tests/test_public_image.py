"""Public distribution guards, using synthetic private material only."""

import base64
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from scripts.audit_public_image import audit_image, audit_source, scan

from mira.cli import main


def _tar(files):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return out.getvalue()


def _image(tmp_path, layers, config=None):
    manifest = [{"Config": "config.json", "Layers": list(layers)}]
    data = {
        "manifest.json": json.dumps(manifest).encode(),
        "config.json": json.dumps(config or {}).encode(),
    }
    data.update({name: _tar(files) for name, files in layers.items()})
    path = tmp_path / "image.tar"
    path.write_bytes(_tar(data))
    return path


def test_deleted_private_file_is_still_detected(tmp_path):
    path = _image(
        tmp_path,
        {
            "first/layer.tar": {"app/private.txt": b"HAI-999999 synthetic fixture"},
            "second/layer.tar": {"app/.wh.private.txt": b""},
        },
    )
    assert ("app/private.txt", "internal-ticket") in audit_image(path)


def test_config_and_history_are_scanned(tmp_path):
    path = _image(
        tmp_path,
        {"layer.tar": {"app/ui_dist/index.html": b"generic"}},
        {
            "config": {"Env": ["EXAMPLE=HAI-999999"]},
            "history": [{"created_by": "RUN echo HAI-999998"}],
        },
    )
    assert ("image-config-and-history", "internal-ticket") in audit_image(path)


def test_clean_image_passes(tmp_path):
    path = _image(tmp_path, {"layer.tar": {"app/ui_dist/index.html": b"generic"}})
    assert audit_image(path) == []


def test_workstation_hostname_is_flagged():
    assert "workstation-hostname" in scan(b"worker host dev-kory-ai")
    assert "workstation-hostname" in scan(b"DEV-KORY-AI")
    assert "workstation-hostname" not in scan(
        b"the workstation with the logged-in router account pool"
    )


def test_legal_attribution_preserved_but_not_credentials():
    assert not scan(b"Copyright Hickory AI")
    assert "private-key" in scan(b"Copyright -----BEGIN PRIVATE KEY-----\n" + b"A" * 64)
    assert "organization-reference" in scan(b"DEFAULT_ORG=hickory")
    assert "organization-reference" in scan(b'{"copyright": "example", "org": "hickory"}')


def test_current_build_inputs():
    assert audit_source(Path(__file__).resolve().parents[1]) == []


def test_release_build_omits_attestations_and_still_audits_layers():
    """The candidate layer audit stays after the local build and before push.

    Provenance and SBOM stay off on that build. Those blobs are not layers of
    the candidate this step audits.
    """
    root = Path(__file__).resolve().parents[1]
    text = (root / ".github/workflows/release.yml").read_text()
    build_at = text.index("name: Build candidate locally")
    audit_name = "name: Audit every candidate layer before pushing the same image"
    audit_at = text.index(audit_name)
    script = "python3 scripts/audit_public_image.py --image /tmp/candidate.tar"
    script_at = text.index(script)
    push_at = text.index('docker push "$tag"')
    build = text[build_at:audit_at]
    # The build step runs the shared script, which is where the flags live.
    assert "scripts/build_reviewer_image.sh" in build
    build_script = (root / "scripts/build_reviewer_image.sh").read_text()
    assert "--provenance=false" in build_script
    assert "--sbom=false" in build_script
    assert "--push" not in build_script
    assert build_at < audit_at < script_at < push_at
    # A reviewer command that does not answer stops the release before the push.
    assert build_at < text.index("scripts/smoke_reviewer_image.sh") < push_at
    # A published version is never rebuilt with different bundled versions.
    assert text.index("name: Refuse to rebuild a published version") < build_at


def test_no_bundled_version_is_written_in_the_dockerfile():
    """Every bundled version is resolved when the image is built."""
    from scripts.resolve_reviewer_deps import IMAGE_ARGS, PACKAGES, build_args, dockerfile_images

    root = Path(__file__).resolve().parents[1]
    text = (root / "Dockerfile").read_text()
    for arg in PACKAGES.values():
        assert re.findall(rf"^ARG {arg}=(.*)$", text, re.M) == ["latest"], arg
    assert re.findall(r"^ARG AGENT_CLI_REVISION=(.*)$", text, re.M) == ["unset"]
    # The session router is built from the agent CLI tree, never a separate one.
    assert not re.search(r"router[-_]acp", text, re.I)
    # Base images name a major line only; the digest comes from the resolver.
    images = dockerfile_images(root / "Dockerfile")
    assert set(images) == set(IMAGE_ARGS)
    assert all(
        "@" not in tag and re.fullmatch(r"[a-z]+:[0-9a-z.-]+", tag) for tag in images.values()
    )
    manifest = {
        "agent_cli": "b" * 40,
        "packages": dict.fromkeys(PACKAGES, "1.2.3"),
        "images": {key: f"{tag}@sha256:{'c' * 64}" for key, tag in images.items()},
        "overrides": [],
    }
    args = build_args(manifest)
    assert "REVIEWER_AGENTS=1" in args
    assert f"AGENT_CLI_REVISION={'b' * 40}" in args
    assert not [arg for arg in args if arg.startswith("ROUTER_ACP")]
    # Every argument the resolver passes is one the Dockerfile declares.
    for arg in args:
        assert re.search(rf"^ARG {arg.split('=')[0]}(=|$)", text, re.M), arg


def test_agent_cli_is_built_from_kory_app():
    """The revision is resolved from, and checked out of, the same repository."""
    root = Path(__file__).resolve().parents[1]
    for name in ("resolve_reviewer_deps.py", "build_reviewer_image.sh"):
        text = (root / "scripts" / name).read_text()
        assert "https://github.com/hickoryai/kory-app" in text, name
        assert "hickoryai/kory-cli" not in text, name


@pytest.mark.parametrize("fails", [False, True])
def test_agent_cli_build_keeps_private_source_out_of_layers_and_logs(tmp_path, fails):
    text = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text()
    assert "COPY --from=agent-cli-src" not in text
    assert "COPY --from=agent-cli-programs / /usr/local/bin/" in text
    stage = text[text.index("AS agent-cli-build\n") :].split("\nFROM ", 1)[0]
    # Bind-mounted for the build. Only the public crate registry is a kept cache.
    assert "--mount=type=bind,from=agent-cli-src,target=/src,rw" in stage
    assert re.findall(r"type=cache,target=([^,]+)", stage) == ["/usr/local/cargo/registry"]
    # The kory binary and its resource helper come from one build of one tree.
    assert "--bin kory " in stage and "--bin router-resource-run " in stage

    # Run the stage's own command with a stand-in cargo that prints source.
    command = stage[stage.index("mkdir -p /out") : stage.index("       fi") + len("       fi")]
    for name in ("src", "target", "out"):
        command = re.sub(rf"(?<![\w}}])/{name}\b", shlex.quote(str(tmp_path / name)), command)
    (tmp_path / "src").mkdir()
    (tmp_path / "src/Cargo.toml").touch()
    (tmp_path / "bin").mkdir()
    cargo = tmp_path / "bin/cargo"
    cargo.write_text(
        "#!/bin/sh\necho private-line; echo private-line >&2\n"
        'mkdir -p "$CARGO_TARGET_DIR/release"\n'
        'touch "$CARGO_TARGET_DIR/release/kory" "$CARGO_TARGET_DIR/release/router-resource-run"\n'
        f"exit {int(fails)}\n"
    )
    cargo.chmod(0o755)
    done = subprocess.run(
        ["sh", "-c", command],
        env={"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
    )
    assert "private-line" not in done.stdout + done.stderr
    assert (done.returncode != 0) is fails
    programs = [] if fails else ["kory", "router-resource-run"]
    assert sorted(path.name for path in (tmp_path / "out").iterdir()) == programs
    assert ("did not build" in done.stderr) is fails
    if not fails:
        assert not (tmp_path / "target").exists()


def test_a_failed_source_read_does_not_print_its_address(tmp_path):
    root = Path(__file__).resolve().parents[1]
    address = f"file://user:synthetic-secret@localhost{tmp_path}/missing"
    commands = (
        [str(root / "scripts/fetch_agent_cli.sh"), str(tmp_path / "mirror")],
        ["python3", str(root / "scripts/resolve_reviewer_deps.py"), "--dockerfile"]
        + [str(root / "Dockerfile")],
    )
    for command in commands:
        done = subprocess.run(
            command,
            env={"PATH": os.environ["PATH"], "AGENT_CLI_REPO": address},
            capture_output=True,
            text=True,
        )
        assert done.returncode != 0
        assert "check Git read access" in done.stderr
        assert "synthetic-secret" not in done.stdout + done.stderr


def test_missing_source_access_never_waits_for_a_prompt(tmp_path):
    root = Path(__file__).resolve().parents[1]
    # A stand-in Git that fails as a real one does without a credential.
    git = tmp_path / "git"
    git.write_text(
        '#!/bin/sh\ncase " $* " in *" fetch "*|*" ls-remote "*)\n'
        '  echo "prompt=$GIT_TERMINAL_PROMPT" >> "$GIT_LOG"; exit 128 ;;\nesac\n'
    )
    git.chmod(0o755)
    log = tmp_path / "git.log"
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "GIT_LOG": str(log)}
    for script, argument in (("fetch_agent_cli.sh", "mirror"), ("build_reviewer_image.sh", "tag")):
        command = [str(root / "scripts" / script), str(tmp_path / argument)]
        done = subprocess.run(command, env=env, cwd=tmp_path, capture_output=True, text=True)
        assert done.returncode != 0 and "check Git read access" in done.stderr
    assert log.read_text().splitlines() == ["prompt=0", "prompt=0"]

    # A pin that is not a commit hash stops before any fetch.
    log.unlink()
    env["REVIEWER_OVERRIDES"] = "agent_cli=main"
    command = [str(root / "scripts/fetch_agent_cli.sh"), str(tmp_path / "other")]
    assert subprocess.run(command, env=env, capture_output=True).returncode != 0
    assert not log.exists()


def test_the_image_without_the_agent_cli_needs_no_source(tmp_path):
    from scripts.resolve_reviewer_deps import IMAGE_ARGS, PACKAGES

    root = Path(__file__).resolve().parents[1]
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\nprintf "%s\\n" "--- build" "$@" >> "$DOCKER_LOG"\n')
    docker.chmod(0o755)
    pins = [f"{name}=1.2.3" for name in PACKAGES]
    pins += [f"image.{key}=example:1@sha256:{'c' * 64}" for key in IMAGE_ARGS]
    # A leftover pin for the program that is left out is not reported as applied.
    pins.append(f"agent_cli={'b' * 40}")
    done = subprocess.run(
        [str(root / "scripts/build_reviewer_image.sh"), "example:tag"],
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "REVIEWER_WITHOUT_CLI": "1",
            "REVIEWER_OVERRIDES": " ".join(pins),
            "AGENT_CLI_REPO": str(tmp_path / "missing"),
            "DOCKER_LOG": str(tmp_path / "log"),
        },
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    _, image = (tmp_path / "log").read_text().split("--- build\n")
    lines = image.splitlines()
    assert "REVIEWER_AGENTS=1" in lines and "REVIEWER_CLI=0" in lines
    # Every record says the CLI is missing, and none calls it a pin.
    assert [line for line in lines if "AGENT_CLI_REVISION=" in line] == ["AGENT_CLI_REVISION=unset"]
    manifest = json.loads((tmp_path / "reviewer-manifest.json").read_text())
    assert manifest["agent_cli"] == "unset" and "agent_cli" not in manifest["overrides"]
    assert "(main) | `unset` | no |" in done.stdout
    # An empty context replaces the stage that would build it.
    assert [line for line in lines if line.startswith("agent-cli-programs=")]
    # Only a build that says so may lack the programs.
    dockerfile = (root / "Dockerfile").read_text()
    assert "ARG REVIEWER_CLI=1\n" in dockerfile
    assert 'if [ "${REVIEWER_CLI}" != "0" ]; then' in dockerfile
    assert "REVIEWER_WITHOUT_CLI" not in (root / ".github/workflows/release.yml").read_text()


def test_an_empty_source_address_means_the_default():
    root = Path(__file__).resolve().parents[1]
    code = "from scripts.resolve_reviewer_deps import AGENT_CLI_REPO; print(AGENT_CLI_REPO)"
    for value, expected in (("", "https://github.com/hickoryai/kory-app"), ("x", "x")):
        done = subprocess.run(
            [sys.executable, "-c", code],
            cwd=root,
            env={"PATH": os.environ["PATH"], "AGENT_CLI_REPO": value},
            capture_output=True,
            text=True,
        )
        assert done.stdout.strip() == expected


def _git(cwd, *args):
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
    done = subprocess.run(
        ["git", *identity, *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def test_private_source_reaches_only_the_agent_cli_build(tmp_path):
    """Fetch, resolve and both builds, with a stand-in `docker` that records its arguments."""
    from scripts.resolve_reviewer_deps import IMAGE_ARGS, PACKAGES

    root = Path(__file__).resolve().parents[1]
    source = tmp_path / "source"
    source.mkdir()
    _git(source, "init", "-q", "-b", "main")
    revisions = []
    for text in ("old", "new"):
        (source / "Cargo.toml").write_text(text)
        _git(source, "add", "-A")
        _git(source, "commit", "-q", "-m", text)
        revisions.append(_git(source, "rev-parse", "HEAD"))
    _git(source, "config", "uploadpack.allowAnySHA1InWant", "true")

    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "docker").write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "--- build" "$@" >> "$DOCKER_LOG"\n'
        'for arg in "$@"; do case "$arg" in\n'
        '  agent-cli-src=*) cat "${arg#*=}/Cargo.toml" > "$SEEN"; ls -A "${arg#*=}" >> "$SEEN" ;;\n'
        '  type=local,dest=*) mkdir -p "${arg#*dest=}"\n'
        '    install -m 0755 /dev/null "${arg#*dest=}/kory"\n'
        '    install -m 0755 /dev/null "${arg#*dest=}/router-resource-run" ;;\n'
        "esac; done\n"
    )
    (fake / "docker").chmod(0o755)
    # Every other dependency is pinned, so nothing here uses the network.
    pins = [f"{name}=1.2.3" for name in PACKAGES]
    pins += [f"image.{key}=example:1@sha256:{'c' * 64}" for key in IMAGE_ARGS]

    for number, (extra, content, revision) in enumerate(
        (
            ([], "new", revisions[1]),
            # The last pin wins, so an unusable earlier one does not matter.
            (["agent_cli=main", f"agent_cli={revisions[0]}"], "old", revisions[0]),
        )
    ):
        work = tmp_path / str(number)
        work.mkdir()
        mirror = work / "agent-cli.git"
        base = {
            "PATH": f"{fake}:{os.environ['PATH']}",
            "HOME": str(work),
            "REVIEWER_OVERRIDES": " ".join(pins + extra),
        }
        fetched = subprocess.run(
            [str(root / "scripts/fetch_agent_cli.sh"), str(mirror)],
            env={
                **base,
                "AGENT_CLI_REPO": f"file://{source}",
                "AGENT_CLI_TOKEN": "synthetic-token",
            },
            capture_output=True,
            text=True,
        )
        assert fetched.returncode == 0, fetched.stderr
        encoded = base64.b64encode(b"x-access-token:synthetic-token").decode()
        kept = [fetched.stdout, fetched.stderr, (mirror / "config").read_text()]
        assert not [text for text in kept if "synthetic-token" in text or encoded in text]

        built = subprocess.run(
            [str(root / "scripts/build_reviewer_image.sh"), "example:tag"],
            env={
                **base,
                "AGENT_CLI_REPO": str(mirror),
                "REVIEWER_MANIFEST": str(work / "manifest.json"),
                "DOCKER_LOG": str(work / "docker.log"),
                "SEEN": str(work / "seen"),
                "AGENT_CLI_BUILDX_ARGS": "--cache-to scope=agent-cli",
                "BUILDX_ARGS": "--cache-to scope=image",
            },
            capture_output=True,
            text=True,
        )
        assert built.returncode == 0, built.stderr
        # The resolved commit's tree, with no Git metadata.
        assert (work / "seen").read_text() == f"{content}Cargo.toml\n"
        _, programs, image = (work / "docker.log").read_text().split("--- build\n")
        assert "agent-cli-src=" in programs and "scope=agent-cli" in programs
        assert "--target\nagent-cli-programs\n" in programs
        assert "agent-cli-src=" not in image and "scope=agent-cli" not in image
        assert "agent-cli-programs=" in image and "scope=image" in image
        assert f"AGENT_CLI_REVISION={revision}\n" in image


def test_only_the_fetch_step_gets_the_private_source_token():
    root = Path(__file__).resolve().parents[1]
    guard = "github.event.pull_request.head.repo.full_name"
    for name, job in (("release.yml", "build-and-push"), ("reviewer-image.yml", "build")):
        workflow = yaml.safe_load((root / ".github/workflows" / name).read_text())
        steps = workflow["jobs"][job]["steps"]
        mint = next(step for step in steps if step.get("id") == "agent-cli-token")
        assert re.search(r"@[0-9a-f]{40}$", mint["uses"])
        assert mint["with"]["repositories"] == "kory-app"
        permissions = {k: v for k, v in mint["with"].items() if k.startswith("permission-")}
        assert permissions == {"permission-contents": "read"}
        users = [step["name"] for step in steps if "steps.agent-cli-token" in json.dumps(step)]
        assert users == ["Fetch the agent CLI source"]
        build = next(step for step in steps if "build_reviewer_image.sh" in step.get("run", ""))
        assert build["env"]["AGENT_CLI_REPO"] == "${{ runner.temp }}/agent-cli.git"
        # mode=max would export the steps that read the private source.
        assert "mode=min,scope=agent-cli" in build["env"]["AGENT_CLI_BUILDX_ARGS"]
        assert "mode=max" not in build["env"]["AGENT_CLI_BUILDX_ARGS"]
        assert "pull_request_target" not in workflow[True]
    # Forks and Dependabot run a job that names no secret.
    jobs = yaml.safe_load((root / ".github/workflows/reviewer-image.yml").read_text())["jobs"]
    assert f"{guard} == github.repository" in jobs["build"]["if"]
    assert "github.actor != 'dependabot[bot]'" in jobs["build"]["if"]
    public = jobs["build-without-agent-cli"]
    assert f"{guard} != github.repository" in public["if"]
    assert "github.actor == 'dependabot[bot]'" in public["if"]
    assert "secrets." not in json.dumps(public)
    assert "audit_public_image.py --image" in json.dumps(public)
    assert "smoke_reviewer_image.sh kory-source:public-ci --without-cli" in json.dumps(public)


def test_resolver_rejects_unusable_overrides(tmp_path):
    from scripts import resolve_reviewer_deps as deps

    root = Path(__file__).resolve().parents[1]
    bad_overrides = (
        "agent_cli=main",
        f"router_acp={'a' * 40}",
        "@openai/codex=latest",
        "image.node=node:22-slim",
        "other=1",
    )
    for bad in bad_overrides:
        assert deps.main(["--dockerfile", str(root / "Dockerfile"), "--override", bad]) == 1
    manifest = {
        "agent_cli": "b" * 40,
        "packages": dict.fromkeys(deps.PACKAGES, "1.2.3"),
        "images": dict.fromkeys(deps.IMAGE_ARGS, "node:22-slim@sha256:" + "c" * 64),
        "overrides": ["agent_cli"],
    }
    table = deps.markdown(manifest)
    assert f"| Agent CLI and session router (main) | `{'b' * 40}` | yes |" in table
    assert "router_acp" not in table


def test_resolver_resolves_only_docker_hub_references(monkeypatch):
    from scripts import resolve_reviewer_deps as deps

    def offline(*_args, **_kwargs):
        raise OSError("offline")

    monkeypatch.setattr(deps, "_get", offline)
    for bad in (
        "ghcr.io/org/img:1",
        "localhost:5000/img:1",
        "registry.example:5000/img",
        "node",
        "node:22@sha256:" + "a" * 64,
    ):
        with pytest.raises(deps.ResolveError, match="only Docker Hub"):
            deps.image_digest(bad)
    for good in ("node:22-slim", "library/python:3.12-slim", "org/img:1"):
        with pytest.raises(deps.ResolveError) as raised:
            deps.image_digest(good)
        assert "only Docker Hub" not in str(raised.value)


def test_indexing_requires_explicit_repository():
    result = CliRunner().invoke(main, ["index-repos"])
    assert result.exit_code == 2
    assert "Pass at least one --repo" in result.output


def test_runtime_index_repos_reach_the_indexer(monkeypatch):
    """A deployment's old default list is one runtime variable, not a code default."""
    import mira.cli

    seen = []
    monkeypatch.setattr(mira.cli, "_split_repo_spec", lambda spec: seen.append(spec) or 1 / 0)
    env = {"MIRA_INDEX_REPOS": "example/one example/two=/srv/two"}
    result = CliRunner().invoke(main, ["index-repos"], env=env)
    assert seen == ["example/one"]  # first spec reached the indexer loop
    assert result.exit_code != 2
    seen.clear()
    CliRunner().invoke(main, ["index-repos", "--repo", "example/cli"], env=env)
    assert seen == ["example/cli"]  # an explicit --repo overrides the variable


def test_index_repo_variable_splits_on_whitespace(monkeypatch):
    import click

    command = main.commands["index-repos"]
    option = next(p for p in command.params if p.name == "repo_specs")
    monkeypatch.setenv("MIRA_INDEX_REPOS", "a/b  c/d=/x\n e/f")
    assert list(option.value_from_envvar(click.Context(command))) == ["a/b", "c/d=/x", "e/f"]


def test_tracing_adapter_is_runtime_configuration(monkeypatch):
    import pytest

    from mira.llm.kory import _import_tracing
    from mira.tracing.otlp import setup_otlp_tracing, traced_llm_call

    monkeypatch.delenv("MIRA_TRACING_MODULE", raising=False)
    with pytest.raises(ImportError, match="MIRA_TRACING_MODULE"):
        _import_tracing()
    monkeypatch.setenv("MIRA_TRACING_MODULE", "mira.tracing.otlp")
    assert _import_tracing() == (setup_otlp_tracing, traced_llm_call)
    import sys
    from types import SimpleNamespace

    setup, traced = object(), object()
    monkeypatch.setitem(
        sys.modules,
        "example_tracing",
        SimpleNamespace(setup_otlp_tracing=setup, traced_llm_call=traced),
    )
    monkeypatch.setenv("MIRA_TRACING_MODULE", "example_tracing")
    assert _import_tracing() == (setup, traced)


def test_router_tracing_calls_adapter_with_the_documented_keywords(monkeypatch):
    """An adapter matching the README contract (keyword-only setup) is accepted."""
    import asyncio
    import sys
    from types import SimpleNamespace

    import mira.llm.kory as router

    calls = {}

    def setup_otlp_tracing(*, endpoint, service_name, token=None, environment=None, headers=None):
        calls.update(endpoint=endpoint, service_name=service_name, token=token, env=environment)

    async def traced_llm_call(fn, **kwargs):
        return fn()

    monkeypatch.setitem(
        sys.modules,
        "example_tracing",
        SimpleNamespace(setup_otlp_tracing=setup_otlp_tracing, traced_llm_call=traced_llm_call),
    )
    monkeypatch.setattr(router, "_tracing_ready", False)
    monkeypatch.setenv("MIRA_TRACING_MODULE", "example_tracing")
    monkeypatch.setenv("LLM_OTLP_ENDPOINT", "https://otlp.example.com")
    monkeypatch.setenv("CLAUDE_OTEL_SHARED_TOKEN", "synthetic")
    monkeypatch.setenv("ENVIRONMENT", "test")
    traced = router._shared_tracer()
    assert asyncio.run(traced(lambda: 7, name="x")) == 7
    assert calls == {
        "endpoint": "https://otlp.example.com",
        "service_name": "kory-source",
        "token": "synthetic",
        "env": "test",
    }


def test_exported_context_rejects_unexpected_inputs(tmp_path):
    from scripts.audit_public_image import audit_context

    for name in ("Dockerfile", ".dockerignore", "pyproject.toml", "README.md", "LICENSE"):
        (tmp_path / name).write_text("generic")
    assert audit_context(tmp_path) == []
    (tmp_path / "private-config.yaml").write_text("generic but not a build input")
    assert ("private-config.yaml", "unexpected-context-input") in audit_context(tmp_path)


def test_wheel_checks_metadata_and_unexpected_members(tmp_path):
    import zipfile

    from scripts.audit_public_image import audit_wheel

    path = tmp_path / "example.whl"
    with zipfile.ZipFile(path, "w") as wheel:
        wheel.writestr("example.dist-info/METADATA", "HAI-999999 synthetic marker")
        wheel.writestr("deployment.yaml", "generic")
    assert ("example.dist-info/METADATA", "internal-ticket") in audit_wheel(path)
    assert ("deployment.yaml", "unexpected-wheel-member") in audit_wheel(path)


def test_key_header_constant_is_not_a_key():
    assert "private-key" not in scan(b'HEADER = "-----BEGIN PRIVATE KEY-----"')
    assert "private-key" in scan(b"-----BEGIN PRIVATE KEY-----\n" + b"A" * 64)


def test_upstream_exception_requires_exact_path_and_bytes(monkeypatch):
    import hashlib

    from scripts import audit_public_image as audit

    data = b"hickory DNS library"
    monkeypatch.setattr(
        audit,
        "UPSTREAM_FINDINGS",
        {
            "vendor/binary": (
                hashlib.sha256(data).hexdigest(),
                frozenset({"organization-reference"}),
            ),
        },
    )
    assert not audit.scan_stream(io.BytesIO(data), "vendor/binary")
    assert "organization-reference" in audit.scan_stream(
        io.BytesIO(data + b"changed"), "vendor/binary"
    )
    assert "organization-reference" in audit.scan_stream(io.BytesIO(data), "other/binary")


def test_image_installs_the_reviewed_ddtrace_version():
    # pip resolves the serve extra independently of uv.lock in the image.
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    assert "ddtrace==4.17.3" in project["optional-dependencies"]["serve"]


def test_ddtrace_dns_exception_requires_path_digest_and_reviewed_strings(tmp_path, monkeypatch):
    import hashlib

    from scripts import audit_public_image as audit

    path = (
        "usr/local/lib/python3.12/site-packages/ddtrace/internal/native/"
        "_native.cpython-312-x86_64-linux-gnu.so"
    )
    data = b"hickory_proto\x00reqwest3dns7hickory18HickoryDnsResolver"

    def findings(name, content):
        return audit_image(_image(tmp_path, {"layer.tar": {name: content}}))

    reason = "organization-reference"
    assert findings(path, data) == [(path, reason)]
    monkeypatch.setattr(audit, "_DDTRACE_SHA256", hashlib.sha256(data).hexdigest())
    assert findings(path, data) == []
    assert findings(path, data + b"!") == [(path, reason)]
    assert findings("other/" + path, data) == [("other/" + path, reason)]

    # Even a matching digest cannot suppress unrelated matches in the same file.
    mixed = data + b"\x00hickory-example HAI-999999"
    monkeypatch.setattr(audit, "_DDTRACE_SHA256", hashlib.sha256(mixed).hexdigest())
    assert set(findings(path, mixed)) == {(path, reason), (path, "internal-ticket")}


def test_reviewer_program_may_carry_only_its_reviewed_strings(tmp_path):
    from scripts.audit_public_image import UPSTREAM_STRINGS

    reviewed = (
        b"\x00crate hickory-dns\x00https://github.com/hickoryai/goose/releases/download/\x00"
        b"https://api.github.com/repos/hickoryai/goose/attestations/sha256\x00"
        b"https://github.com/hickoryai/kory-cli/releases/download/{tag}/{asset}\x00"
        b"https://api.github.com/repos/hickoryai/kory-cli/attestations/sha256:{digest}\x00"
        b"https://github.com/hickoryai/kory-cli\x00"
    )
    # A synthetic stand-in for the rebuilt program.
    clean = _image(tmp_path, {"layer.tar": {"usr/local/bin/kory": reviewed}})
    assert audit_image(clean) == []
    codex = "node_modules/@openai/codex-linux-x64/vendor/x86_64-unknown-linux-musl/bin/"
    homes = (
        "usr/local/lib/node_modules/@openai/codex/",
        "usr/local/lib/node_modules/@agentclientprotocol/codex-acp/",
    )
    assert set(UPSTREAM_STRINGS) == {
        "usr/local/bin/kory",
        "usr/local/bin/node",
        "usr/local/lib/node_modules/@xai-official/grok/bin/grok-native",
        *(home + codex + name for home in homes for name in ("codex", "codex-code-mode-host")),
    }

    # The same bytes anywhere else are still findings.
    elsewhere = _image(tmp_path, {"layer.tar": {"usr/local/bin/other": reviewed}})
    assert ("usr/local/bin/other", "organization-reference") in audit_image(elsewhere)

    # Any other use of the name inside a reviewed program still fails.
    for extra in (b"hickory.example", b"github.com/hickoryai/other", b"Hickory AI", b"hickory-dn"):
        path = _image(tmp_path, {"layer.tar": {"usr/local/bin/kory": reviewed + extra}})
        assert ("usr/local/bin/kory", "organization-reference") in audit_image(path), extra
    # The archived router binary is no longer bundled and has no allowance.
    for name in ("router-acp", "router-resource-run"):
        router = _image(tmp_path, {"layer.tar": {f"usr/local/bin/{name}": b"hickory-dns"}})
        assert (f"usr/local/bin/{name}", "organization-reference") in audit_image(router)

    # Every other pattern is unaffected by the allowance.
    ticket = _image(tmp_path, {"layer.tar": {"usr/local/bin/kory": reviewed + b" HAI-999999"}})
    assert audit_image(ticket) == [("usr/local/bin/kory", "internal-ticket")]


def test_bundled_agent_may_carry_only_its_reviewed_strings(tmp_path):
    codex = (
        "usr/local/lib/node_modules/@openai/codex/node_modules/@openai/codex-linux-x64/"
        "vendor/x86_64-unknown-linux-musl/bin/codex"
    )
    host = codex + "-code-mode-host"
    node = "usr/local/bin/node"
    # Synthetic stand-ins shaped like the reviewed bytes: crate names run
    # together with line numbers, and a token prefix followed by variable names.
    names = (
        b"registry/hickory-proto-0.25.2/src/op.rs:149hickory_resolver::name_server\x00"
        b"208hickory_proto HickoryDns rama_dns::hickory/home rama-dns/src/hickory.rs:31 hickory-dns"
    )
    variables = b"github_pat_GITHUB_TOKENGH_ENTERPRISE_TOKENGITHUB_ENTERPRISE_TOKENevent"
    base64 = b"QQxsaiENA0ACQCAKIA1JDQACQCATIAFGDQAAAkAgAigCjAEiAEUNACACKAKIASACKAKUARCSDCAAIx"
    clean = _image(
        tmp_path,
        {"layer.tar": {codex: names + variables, host: b"hickory-dns", node: base64}},
    )
    assert audit_image(clean) == []

    def findings(files):
        return set(audit_image(_image(tmp_path, {"layer.tar": files})))

    # Each list belongs to one path. The same bytes in another file fail.
    assert findings({host: names}) == {(host, "organization-reference")}
    assert findings({node: variables}) == {(node, "credential")}
    assert findings({codex: base64}) == {(codex, "credential")}
    assert findings({"usr/local/bin/other": base64}) == {("usr/local/bin/other", "credential")}

    # A real-looking credential in a listed file still fails.
    token = b"github_pat_" + b"A1b2C3d4E5" * 4
    assert findings({codex: names + b" " + token}) == {(codex, "credential")}
    assert findings({node: base64 + b" AKIAQQQQQQQQQQQQQQQQ"}) == {(node, "credential")}
    assert findings({codex: b"ghp_" + b"a1B2" * 10}) == {(codex, "credential")}
    # Each reviewed suffix passes when a non-token byte ends the run. Any
    # other token byte after the prefix, or after a suffix, fails.
    from scripts.audit_public_image import CODEX_TOKEN_PREFIX, CODEX_TOKEN_SUFFIXES

    for suffix in CODEX_TOKEN_SUFFIXES:
        for end in (b"\x00", b" ", b"-"):
            assert findings({codex: CODEX_TOKEN_PREFIX + suffix + end}) == set(), suffix
        assert findings({codex: CODEX_TOKEN_PREFIX + suffix + b"_stream"}) == {
            (codex, "credential")
        }
    assert findings({codex: CODEX_TOKEN_PREFIX + b"other\x00"}) == {(codex, "credential")}
    # A token joined to a reviewed string is not covered by it.
    assert findings({codex: names + variables + b"11" + b"A" * 40}) == {(codex, "credential")}
    joined = b"github_pat_GITHUB_TOKENGH_ENTERPRISE_TOKENGITHUB_ENTERPRISE_TOKEN11" + b"A" * 40
    assert findings({codex: joined + b" " + variables}) == {(codex, "credential")}
    # So does any other use of the name, and every other pattern.
    for extra in (b"hickory.example", b"hickory-proto-internal", b"Hickory AI"):
        assert findings({codex: names + extra}) == {(codex, "organization-reference")}, extra
    assert findings({node: base64 + b" HAI-999999"}) == {(node, "internal-ticket")}


def test_reviewer_info_reports_recorded_build_and_missing_commands(tmp_path, monkeypatch, capsys):
    from mira.auto_review import reviewer_info

    (tmp_path / "agent-versions").mkdir()
    (tmp_path / "agent-versions" / "codex").write_text("1.2.3\n")
    (tmp_path / "reviewer-build.json").write_text('{"agent_cli": "def"}')
    present = tmp_path / "present"
    present.write_text("#!/bin/sh\necho 'present 9.9.9'\n")
    present.chmod(0o755)
    monkeypatch.setenv("KORY_SOURCE_BUILD_INFO_DIR", str(tmp_path))
    monkeypatch.setattr(reviewer_info, "COMMANDS", (("present", str(present)),))
    assert reviewer_info.main(["--check"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info == {
        "build": {"agent_cli": "def"},
        "agent_packages": {"codex": "1.2.3"},
        "commands": {"present": "present 9.9.9"},
    }
    monkeypatch.setattr(
        reviewer_info, "COMMANDS", (("present", str(present)), ("absent", "/nonexistent/absent"))
    )
    assert reviewer_info.main([]) == 0
    assert json.loads(capsys.readouterr().out)["commands"]["absent"] is None
    assert reviewer_info.main(["--check"]) == 1
