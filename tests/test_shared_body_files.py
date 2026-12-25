"""The shared check that keeps one session's text out of another session's pull request."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / ".agents/hooks/kory-source"
CLIENTS = ("claude", "codex", "grok", "agy", "kory")
OWN = "/tmp/kory-session-abc-123"


@pytest.fixture
def fire(tmp_path):
    root = tmp_path / "app"
    (root / ".git").mkdir(parents=True)
    shutil.copytree(HOOKS, root / ".agents/hooks/kory-source", ignore=lambda *_: ["__pycache__"])

    def run(command: str, client: str = "claude", session: str = "abc-123", **env: str):
        payload: dict = {"cwd": str(root), "session_id": session, "hook_event_name": "PreToolUse"}
        payload |= {"tool_name": "Bash", "tool_input": {"command": command}}
        if client == "grok":
            payload = {"cwd": str(root), "sessionId": session, "hookEventName": "PreToolUse"}
            payload |= {"toolName": "run_terminal_command", "toolInput": {"command": command}}
        elif client == "agy":
            payload = {"conversationId": session, "hookEventName": "PreToolUse"}
            payload["workspacePaths"] = [str(root)]
            payload["toolCall"] = {"name": "run_command", "args": {"CommandLine": command}}
        elif client == "kory":
            payload = {"session_id": session, "event": "PreToolUse", "working_dir": str(root)}
            payload |= {"tool_name": "developer__shell", "tool_input": {"command": command}}
        done = subprocess.run(
            [sys.executable, str(root / ".agents/hooks/kory-source/hook.py"), "PreToolUse"],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env={"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home"), **env},
            cwd=root,
            timeout=30,
        )
        assert "hook skipped" not in done.stderr, done.stderr
        refused = json.loads(done.stdout)["reason"] if done.stdout else None
        assert done.returncode == (2 if refused and client != "agy" else 0)
        return refused

    return run


@pytest.mark.parametrize("client", CLIENTS)
def test_every_client_refuses_the_shared_file_and_accepts_the_session_folder(fire, client):
    refused = fire("gh pr create --draft --body-file /tmp/body.md", client)
    assert "/tmp/body.md" in refused
    assert f"{OWN}/body.md" in refused  # A plain CLI session learns its folder here.
    assert fire(f"gh pr create --draft --body-file {OWN}/body.md", client) is None


@pytest.mark.parametrize(
    "command",
    [
        "gh pr edit 7 --body-file=/tmp/body.md",
        "gh pr create -F /tmp/body.md",
        "gh pr create -dF/tmp/body.md",
        "gh pr comment 7 -F '/tmp/body.md'",
        "gh pr review 7 --comment --body-file /tmp/review.md",
        "gh issue create --title x --body-file /tmp/body.md",
        "gh -R acme/app pr edit 7 --body-file /tmp/body.md",
        "gh api -X PATCH repos/acme/app/pulls/7 -F body=@/tmp/body.md",
        "gh api repos/acme/app/pulls/7 --field=body=@/tmp/body.md",
        "gh pr create --body-file - < /tmp/body.md",
        "cat > /tmp/body.md <<'EOF'\ntext\nEOF\ngh pr create --body-file /tmp/body.md",
        "cd /tmp && gh pr create -R acme/app --body-file body.md",
        "B=/tmp/body.md; gh pr create --body-file $B",
        'gh pr create --body-file "${TMPDIR:-/tmp}/body.md"',
        "bash -c 'gh pr create --body-file /tmp/body.md'",
        "gh pr create --body-file /tmp/pr-text/body.md",
        "gh pr create --body-file /tmp/body-$NUMBER.md",
        "gh pr create --body-file ~/body.md",
        "gh pr create --body-file /tmp/kory-session-other/body.md",
        "gh pr create --body-file /tmp/kory-session-abc-1234/body.md",
        "gh pr create --body-file /tmp/kory-session-abc-123/../body.md",
        "gh pr create --body-file /tmp/kory-session-abc-123-other/body.md",
        "gh pr create --body-file /tmp/body-abc-123.md",
        "gh pr create --body-file /tmp/mktemp/body.md",
        "gh pr create --body-file /tmp/body.XXXXXX",
        "f=$(mktemp -u); gh pr create --body-file $f",
        "f=$(mktemp --dry-run); gh pr create --body-file $f",
        "f=$(mktemp --dry); gh pr create --body-file $f",
        "f=$(mktemp -qup/tmp); gh pr create --body-file $f",
        "f=$(mktemp -p /tmp -u); gh pr create --body-file $f",
        "gh pr create --body-file /tmp/\ufffb/body.md",
        "gh pr create -F= --body-file /tmp/body.md",
        'd=$(mktemp -d); gh pr create --body-file "$d/../body.md"',
        "gh pr create -F=/tmp/body.md",
        "gh pr create -dF=/tmp/body.md",
        "gh pr review 7 -rF /tmp/body.md",
        "gh pr merge 7 -sF /tmp/body.md",
        "gh pr create -F notes/body.md --body-file /tmp/body.md",
        "gh api repos/acme/app/pulls/7 -F=body=@/tmp/body.md",
        "gh api repos/acme/app/pulls/7 -iF body=@/tmp/body.md",
        "gh api repos/acme/app/pulls/7 --input /tmp/body.json",
        "gh api repos/acme/app/pulls/7 --input=/tmp/body.json",
        "gh api repos/acme/app/pulls/7 --input - < /tmp/body.json",
    ],
)
def test_refuses_a_file_that_other_sessions_can_write(fire, command):
    assert "other agent sessions" in fire(command)


@pytest.mark.parametrize(
    "command",
    [
        f"mkdir -p {OWN} && gh pr edit 7 -F {OWN}/body.md",
        "gh pr create --body-file /tmp/client/abc-123/scratchpad/body.md",
        'd=$(mktemp -d); echo x > "$d/body.md"; gh pr create --body-file "$d/body.md"',
        "f=$(mktemp /tmp/body.XXXXXX) && gh pr create --body-file $f",
        "f=$(mktemp -p /tmp/up) && gh pr create --body-file $f",
        "f=$(mktemp -qp/tmp/up --suffix -u) && gh pr create --body-file $f",
        "gh pr create --body-file notes/body.md",
        "echo x | gh pr create --body-file -",
        "gh pr create --body-file - <<'EOF'\nSee /tmp/body.md\nEOF",
        "gh pr create --body 'Use --body-file /tmp/body.md'",
        "gh pr create --title -F/tmp/body.md --body x",
        "gh pr create -t --body-file=/tmp/body.md -b x",
        "gh pr create -F /tmp/body.md --body-file notes/body.md",
        "gh pr comment 7 -b x -- -F /tmp/body.md",
        f"gh api repos/acme/app/pulls/7 --input {OWN}/body.json",
        "gh api repos/acme/app/pulls/7 -f body=@/tmp/body.md",
        "gh api repos/acme/app/pulls -F page=2",
        "cat /tmp/body.md; gh pr view 7",
        "echo gh pr create --body-file /tmp/body.md",
    ],
)
def test_accepts_the_sessions_own_text(fire, command):
    assert fire(command) is None


def test_a_longer_session_id_has_its_own_folder(fire):
    command = f"gh pr create --body-file {OWN}-other/body.md"
    assert fire(command, session="abc-123-other") is None


def test_a_kory_code_session_uses_its_kory_code_id(fire):
    env = {"KORY_CODE_SESSION_ID": "kc-9", "TMPDIR": "/tmp/box"}
    assert "/tmp/box/kory-session-kc-9/body.md" in fire("gh pr create -F /tmp/body.md", **env)
    own = 'gh pr create -F "${TMPDIR:-/tmp}/kory-session-$KORY_CODE_SESSION_ID/body.md"'
    assert fire(own, **env) is None
    # Without the variable the shell would write to a folder that every session shares.
    assert "other agent sessions" in fire(own)


def test_a_call_without_a_session_id_is_told_to_make_a_new_file(fire):
    assert "mktemp" in fire("gh pr create --body-file /tmp/body.md", session="")


def test_the_file_is_installed():
    copied = json.loads((HOOKS / "files.json").read_text())["copy"]
    assert ".agents/hooks/kory-source/body_files.py" in copied
