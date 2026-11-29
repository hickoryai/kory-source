"""The review-pr hook gates ticket branches and leaves other branches open."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "scripts" / "review_pr_hook.py"
INSTALLED_PACK = Path("~/.claude/skills/review-pr").expanduser()
TICKET = "HAI-1-feature"
OTHER = "feature-cleanup"


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def _make_repo(path: Path, branch: str) -> Path:
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "dev@example.com")
    _git(path, "config", "user.name", "Dev")
    (path / "file.txt").write_text("one\n")
    _git(path, "add", "file.txt")
    _git(path, "commit", "-q", "-m", "init")
    if branch != "main":
        _git(path, "checkout", "-q", "-b", branch)
    return path


@pytest.fixture
def ticket_repo(tmp_path: Path) -> Path:
    return _make_repo(tmp_path / "ticket", TICKET)


@pytest.fixture
def other_repo(tmp_path: Path) -> Path:
    return _make_repo(tmp_path / "other", OTHER)


@pytest.fixture
def hook(tmp_path: Path) -> Path:
    """A copy of the shim in a checkout with no pack of its own."""
    scripts = tmp_path / "checkout" / "scripts"
    scripts.mkdir(parents=True)
    copy = scripts / HOOK.name
    shutil.copy(HOOK, copy)
    return copy


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


def _fake_pack(home: Path, source: str) -> None:
    hooks = home / ".claude" / "skills" / "review-pr" / "hooks"
    hooks.mkdir(parents=True)
    (hooks / "entry.py").write_text(source)


def _installed_pack(home: Path) -> None:
    if not (INSTALLED_PACK / "hooks" / "entry.py").is_file():
        pytest.skip("review-pr pack is not installed")
    skills = home / ".claude" / "skills"
    skills.mkdir(parents=True)
    (skills / "review-pr").symlink_to(INSTALLED_PACK.resolve())


def _run(hook: Path, home: Path, cwd: Path, command: str) -> subprocess.CompletedProcess[str]:
    payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}
    return subprocess.run(
        [sys.executable, str(hook)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        cwd=cwd,
        env={**os.environ, "HOME": str(home)},
        check=False,
    )


@pytest.mark.parametrize(
    "command",
    [
        "git push -u origin HEAD",
        "gh pr create --draft --body-file body.md",
        "git send-pack origin HEAD",
        "gi''t push",
        'g"it" push',
        "GIT_TRACE=1 git -c core.x=y push",
        'python3 -c \'import subprocess; subprocess.call(["git", "push"])\'',
        "bash -c 'git push'",
        "echo $(git push)",
        "echo `git push`",
        "git status && git push",
        "git status\ngit push",
    ],
)
def test_missing_pack_refuses_publish_on_ticket_branch(
    hook: Path, home: Path, ticket_repo: Path, command: str
) -> None:
    result = _run(hook, home, ticket_repo, command)
    assert result.returncode == 2, command
    assert "~/.claude/skills/review-pr" in result.stderr
    assert json.loads(result.stdout)["decision"] == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        'git commit -m "pushed the fix"',
        "echo legitimate pushed",
        'echo "ghost protocol created"',
        "git stash push -m wip",
        "uv run pytest tests/",
    ],
)
def test_missing_pack_leaves_other_commands_open_on_ticket_branch(
    hook: Path, home: Path, ticket_repo: Path, command: str
) -> None:
    assert _run(hook, home, ticket_repo, command).returncode == 0, command


@pytest.mark.parametrize(
    "command",
    [
        "git push -u origin HEAD",
        "gh pr create --draft --body x",
        'gh pr create --body "Follow-up to HAI-12-old"',
    ],
)
def test_missing_pack_leaves_other_branches_open(
    hook: Path, home: Path, other_repo: Path, command: str
) -> None:
    assert _run(hook, home, other_repo, command).returncode == 0, command


def test_missing_pack_resolves_the_checkout_the_command_targets(
    hook: Path, home: Path, ticket_repo: Path, other_repo: Path
) -> None:
    for command in (
        f"git -C {ticket_repo} push",
        f"git --git-dir={ticket_repo}/.git push",
        f"GIT_DIR={ticket_repo}/.git git push",
        f"cd {ticket_repo} && git push",
        f"git push origin {TICKET}",
    ):
        assert _run(hook, home, other_repo, command).returncode == 2, command
    assert _run(hook, home, ticket_repo, f"git -C {other_repo} push").returncode == 0


def test_missing_pack_refuses_a_push_whose_checkout_cannot_be_read(
    hook: Path, home: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "not-a-checkout"
    outside.mkdir()
    assert _run(hook, home, outside, "git push").returncode == 2
    assert _run(hook, home, outside, "ls").returncode == 0


def test_broken_pack_fails_closed_on_ticket_branch(
    hook: Path, home: Path, ticket_repo: Path, other_repo: Path
) -> None:
    _fake_pack(home, "raise RuntimeError('boom')\n")
    result = _run(hook, home, ticket_repo, "git push")
    assert result.returncode == 2
    assert "boom" in result.stderr
    assert _run(hook, home, other_repo, "git push").returncode == 0


def test_hung_pack_fails_closed_before_the_hook_deadline(
    hook: Path, home: Path, ticket_repo: Path
) -> None:
    _fake_pack(home, "import time\ntime.sleep(60)\n")
    started = time.monotonic()
    result = _run(hook, home, ticket_repo, "git push")
    assert result.returncode == 2
    assert "~/.claude/skills/review-pr" in result.stderr
    assert time.monotonic() - started < 30


@pytest.mark.parametrize("code", [0, 2])
def test_pack_output_and_exit_code_are_forwarded(
    hook: Path, home: Path, ticket_repo: Path, code: int
) -> None:
    _fake_pack(home, f"import sys\nsys.stdin.read()\nprint('pack-says-{code}')\nsys.exit({code})\n")
    result = _run(hook, home, ticket_repo, "git push")
    assert result.returncode == code
    assert result.stdout.strip() == f"pack-says-{code}"


def test_checkout_pack_wins_over_the_installed_pack(
    hook: Path, home: Path, ticket_repo: Path
) -> None:
    checkout_hooks = hook.parents[1] / ".claude" / "skills" / "review-pr" / "hooks"
    checkout_hooks.mkdir(parents=True)
    (checkout_hooks / "entry.py").write_text("import sys\nprint('checkout-pack')\n")
    _fake_pack(home, "import sys\nprint('home-pack')\nsys.exit(2)\n")
    result = _run(hook, home, ticket_repo, "git push")
    assert result.returncode == 0
    assert result.stdout.strip() == "checkout-pack"


def test_installed_pack_gates_ticket_branch_push_on_the_record(
    hook: Path, home: Path, ticket_repo: Path
) -> None:
    _installed_pack(home)
    refused = _run(hook, home, ticket_repo, f"git push -u origin {TICKET}")
    assert refused.returncode == 2
    assert "BLOCKED by review-pr" in refused.stderr

    head = _git(ticket_repo, "rev-parse", "HEAD")
    body = f"**Author self-review**\nRole: self-review\nHead `{head}`\n\nNo findings.\n---\nModel: test-model\n"
    record = subprocess.run(
        [str(INSTALLED_PACK / "scripts" / "record-author-self-review")],
        input=body,
        capture_output=True,
        text=True,
        cwd=ticket_repo,
        check=False,
    )
    assert record.returncode == 0, record.stderr
    allowed = _run(hook, home, ticket_repo, f"git push -u origin {TICKET}")
    assert allowed.returncode == 0, allowed.stderr

    pr_body = ticket_repo / "pr-body.md"
    pr_body.write_text(body.replace("No findings.", "Different text."))
    assert (
        _run(hook, home, ticket_repo, f"gh pr create --draft --body-file {pr_body}").returncode == 2
    )
    pr_body.write_text(body)
    assert (
        _run(hook, home, ticket_repo, f"gh pr create --draft --body-file {pr_body}").returncode == 0
    )


def test_installed_pack_leaves_other_branches_open(
    hook: Path, home: Path, other_repo: Path
) -> None:
    _installed_pack(home)
    assert _run(hook, home, other_repo, "git push -u origin HEAD").returncode == 0
    assert _run(hook, home, other_repo, "gh pr create --draft --body x").returncode == 0
