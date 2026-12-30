"""The shared check that keeps one session's text out of another session's pull request."""

from __future__ import annotations

import json
import os
import shlex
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
    subprocess.run(["git", "init", "-q", str(root)], check=True)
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

    run.root = root
    return run


@pytest.mark.parametrize("client", CLIENTS)
def test_every_client_refuses_the_shared_file_and_accepts_the_session_folder(fire, client):
    refused = fire("gh pr create --draft --body-file /tmp/body.md", client)
    assert "/tmp/body.md" in refused
    assert f"{OWN}/body.md" in refused  # A plain CLI session learns its folder here.
    assert fire(f"gh pr create --draft --body-file {OWN}/body.md", client) is None


@pytest.mark.parametrize(
    "action", ["pr create", "pr edit 7", "pr revert 7", "issue create", "issue edit 7"]
)
@pytest.mark.parametrize("flag", ["--title", "-t"])
def test_inline_title_uses_the_same_file_provenance_as_the_body(fire, action, flag):
    other = "/tmp/kory-session-other/title.md"
    assert other in fire(f'gh {action} {flag} "$(cat {other})"')
    assert fire(f'gh {action} {flag} "$(cat {OWN}/title.md)"') is None


@pytest.mark.parametrize("last", ["--body", "-b"])
def test_only_the_last_inline_body_value_is_checked(fire, last):
    other = "/tmp/kory-session-other/body.md"
    assert fire(f'gh pr edit 7 --body "$(cat {other})" {last} example') is None
    assert other in fire(f'gh pr edit 7 --body example {last} "$(cat {other})"')


@pytest.mark.parametrize(
    "command",
    [
        "gh pr edit 7 --body-file=/tmp/body.md",
        "gh pr create -F /tmp/body.md",
        "X=gh; $X pr create -F /tmp/body.md",
        "gh pr create -dF/tmp/body.md",
        "gh pr create -d=F --body-file /tmp/body.md",
        "gh pr create -d=FALSE -F /tmp/body.md",
        "gh pr comment 7 -F '/tmp/body.md'",
        "gh pr review 7 --comment --body-file /tmp/review.md",
        "gh issue create --title x --body-file /tmp/body.md",
        "gh -R acme/app pr edit 7 --body-file /tmp/body.md",
        'gh -R acme/app pr create --body "$(cat /tmp/body.md)"',
        'gh pr comment 7 -b "$(cat < /tmp/body.md)"',
        'gh pr revert 7 --body "$(< /tmp/body.md)"',
        'gh api repos/acme/app/pulls/7 -f "body=$(cat /tmp/body.md)"',
        'body=$(cat /tmp/body.md); gh pr edit 7 --body "$body"',
        'gh pr merge 7 -t "$(cat /tmp/subject.md)"',
        "gh api -X PATCH repos/acme/app/pulls/7 -F body=@/tmp/body.md",
        "gh api repos/acme/app/pulls/7 --field=body=@/tmp/body.md",
        "gh pr create --body-file - < /tmp/body.md",
        "cat > /tmp/body.md <<'EOF'\ntext\nEOF\ngh pr create --body-file /tmp/body.md",
        'gh pr create --body-file "${TMPDIR:-/tmp}/body.md"',
        "gh pr create --body-file /tmp/pr-text/body.md",
        "gh pr create --body-file ~/body.md",
        "gh pr create --body-file /tmp/kory-session-other/body.md",
        "gh pr create --body-file /tmp/kory-session-abc-1234/body.md",
        "gh pr create --body-file /tmp/kory-session-abc-123/../body.md",
        "gh pr create --body-file /tmp/kory-session-abc-123-other/body.md",
        "gh pr create --body-file /tmp/body-abc-123.md",
        "gh pr create --body-file /tmp/mktemp/body.md",
        "gh pr create --body-file /tmp/body.XXXXXX",
        "gh pr create --body-file /tmp/\ufffb/body.md",
        "gh pr create -F= --body-file /tmp/body.md",
        "gh pr create -F=/tmp/body.md",
        "gh pr create -dF=/tmp/body.md",
        "gh pr review 7 -rF /tmp/body.md",
        "gh pr merge 7 -sF /tmp/body.md",
        "gh pr create -F notes/body.md --body-file /tmp/body.md",
        "gh api repos/acme/app/pulls/7 -F=body=@/tmp/body.md",
        "gh api repos/acme/app/pulls/7 -iF body=@/tmp/body.md",
        "gh api repos/acme/app/pulls/7 --input /tmp/body.json",
        "gh api graphql -F query=@/tmp/query.graphql",
        "gh api gists -F 'files[a][content]=@/tmp/body.md'",
        "gh api repos/acme/app/pulls/7 --input=/tmp/body.json",
        "gh api repos/acme/app/pulls/7 --input - < /tmp/body.json",
        'gh pr create --title "$(cat /tmp/title.md)" --body "text"',
    ],
)
def test_refuses_a_file_that_other_sessions_can_write(fire, command):
    assert "other agent sessions" in fire(command)


