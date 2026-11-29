"""The review-pr hook gates ticket branches and leaves other branches open."""

from __future__ import annotations

import json
import os
import subprocess
import sys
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


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "dev@example.com")
    _git(path, "config", "user.name", "Dev")
    (path / "file.txt").write_text("one\n")
    _git(path, "add", "file.txt")
    _git(path, "commit", "-q", "-m", "init")
    return path


def _run(repo: Path, home: Path, command: str) -> subprocess.CompletedProcess[str]:
    payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(repo)}
    env = {**os.environ, "HOME": str(home)}
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        cwd=repo,
        env=env,
        check=False,
    )


def _home_with_pack(tmp_path: Path) -> Path:
    if not (INSTALLED_PACK / "hooks" / "entry.py").is_file():
        pytest.skip("review-pr pack is not installed")
    home = tmp_path / "home"
    skills = home / ".claude" / "skills"
    skills.mkdir(parents=True)
    (skills / "review-pr").symlink_to(INSTALLED_PACK.resolve())
    return home


def test_missing_pack_refuses_ticket_branch_push_and_names_install_path(
    repo: Path, tmp_path: Path
) -> None:
    _git(repo, "checkout", "-q", "-b", TICKET)
    result = _run(repo, tmp_path / "empty-home", "git push -u origin HEAD")
    assert result.returncode == 2
    assert "~/.claude/skills/review-pr" in result.stderr
    assert json.loads(result.stdout)["decision"] == "deny"


def test_missing_pack_refuses_ticket_branch_pr_create(repo: Path, tmp_path: Path) -> None:
    _git(repo, "checkout", "-q", "-b", TICKET)
    result = _run(repo, tmp_path / "empty-home", "gh pr create --draft --body-file body.md")
    assert result.returncode == 2


def test_missing_pack_leaves_other_branches_open(repo: Path, tmp_path: Path) -> None:
    _git(repo, "checkout", "-q", "-b", OTHER)
    assert _run(repo, tmp_path / "empty-home", "git push -u origin HEAD").returncode == 0
    assert _run(repo, tmp_path / "empty-home", "gh pr create --draft --body x").returncode == 0


def test_missing_pack_leaves_other_commands_open_on_ticket_branch(
    repo: Path, tmp_path: Path
) -> None:
    _git(repo, "checkout", "-q", "-b", TICKET)
    assert _run(repo, tmp_path / "empty-home", "git status").returncode == 0


def test_broken_pack_fails_closed_on_ticket_branch(repo: Path, tmp_path: Path) -> None:
    home = tmp_path / "home"
    hooks = home / ".claude" / "skills" / "review-pr" / "hooks"
    hooks.mkdir(parents=True)
    (hooks / "entry.py").write_text("raise RuntimeError('boom')\n")
    _git(repo, "checkout", "-q", "-b", TICKET)
    result = _run(repo, home, "git push")
    assert result.returncode == 2
    assert "boom" in result.stderr
    _git(repo, "checkout", "-q", "-b", OTHER)
    assert _run(repo, home, "git push").returncode == 0


def test_installed_pack_gates_ticket_branch_push_on_the_record(repo: Path, tmp_path: Path) -> None:
    home = _home_with_pack(tmp_path)
    _git(repo, "checkout", "-q", "-b", TICKET)
    refused = _run(repo, home, f"git push -u origin {TICKET}")
    assert refused.returncode == 2
    assert "BLOCKED by review-pr" in refused.stderr

    head = _git(repo, "rev-parse", "HEAD")
    body = f"**Author self-review**\nRole: self-review\nHead `{head}`\n\nNo findings.\n---\nModel: test-model\n"
    record = subprocess.run(
        [str(INSTALLED_PACK / "scripts" / "record-author-self-review")],
        input=body,
        capture_output=True,
        text=True,
        cwd=repo,
        check=False,
    )
    assert record.returncode == 0, record.stderr
    allowed = _run(repo, home, f"git push -u origin {TICKET}")
    assert allowed.returncode == 0, allowed.stderr

    mismatched = repo / "pr-body.md"
    mismatched.write_text(body.replace("No findings.", "Different text."))
    create = _run(repo, home, f"gh pr create --draft --body-file {mismatched}")
    assert create.returncode == 2
    mismatched.write_text(body)
    assert _run(repo, home, f"gh pr create --draft --body-file {mismatched}").returncode == 0


def test_installed_pack_leaves_other_branches_open(repo: Path, tmp_path: Path) -> None:
    home = _home_with_pack(tmp_path)
    _git(repo, "checkout", "-q", "-b", OTHER)
    assert _run(repo, home, "git push -u origin HEAD").returncode == 0
    assert _run(repo, home, "gh pr create --draft --body x").returncode == 0