@pytest.mark.parametrize(
    "command",
    [
        f"mkdir -p {OWN} && gh pr edit 7 -F {OWN}/body.md",
        "gh pr create --body-file /tmp/client/abc-123/scratchpad/body.md",
        'f=$(mktemp); echo x > "$f"; gh pr create --body-file "$f"',
        "f=$(mktemp /tmp/body.XXXXXX) && gh pr create --body-file $f",
        "f=$(mktemp -p /tmp/up) && gh pr create --body-file $f",
        "f=$(mktemp -qp/tmp/up --suffix -u) && gh pr create --body-file $f",
        "gh pr create --body-file notes/body.md",
        "gh pr create --body-file - <<< 'some text'",
        "gh pr create --title cd --body-file notes/body.md",
        "gh pr create -d=FALSE --body-file notes/body.md",
        "gh pr create --body-file - <<'EOF'\nSee /tmp/body.md\nEOF",
        "gh pr create --body 'Use --body-file /tmp/body.md'",
        f'gh pr comment 7 --body "$(cat {OWN}/body.md)"',
        'gh pr create --body "$(cat notes/body.md)"',
        f'gh pr create --title "$(cat {OWN}/title.md)" --body "text"',
        "gh pr comment 7 --body '$(cat /tmp/body.md)'",
        "gh pr create --title -F/tmp/body.md --body x",
        "gh pr create -t --body-file=/tmp/body.md -b x",
        "gh pr create -F /tmp/body.md --body-file notes/body.md",
        "gh pr comment 7 -b x -- -F /tmp/body.md",
        f"gh api repos/acme/app/pulls/7 --input {OWN}/body.json",
        "gh api repos/acme/app/pulls/7 -f body=@/tmp/body.md",
        'gh api repos/acme/app/pulls/7 -f "body=$(cat notes/body.md)"',
        'gh api repos/acme/app/pulls/7 -F "body=prefix $(cat notes/body.md)"',
        "gh api repos/acme/app/pulls -F page=2",
        "cat /tmp/body.md; gh pr view 7",
        "echo gh pr create --body-file /tmp/body.md",
        "/usr/bin/xargs -n 1 gh pr view",
        'f=$(mktemp body.XXXXXX); gh pr create --body-file "$f"',
        f"printf text > {OWN}/body.md; gh pr edit 7 -F {OWN}/body.md",
        f"cp notes/body.md {OWN}/body.md && gh pr create -F {OWN}/body.md",
        f"gh pr create -F {OWN}/body.md; mv {OWN}/body.md {OWN}/sent.md",
        "timeout 60 gh pr create --body-file - <<'EOF'\nSee /tmp/body.md\nEOF",
        "gh pr create --title '{draft}' --body-file - <<< text | cat",
        "gh pr create --body-file - <<-EOF 2>&1 >/dev/null\n\ttext\n\tEOF",
        f"gh pr create --body-file - < {OWN}/body.md",
        f"coproc gh pr create --body-file {OWN}/body.md",
        f"gh pr create -F {OWN}/body.md | cat",
        f"gh pr create -F {OWN}/body.md &",
    ],
)
def test_accepts_the_sessions_own_text(fire, command):
    assert fire(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "cd /tmp && gh pr create -R acme/app --body-file body.md",
        "B=/tmp/body.md; gh pr create --body-file $B",
        "bash -c 'gh pr create --body-file /tmp/body.md'",
        "gh pr create --body-file /tmp/body-$NUMBER.md",
        "echo x | gh pr create --body-file -",
        "cat /tmp/body.md | gh pr create --body-file -",
        "cat /tmp/body.json | gh api repos/acme/app/pulls/7 --input -",
        "{ gh pr create --body-file -; } < $BODY",
        "command cd /tmp; gh pr create --body-file body.md",
        ". ./setup; gh pr create --body-file body.md",
        'd=$(mktemp -d); gh pr create --body-file "$d/body.md"',
        'd=$(mktemp -d) && gh pr create --body-file "$d/body.md"',
        "f=$(mktemp --directory); gh pr create --body-file $f",
        "f=$(mktemp -u); gh pr create --body-file $f",
        "f=$(mktemp --dry-run); gh pr create --body-file $f",
        "f=$(mktemp --dry); gh pr create --body-file $f",
        "f=$(mktemp -qup/tmp); gh pr create --body-file $f",
        "f=$(mktemp -p /tmp -u); gh pr create --body-file $f",
        "eval 'gh pr create --body-file /tmp/body.md'",
        "eval -- 'gh pr create --body-file /tmp/body.md'",
        f"env -S 'gh pr create --body-file {OWN}/body.md'",
        f"eval -- 'gh pr create --body-file {OWN}/body.md'",
        'gh pr create --body-file "$BODY"',
        'gh pr create --body-file "$(cat /tmp/path.txt)"',
        'body=$(cat /tmp/path.txt); gh pr create -F "$body"',
        'gh api repos/acme/app/pulls/7 --input "$(cat /tmp/path.txt)"',
        'gh api repos/acme/app/pulls/7 -F "body=$(cat /tmp/body.md)"',
        'gh api repos/acme/app/pulls/7 --field "body=$(cat notes/body.md)"',
        'gh "$(cat /tmp/group)" create --body-file /tmp/body.md',
        'gh pr create "$(cat /tmp/option)"',
        'gh pr create --"$(cat /tmp/option)" /tmp/body.md',
        'gh pr create -"$(cat /tmp/option)" /tmp/body.md',
        '"$(cat /tmp/program)" pr create --body-file notes/body.md',
        "D=/tmp; (D=notes); gh pr create --body-file $D/body.md",
        "false && D=notes; gh pr create --body-file $D/body.md",
        "f=$(mktemp); f=/tmp/body.md; gh pr create --body-file $f",
        "f=$(mktemp); read f; gh pr create --body-file $f",
        "f=$(mktemp); g() { local f=/tmp/b.md; gh pr create -F $f; }; g",
        "true || HELD=$(mktemp); gh pr create --body-file $HELD",
        "TMPDIR=/srv; gh pr create --body-file ${TMPDIR:-/tmp}/body.md",
        "gh pr create --body-file ${HOME%/*}/body.md",
        "gh pr create --body-file /tmp/kory-session-*/body.md",
        "eval 'cd /tmp'; gh pr create --body-file body.md",
        "env -C /tmp gh pr create --body-file body.md",
        "gh pr create --body-file",
        "exec < /tmp/body.md; gh pr create --body-file -",
        "gh pr edit 7 $ARGS",
        'd=$(mktemp -d); gh pr create --body-file "$d/../body.md"',
        "false && d=$(mktemp -d); gh pr create --body-file $d/tmp/body.md",
        "d=$(mktemp -d); gh pr create --body-file /tmp/$d/body.md",
        "gh pr create --body-file $TMPDIR/tmp/body.md",
        'd=$(mktemp -d); gh pr create -F "$d/$LEAF"',
        'd=$(mktemp -d); gh pr create -F "$d/"*.md',
        'f=$(mktemp); gh pr create -F "$f/body.md"',
        'f=prefix$(mktemp); gh pr create -F "$f"',
        'f=$(mktemp body.XXXXXX); cd /tmp; gh pr create -F "$f"',
        'f=$(printf /tmp/example.md; mktemp >/dev/null); gh pr create -F "$f"',
        'f=$(mktemp --help); gh pr create -F "$f"',
        'f=$(mktemp >/dev/null); gh pr create -F "$f"',
        'f=$(mktemp; printf text); gh pr create -F "$f"',
        "xargs gh api repos/acme/demo/issues",
        "/usr/bin/xargs gh pr",
        "env xargs --arg-file /tmp/args gh issue",
        "time -p . ./setup; gh pr create --body-file body.md",
        "command . ./setup; gh pr create --body-file body.md",
        "time -p gh pr create --body-file body.md",
        "time -p cd /tmp; gh pr create --body-file body.md",
        "trap 'cd /tmp' DEBUG; gh pr create --body-file body.md",
        "cat /tmp/body.md | gh pr create --body-file - <<< text",
        f"cat /tmp/body.md |\n gh pr create --body-file - < {OWN}/body.md",
        "cat /tmp/body.md |& time gh pr create --body-file - <<< text",
        "echo x | { gh pr create --body-file -; }",
        "{ gh pr create --body-file -; } < /tmp/body.md",
        "{ gh pr create --body-file -; } <<'EOF'\ntext\nEOF",
        "{ gh pr create --body-file - <&3; } 3< /tmp/body.md <<'EOF'\ntext\nEOF",
        "{ gh pr create --body-file - <<< text <&3; } 3< /tmp/body.md",
        "{ gh pr create --body-file - <<< text 0>&3; } 3<> /tmp/body.md",
        f"{{ gh pr create --body-file - <&3; }} 3< /tmp/body.md < {OWN}/body.md",
        *(
            f"gh pr create --body-file - {redirects}"
            for redirects in (
                f"3< {OWN}/body.md <&3",
                "<<< text 3< /tmp/body.md <&3",
                "3< /tmp/body.md <&3 <<< text",
                "3<<< text 3<&4 <&3",
                "<<< text 00< /tmp/body.md",
                "<<< text 00<&3",
                "<<< text 0>&3",
                "< <(cat /tmp/body.md)",
                f"{{fd}}< {OWN}/body.md",
            )
        ),
        "{ coproc gh pr create --body-file -; } <<'EOF'\ntext\nEOF",
        f"sudo -R /srv gh pr create -F {OWN}/body.md",
        "sudo -p prompt --user agent gh pr create -F /tmp/body.md",
        "sudo -nu agent bash -c 'gh pr create -F /tmp/body.md'",
        "doas -a style gh pr create -F /tmp/body.md",
        "xargs -I G gh G create -F /tmp/body.md",
        "xargs -I A gh pr A 7 -F /tmp/body.md",
        "find . -exec gh pr create --title + --body-file /tmp/body.md \\;",
        f"find . -exec gh pr create -F /tmp/x \\; -exec gh pr create -F {OWN}/body.md \\;",
        "bash -c 'gh pr create -F /tmp/body.md' gh",
        r"env -S 'gh\_pr\_create\_-F\_/tmp/body.md'",
        "env -S 'gh pr create' -F /tmp/body.md",
        "env -S '-u UNUSED -S \"gh pr create\"' -F /tmp/body.md",
        "env bash -c 'cd /tmp; gh pr create -F body.md'",
        f"env -C /tmp -S 'gh pr create --body-file {OWN}/body.md'",
        "gh pr edit $N --title x",
        'gh pr edit "$N" --title x',
        "gh pr edit 7 --title $T",
        "gh api $URL",
        "gh api repos/acme/app/pulls/$N",
        'gh api repos/acme/app/pulls -F "page=$P"',
        "gh pr$X create -F /tmp/body.md",
        "gh pr cre$X -F /tmp/body.md",
        'gh pr create --body-"$X" /tmp/body.md',
        'gh pr create -d"$X"',
        "gh pr create $ARGS",
        "gh pr $ARGS",
        "gh $ARGS",
        'gh api repos/acme/app/pulls/7 -F "body=$F"',
        "gh api repos/acme/app/pulls/7 --input $F",
        "echo /tmp/body.md | xargs gh pr create -F",
        "find /tmp -name body.md -exec gh pr create -F {} \\;",
        "bash <<'E'\ngh pr create -F /tmp/body.md\nE",
        "D=/tmp env -S 'gh pr create --body-file ${D}/body.md'",
        "D=/tmp /usr/bin/env -iS'gh pr create --body-file ${D}/body.md'",
        "env --split-string='gh pr create --body-file ${HOME}/body.md'",
        "env -S 'gh pr create ${OPTION} /tmp/body.md'",
        "env -S '${PROGRAM} pr create -F /tmp/body.md'",
        "env -S 'sh -c \"gh pr create --body-file - < ${D}/body.md\"'",
    ],
)
def test_refuses_a_file_it_cannot_be_sure_about(fire, command):
    refused = fire(command, HELD="/tmp/body.md")
    assert "cannot be sure" in refused
    assert f"{OWN}/body.md" in refused  # It says what to write instead.


@pytest.mark.parametrize(
    "command",
    [
        'gh pr view "$N" --json body',
        'gh pr comment 7 --body "$B"',
        'gh pr edit 7 --add-label "$L"',
        'gh api -X PATCH "repos/acme/app/pulls/$N" -f "title=$T"',
        "gh api repos/acme/app/pulls -F page=2",
        'gh pr create -F "${TMPDIR:-/tmp}/kory-session-abc-123/body.md"',
        "ls | xargs gh pr view",
        "bash -c 'gh pr view 7'",
        "env -S 'gh pr view ${N}'",
        '"$PYTHON" "$D/api.py" -F x',
        "cd notes && gh pr create --fill",
        f"timeout 60 gh pr edit 7 --body-file {OWN}/body.md",
        f"cd /tmp && gh pr edit 7 --body-file {OWN}/body.md",
        "ls | xargs -I{} gh pr view {} --json body",
        "sudo gh pr create --fill",
        "sudo bash -c 'gh pr comment 7 --body \"use -F x\"'",
        "find . -name x -exec gh run view {} \\;",
        "git commit -m 'Use gh pr create --body-file /tmp/body.md'",
    ],
)
def test_leaves_a_command_that_sends_no_unclear_file(fire, command):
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
    assert "cannot be sure" in fire(own)


def test_a_call_without_a_session_id_is_told_to_make_a_new_file(fire):
    assert "mktemp" in fire("gh pr create --body-file /tmp/body.md", session="")


def test_escaped_gh_and_wrapped_gh_still_check_the_file(fire):
    for command in (
        r"\g\h p\r cre\ate -F /tmp/body.md",
        "env gh pr create -F /tmp/body.md",
        "time -p gh pr create -F /tmp/body.md",
        "coproc gh pr create -F /tmp/body.md",
        "nice --adjustment 5 gh pr create -F /tmp/body.md",
        "env echo gh pr create --body-file /tmp/body.md",  # Refused too: no option is read.
    ):
        assert "other agent sessions" in fire(command)


def test_quotes_preserve_a_temp_path_with_spaces(fire):
    tmp = "/tmp/agent's files"
    path = "${TMPDIR:-/tmp}/kory-session-abc-123/body.md"
    assert fire(f'gh pr create -F "{path}"', TMPDIR=tmp) is None
    assert "cannot be sure" in fire(f"gh pr create -F {path}", TMPDIR=tmp)
    assert fire('f=$(mktemp); gh pr create -F "$f"', TMPDIR=tmp) is None
    assert "cannot be sure" in fire("f=$(mktemp); gh pr create -F $f", TMPDIR=tmp)
    # The skills name this folder for a client that needs a path without quotes.
    assert fire(f"gh pr create -F {OWN}/body.md", TMPDIR=tmp) is None
    advice = fire("gh pr create -F /tmp/shared.md", TMPDIR=tmp)
    mkdir, body = (piece for piece in advice.split("`")[1::2] if piece.startswith(("mkdir", "'")))
    assert shlex.split(mkdir) == ["mkdir", "-p", f"{tmp}/kory-session-abc-123"]
    assert shlex.split(body) == [f"{tmp}/kory-session-abc-123/body.md"]


def test_checkout_exception_requires_a_worktree(fire, tmp_path):
    placeholder = tmp_path / "placeholder"
    placeholder.mkdir()
    (placeholder / ".git").touch()
    assert "other agent sessions" in fire(f"gh issue create -F {placeholder}/body.md")
    linked = tmp_path / "linked"
    git = [
        "git",
        "-C",
        str(fire.root),
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.test",
    ]
    subprocess.run([*git, "commit", "--allow-empty", "-qm", "test"], check=True)
    subprocess.run([*git, "worktree", "add", "-q", "--detach", str(linked)], check=True)
    assert fire(f"gh issue create -F {linked}/body.md") is None


def test_the_file_is_installed():
    copied = json.loads((HOOKS / "files.json").read_text())["copy"]
    assert ".agents/hooks/kory-source/body_files.py" in copied
