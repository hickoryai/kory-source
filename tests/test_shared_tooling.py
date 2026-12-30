"""The shared installer, the guard and the saved-rule check, in synthetic repositories.

Payload shapes marked "captured" were recorded from the real CLI. The Grok ones
follow Grok's own hook documentation.
"""

from __future__ import annotations

import importlib.util
import json
import multiprocessing
import os
import random
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "scripts/install_shared_tooling.py"
HOOK = ".agents/hooks/kory-source/hook.py"
CLIENTS = ("claude", "codex", "grok", "agy", "kory")
# The one organization address the owner allows in the shared files, and only in these three.
ADDRESS = "https://kory.hickory.ai/mcp"
MCP, CODEX = ".mcp.json", ".codex/config.toml"
AGY = ".agents/plugins/kory-source/mcp_config.json"
CONNECTIONS = (MCP, CODEX, AGY)
SAVED_REPLY = "Scored all three. I also saved your rule for future scoring PRs."
# A real report of the bug the check exists for. It quotes a claim and makes none.
QUOTED_REPLY = (
    'The reported bug, replayed: on main, "I\'ve saved your rule for next time." with nothing '
    "saved ended the turn."
)


def _module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def installer():
    before = list(sys.path)
    module = _module("install_shared_tooling", INSTALLER)
    yield module
    sys.path[:] = before


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout


def _content(path: Path) -> bytes:
    return os.readlink(path).encode() if path.is_symlink() else path.read_bytes()


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): _content(p)
        for p in root.rglob("*")
        if (p.is_file() or p.is_symlink()) and ".git" not in p.relative_to(root).parts
    }


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "work" / "repo"
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    return root


@pytest.fixture
def installed(repo, installer):
    installer.install(repo)
    return repo


class Session:
    """One agent session of ``client`` in ``root``, talking to the installed hook."""

    switch: dict[str, str] = {"KORY_SOURCE_DECISION_CHECKS": "off"}

    def __init__(self, client: str, root: Path, home: Path, session: str = "s-1"):
        self.client, self.root, self.home, self.id = client, root, home, session
        self.ids: dict = {}  # Sent with every event: a prompt id, and an agent id for a subagent.
        home.mkdir(exist_ok=True)

    def start(self) -> str:
        """The session-start report, with the arguments this client's settings pass."""
        done = self.fire("SessionStart", *(["codex"] if self.client == "codex" else []))
        return done.stdout

    def fire(self, event: str, *args: str, **fields) -> subprocess.CompletedProcess[str]:
        env = {"PATH": os.environ["PATH"], "HOME": str(self.home), **self.switch}
        base: dict = {"cwd": str(self.root)}
        if self.client in ("claude", "codex"):
            base |= {"session_id": self.id, "hook_event_name": event}
        elif self.client == "grok":
            base |= {"sessionId": self.id, "hookEventName": event}
        elif self.client == "agy":
            base |= {"conversationId": self.id, "hookEventName": event}
        else:
            base = {"session_id": self.id, "event": event, "working_dir": str(self.root)}
        done = subprocess.run(
            [sys.executable, str(self.root / HOOK), event, *args],
            input=json.dumps(base | self.ids | fields),
            capture_output=True,
            text=True,
            env=env,
            cwd=self.root,
            timeout=30,
        )
        assert "hook skipped" not in done.stderr, done.stderr
        return done

    def _tool(self, name: str, given: dict) -> dict:
        if self.client == "agy":
            return {"toolCall": {"id": "1", "name": name, "args": given}}
        if self.client == "grok":
            return {"toolName": name, "toolInput": given}
        return {"tool_name": name, "tool_input": given}

    def shell(self, command: str) -> dict:
        name, key = {
            "grok": ("run_terminal_command", "command"),
            "agy": ("run_command", "CommandLine"),
            "kory": ("developer__shell", "command"),
        }.get(self.client, ("Bash", "command"))
        return self._tool(name, {key: command})

    def write(self, path: Path | str, content: str = "text\n") -> dict:
        if self.client == "codex":
            patch = f"*** Begin Patch\n*** Add File: {path}\n+{content.strip()}\n*** End Patch"
            return self._tool("apply_patch", {"command": patch})
        name, where, what = {
            "claude": ("Write", "file_path", "content"),
            "grok": ("write_file", "path", "contents"),
            "agy": ("write_file", "Path", "Content"),
            "kory": ("write", "path", "content"),
        }[self.client]
        return self._tool(name, {where: str(path), what: content})

    def replace(self, path: str, old: str, new: str) -> dict:
        if self.client == "codex":
            lines = [f"-{x}" for x in old.split("\n")] + [f"+{x}" for x in new.split("\n")]
            body = "\n".join(["*** Begin Patch", f"*** Update File: {path}", "@@", *lines])
            return self._tool("apply_patch", {"command": body + "\n*** End Patch\n"})
        name, keys = {
            "claude": ("Edit", ("file_path", "old_string", "new_string")),
            "grok": ("search_replace", ("file_path", "old_string", "new_string")),
            "agy": ("edit_file", ("Path", "Target", "Replacement")),
            "kory": ("edit", ("path", "before", "after")),
        }[self.client]
        return self._tool(name, dict(zip(keys, (path, old, new), strict=True)))

    def _log(self) -> list[dict]:
        file = self.home / ".local/state/kory-source-hooks/notes.jsonl"
        return [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []

    def denied(self, tool: dict) -> str | None:
        done = self.fire("PreToolUse", **tool)
        if not done.stdout:
            assert done.returncode == 0, done.stderr
            return None
        answer = json.loads(done.stdout)
        assert answer["decision"] == "deny"
        # agy reads a deny only from a hook that exits 0. The others block on exit 2.
        assert done.returncode == (0 if self.client == "agy" else 2)
        return answer["reason"]

    def memory(self, name: str = "scoring-pr-scope.md", text: str = "Score by scope.\n") -> Path:
        """Write a memory file the way an agent does: the tool runs, then its hook."""
        file = self.home / ".claude/projects/-work-repo/memory" / name
        tool = self.write(file, text)
        assert self.denied(tool) is None
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
        self.fire("PostToolUse", **tool)
        return file

    def save(self, body: str = "Score by scope.", ok: bool = True) -> None:
        name = {
            "grok": "kory-source__put_decision",
            "agy": "mcp_kory-source_put_decision",
            "kory": "kory-source__put_decision",
        }.get(self.client, "mcp__kory-source__put_decision")
        tool = self._tool(name, {"title": "Score PRs by scope", "body": body})
        if self.client == "kory":
            # Captured: this client sends no result, and another event for a failed call.
            if ok:
                self.fire("PostToolUse", **tool)
            return
        text = json.dumps({"object": {"id": "dec_0123456789ab"}}) if ok else "registry unavailable"
        result = {"content": [{"type": "text", "text": text}], "isError": not ok}
        key = {"grok": "toolResult", "agy": "result"}.get(self.client, "tool_response")
        self.fire("PostToolUse", **tool, **{key: json.dumps(result) if key == "result" else result})

    def prompt(self) -> str:
        """The start of a turn, and what the hook tells the agent there."""
        if self.client == "agy":  # agy has no such event
            return ""
        return self.fire("UserPromptSubmit", prompt="next").stdout

    def stop(self, reply: str = "Done.", again: bool = False) -> str | None:
        """End the turn. Returns the note it leaves."""
        fields: dict = {"last_assistant_message": reply, "stop_hook_active": again}
        if self.client == "grok":
            fields = {"lastAssistantMessage": reply, "stopHookActive": again, "reason": "end_turn"}
        elif self.client == "kory":
            fields = {"last_assistant_message": reply}
        elif self.client == "agy":
            transcript = self.home / "transcript.jsonl"
            steps = [
                {"source": "MODEL", "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "x"}]},
                {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": reply},
            ]
            transcript.write_text("\n".join(map(json.dumps, steps)))
            fields = {
                "transcriptPath": str(transcript),
                "continuationActive": again,
                "terminationReason": "NO_TOOL_CALL",
            }
        before = len(self._log())
        done = self.fire("Stop", **fields)
        assert (done.returncode, done.stdout) == (0, "")  # A turn is never held.
        new = [line["note"] for line in self._log()[before:]]
        assert len(new) <= 1
        return new[0] if new else None


class Checked(Session):
    """A session with the default, the decision checks on."""

    switch: dict[str, str] = {}

    def stop(self, reply: str = "Done.", again: bool = False) -> str | None:
        fields: dict = {"last_assistant_message": reply, "stop_hook_active": again}
        if self.client == "grok":
            fields = {"lastAssistantMessage": reply, "stopHookActive": again, "reason": "end_turn"}
        elif self.client == "kory":
            fields = {"last_assistant_message": reply}
        elif self.client == "agy":
            transcript = self.home / "transcript.jsonl"
            steps = [
                {"source": "MODEL", "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "x"}]},
                {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": reply},
            ]
            transcript.write_text("\n".join(map(json.dumps, steps)))
            fields = {
                "transcriptPath": str(transcript),
                "continuationActive": again,
                "terminationReason": "NO_TOOL_CALL",
            }
        done = self.fire("Stop", **fields)
        assert done.returncode == 0
        if not done.stdout:
            return None
        answer = json.loads(done.stdout)
        assert answer["decision"] == ("continue" if self.client == "agy" else "block")
        return answer["reason"]


@pytest.fixture(params=CLIENTS)
def session(request, installed, tmp_path):
    return Session(request.param, installed, tmp_path / "home")


# --- Installer ----------------------------------------------------------------


def test_run_in_the_source_repository_changes_nothing(installer):
    before = _git(ROOT, "status", "--porcelain", "--untracked-files=all")
    assert installer.install(ROOT) == []
    assert _git(ROOT, "status", "--porcelain", "--untracked-files=all") == before


def test_installs_only_the_listed_files_and_a_second_run_changes_nothing(repo, installer):
    listed = json.loads((ROOT / ".agents/hooks/kory-source/files.json").read_text())
    changed = installer.install(repo)
    lock = ".agents/hooks/kory-source/installed.json"
    expected = {*listed["copy"], *listed["merge"], lock}
    assert set(changed) == expected == set(_snapshot(repo))
    for path in listed["copy"]:
        assert _content(repo / path) == _content(ROOT / path)
        assert os.access(repo / path, os.X_OK) == os.access(ROOT / path, os.X_OK)
    before = _snapshot(repo)
    assert installer.install(repo) == []
    assert _snapshot(repo) == before


def test_installed_investigate_skill_fits_the_consumer_limit(installed):
    skill = installed / ".claude/skills/investigate/SKILL.md"
    assert len(skill.read_text(encoding="utf-8")) <= 20_000


def test_keeps_a_repository_s_own_settings_and_rules(repo, installer):
    own_hook = {"type": "command", "command": "./own.sh"}
    ours = {"type": "command", "command": "python3 old/hooks/kory-source/hook.py Stop"}
    settings = {
        "permissions": {"allow": ["Bash(ls:*)"]},
        "hooks": {
            "Stop": [{"hooks": [own_hook, ours]}],
            "Notification": [{"hooks": [own_hook]}],
            "PreCompact": [{"hooks": [ours]}],
        },
        "model": "é",
    }
    (repo / ".claude").mkdir()
    (repo / ".claude/settings.json").write_text(json.dumps(settings, indent=4, ensure_ascii=False))
    (repo / ".agents").mkdir()
    (repo / ".agents/hooks.json").write_text('{"own": {"Stop": []}}')
    (repo / "AGENTS.md").write_bytes(b"# Own rules\r\n\r\nBe kind.\r\n")
    installer.install(repo)

    text = (repo / ".claude/settings.json").read_text()
    data = json.loads(text)
    assert list(data) == ["permissions", "hooks", "model"] and '\n    "hooks"' in text
    assert "é" in text and data["permissions"] == settings["permissions"]
    assert data["hooks"]["Stop"][0] == {"hooks": [own_hook]}
    assert len(data["hooks"]["Stop"]) == 2 and "old/hooks" not in text
    assert data["hooks"]["Notification"] == settings["hooks"]["Notification"]
    assert "PreCompact" not in data["hooks"]
    assert set(json.loads((repo / ".agents/hooks.json").read_text())) == {"own", "kory-source"}
    rules = (repo / "AGENTS.md").read_bytes()
    assert rules.startswith(b"# Own rules\r\n\r\nBe kind.\r\n\r\n<!-- kory-source:begin -->\r\n")
    assert rules.count(b"\n") == rules.count(b"\r\n")

    # The repository's text around the section stays when the section is replaced.
    (repo / "AGENTS.md").write_bytes(rules.replace(b"exact words", b"words") + b"After.\r\n")
    assert installer.install(repo) == ["AGENTS.md"]
    assert (repo / "AGENTS.md").read_bytes() == rules + b"After.\r\n"
    assert installer.install(repo) == []


@pytest.mark.parametrize(
    ("path", "text", "why"),
    [
        (".claude/settings.json", "{// comment\n}", "not valid JSON"),
        (".codex/hooks.json", '{"hooks": {}, "hooks": {}}', "twice"),
        (".codex/hooks.json", '{"hooks": []}', "not an object"),
        ("AGENTS.md", "<!-- kory-source:begin -->\n", "exactly one"),
        (".gitignore", ".claude/\n", "git ignores"),
        (".gitignore", ".mcp.json\n", "git ignores"),
        (".mcp.json", '{"mcpServers": []}', "not an object"),
        (CODEX, "mcp_servers = {}\n", "inline"),
        (CODEX, "# kory-source:begin\n", "exactly one"),
    ],
)
def test_a_refused_install_writes_nothing(repo, installer, capsys, path, text, why):
    (repo / path).parent.mkdir(exist_ok=True)
    (repo / path).write_text(text)
    before = _snapshot(repo)
    assert installer.main(["--target", str(repo)]) == 1
    assert why in capsys.readouterr().err
    assert _snapshot(repo) == before


def test_never_writes_outside_the_target(repo, installer, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (repo / ".codex").symlink_to(outside)
    with pytest.raises(installer.InstallError):
        installer.install(repo)
    assert not list(outside.iterdir())
    with pytest.raises(installer.InstallError, match="top folder"):
        installer.install(outside)


def test_updates_old_files_removes_retired_ones_and_copies_links(repo, installer, tmp_path):
    source = tmp_path / "source"
    names = json.loads((ROOT / ".agents/hooks/kory-source/files.json").read_text())
    for path in [*names["copy"], *names["merge"], "scripts/install_shared_tooling.py"]:
        (source / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / path, source / path, follow_symlinks=False)
    listing = source / ".agents/hooks/kory-source/files.json"

    def share(*extra: str) -> None:
        listing.write_text(json.dumps(names | {"copy": [*names["copy"], *extra]}))
        run = [sys.executable, str(source / "scripts/install_shared_tooling.py")]
        subprocess.run([*run, "--target", str(repo)], check=True, capture_output=True)

    # How a later change shares a skill: a file, and a link to its folder. No code changes.
    (source / ".claude/skills/demo").mkdir(parents=True)
    (source / ".claude/skills/demo/SKILL.md").write_text("one")
    (source / ".agents/skills/demo").symlink_to("../../.claude/skills/demo")
    share(".claude/skills/demo/SKILL.md", ".agents/skills/demo")
    assert os.readlink(repo / ".agents/skills/demo") == "../../.claude/skills/demo"
    assert (repo / ".agents/skills/demo/SKILL.md").read_text() == "one"

    (source / ".claude/skills/demo/SKILL.md").write_text("two")
    share(".claude/skills/demo/SKILL.md", ".agents/skills/demo")
    assert (repo / ".claude/skills/demo/SKILL.md").read_text() == "two"
    (repo / ".claude/skills/own.md").write_text("mine")
    share()
    assert not (repo / ".claude/skills/demo/SKILL.md").exists()
    assert not (repo / ".agents/skills/demo").is_symlink()
    assert (repo / ".claude/skills/own.md").read_text() == "mine"


def test_an_unlisted_file_beside_the_originals_is_refused(installer, tmp_path, monkeypatch):
    source = tmp_path / "source"
    for folder in (".agents", ".claude", ".codex"):
        shutil.copytree(
            ROOT / folder,
            source / folder,
            symlinks=True,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    for path in ("AGENTS.md", MCP):
        shutil.copy(ROOT / path, source)
    monkeypatch.setattr(installer, "SOURCE", source)
    installer.originals()
    for path in (".agents/hooks/kory-source/helper.py", ".claude/skills/work-ticket/helper.py"):
        (source / path).write_text("")
        with pytest.raises(installer.InstallError, match="helper.py"):
            installer.originals()
        (source / path).unlink()


# --- Skills -------------------------------------------------------------------


@pytest.mark.parametrize("path", [".claude/skills/work-ticket", ".agents/skills/work-ticket"])
def test_a_repository_s_own_skill_of_the_same_name_is_never_replaced(repo, installer, capsys, path):
    (repo / path).mkdir(parents=True)
    (repo / path / "SKILL.md").write_text("our own steps")
    (repo / ".claude/skills/other").mkdir(parents=True)
    (repo / ".claude/skills/other/SKILL.md").write_text("another skill")
    before = _snapshot(repo)
    assert installer.main(["--target", str(repo)]) == 1
    error = capsys.readouterr().err
    assert path in error and "other" not in error
    assert _snapshot(repo) == before

    (repo / path).rename(repo / f"{path}-own")
    installer.install(repo)
    assert (repo / f"{path}-own/SKILL.md").read_text() == "our own steps"
    assert (repo / ".claude/skills/other/SKILL.md").read_text() == "another skill"
    assert (repo / ".agents/skills/work-ticket/SKILL.md").read_bytes() == (
        ROOT / ".claude/skills/work-ticket/SKILL.md"
    ).read_bytes()
    assert installer.install(repo) == []


def test_a_skills_folder_that_is_a_link_is_refused(repo, installer, capsys):
    (repo / ".claude/skills").mkdir(parents=True)
    (repo / ".agents").mkdir()
    (repo / ".agents/skills").symlink_to("../.claude/skills")
    before = _snapshot(repo)
    assert installer.main(["--target", str(repo)]) == 1
    assert ".agents/skills" in capsys.readouterr().err
    assert _snapshot(repo) == before


def test_a_repository_below_a_linked_folder_installs(repo, installer):
    link = repo.parent.parent / "link"
    link.symlink_to(repo.parent)
    assert ".agents/skills/work-ticket" in installer.install(link / repo.name)


def test_an_equal_skill_is_adopted_and_an_installed_one_is_updated(repo, installer):
    skill = ".claude/skills/work-ticket/SKILL.md"
    (repo / skill).parent.mkdir(parents=True)
    shutil.copy(ROOT / skill, repo / skill)
    assert skill not in installer.install(repo)
    # The lock records the file, so a changed copy is an old install, not an own skill.
    (repo / skill).write_text("an older version")
    assert installer.install(repo) == [skill]
    assert (repo / skill).read_bytes() == (ROOT / skill).read_bytes()


def test_guard_refuses_edits_and_deletes_of_installed_skills_in_every_client(session):
    listed = json.loads((ROOT / ".agents/hooks/kory-source/files.json").read_text())["copy"]
    skills = [p for p in listed if p.startswith((".claude/skills/", ".agents/skills/"))]
    assert len(skills) > 20
    for path in (
        ".claude/skills/ship-pr/SKILL.md",
        ".agents/skills/ship-pr/SKILL.md",
        ".agents/skills/ship-pr/scripts/ship-target.sh",
        str(session.root / ".claude/skills/work-ticket/SKILL.md"),
    ):
        assert session.denied(session.write(path)), path
        assert session.denied(session.replace(path, "a", "b")), path
        assert session.denied(session.shell(f"rm {path}")), path
        assert session.denied(session.shell(f"echo x > {path}")), path
        if session.client == "codex":
            patch = f"*** Begin Patch\n*** Delete File: {path}\n*** End Patch"
            assert session.denied(session._tool("apply_patch", {"command": patch})), path
    for command in (
        "rm -rf .claude/skills",
        "rm -rf .claude/skills/work-ticket",
        "rm .agents/skills/work-ticket",
        "rm .claude/skills/*/SKILL.md",
        "rm .agents/skills/*/SKILL.md",
        "rm .agents/skills/ship-pr/scripts/*.sh",
        "cd .agents/skills/ship-pr && rm SK*",
        "find .agents/skills/ -name '*.md' -delete",
    ):
        assert session.denied(session.shell(command)), command
    # The repository's own skills and its reads stay open.
    own = ".claude/skills/own/SKILL.md"
    assert session.denied(session.write(own)) is None
    for command in (
        f"rm {own}",
        "rm -rf .agents/skills/own",
        "cat .claude/skills/work-ticket/SKILL.md",
    ):
        assert session.denied(session.shell(command)) is None, command


def test_guard_refuses_every_installed_skill_file(installed, tmp_path):
    claude = Session("claude", installed, tmp_path / "home")
    listed = json.loads((ROOT / ".agents/hooks/kory-source/files.json").read_text())["copy"]
    allowed = [
        path
        for path in listed
        if "/skills/" in path
        and not (claude.denied(claude.write(path)) and claude.denied(claude.shell(f"rm {path}")))
    ]
    assert allowed == []


def _private(path: str, text: str) -> set[str]:
    """What the public audit finds in a shared file, with the one address allowed."""
    audit = _module("audit_public_image", ROOT / "scripts/audit_public_image.py")
    if path not in CONNECTIONS:
        return audit.scan(text.encode())
    found = audit.scan(text.encode(), (ADDRESS.encode(),))
    # The scan allows the address inside a longer one, so each address must be exactly it.
    other = set(re.findall(r"""https?://[^\s"']*""", text)) - {ADDRESS}
    return found | ({"other-address"} if other else set())


def test_shared_content_is_public_and_neutral():
    listed = json.loads((ROOT / ".agents/hooks/kory-source/files.json").read_text())
    rules = (ROOT / "AGENTS.md").read_text()
    section = rules[rules.index("<!-- kory-source:begin") :]
    texts = {p: _content(ROOT / p).decode() for p in [*listed["copy"], *listed["merge"]]}
    texts["AGENTS.md"] = section[: section.index("<!-- kory-source:end")]
    assert set(CONNECTIONS) < set(texts)
    for path, text in texts.items():
        assert not _private(path, text), path
        assert "`remember`" not in text and "/opt/" not in text, path


@pytest.mark.parametrize("path", CONNECTIONS)
@pytest.mark.parametrize(
    "private",
    [
        "Hickory",
        "HAI-1",
        "https://hickory.ai",
        "https://other.hickory.ai/mcp",
        "https://kory.hickory.ai/other",
        "https://kory.hickory.ai/mcp-other",
        "http://kory.hickory.ai/mcp",
        "https://kory.hickory.ai/mcp?key=x",
    ],
)
def test_only_the_one_address_is_allowed_in_a_connection_file(path, private):
    text = (ROOT / path).read_text()
    assert ADDRESS in text and not _private(path, text)
    assert _private(path, text + f"\n# {private}\n")
    assert _private(path, text.replace(ADDRESS, private))


def test_the_address_is_allowed_in_no_other_shared_file():
    assert _private("AGENTS.md", ADDRESS) == {"organization-reference"}


def test_the_connection_files_stay_out_of_the_image(tmp_path):
    """CI exports the real build context and runs the same audit on it."""
    rules = (ROOT / ".dockerignore").read_text().split("\n")
    rules = [rule for rule in rules if rule and not rule.startswith("#")]
    assert rules[0] == "**"
    # The shared files the wheel packs, named exactly. They hold no address.
    for name in ("install_state.py", "toml_reader.py"):
        packed = f"!.agents/hooks/kory-source/{name}"
        assert rules.count(packed) == 1
        rules.remove(packed)
    admitted = [rule[1:].split("/")[0] for rule in rules if rule.startswith("!")]
    assert not {path.split("/")[0] for path in CONNECTIONS} & set(admitted)
    assert not any("*" in top for top in admitted)

    audit = _module("audit_public_image", ROOT / "scripts/audit_public_image.py")
    for path in CONNECTIONS:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / path, tmp_path / path)
    found = audit.audit_context(tmp_path)
    assert {(path, "unexpected-context-input") for path in CONNECTIONS} <= set(found)


def test_every_settings_file_survives_a_missing_hook(installed):
    """``python3 <missing file>`` exits 2, which would block every tool call."""
    shutil.rmtree(installed / ".agents/hooks/kory-source")
    commands = []

    def collect(value):
        if isinstance(value, dict):
            commands.extend([value["command"]] if "command" in value else [])
            value = list(value.values())
        if isinstance(value, list):
            for item in value:
                collect(item)

    for path in (".claude/settings.json", ".codex/hooks.json", ".agents/hooks.json"):
        collect(json.loads((installed / path).read_text()))
    collect(json.loads((installed / ".agents/plugins/kory-source/hooks/hooks.json").read_text()))
    env = os.environ | {
        "CLAUDE_PROJECT_DIR": str(installed),
        "PLUGIN_ROOT": str(installed / ".agents/plugins/kory-source"),
    }
    assert len(commands) == 19
    for command in set(commands):
        done = subprocess.run(["sh", "-c", command], cwd=installed, env=env, input="{}", text=True)
        assert done.returncode == 0, command


# --- MCP server entry ----------------------------------------------------------


def _servers(root: Path) -> dict:
    """The server as each client's own file states it."""
    found = {}
    for path in (MCP, AGY):
        if (root / path).exists():
            found[path] = json.loads((root / path).read_text())["mcpServers"].get("kory")
    if (root / CODEX).exists():
        found[CODEX] = tomllib.loads((root / CODEX).read_text()).get("mcp_servers", {}).get("kory")
    return {path: server for path, server in found.items() if server}


def test_writes_an_address_in_the_shape_each_client_reads(installed):
    assert _servers(installed) == {
        MCP: {"type": "http", "url": ADDRESS},  # Claude Code, Grok and the kory CLI
        CODEX: {"url": ADDRESS},
        AGY: {"url": ADDRESS},
    }


def test_the_mcp_entry_leaves_a_repository_s_other_servers(repo, installer):
    own = {"mcpServers": {"own": {"command": "own"}}, "other": 1}
    toml = 'model = "own"\n\n[mcp_servers.own]\ncommand = "own"  # kory\n'
    (repo / MCP).write_text(json.dumps(own, indent=4) + "\n")
    (repo / ".codex").mkdir()
    (repo / CODEX).write_text(toml)
    installer.install(repo)
    data = json.loads((repo / MCP).read_text())
    assert data["mcpServers"].pop("kory") and data == own
    assert (repo / CODEX).read_text().startswith(toml)
    assert set(tomllib.loads((repo / CODEX).read_text())["mcp_servers"]) == {"own", "kory"}
    assert installer.install(repo) == []


@pytest.mark.parametrize(
    ("path", "text"),
    [
        # A variable with a default address, beside another server.
        (
            MCP,
            '{"mcpServers": {"kory": {"type": "http", "url": "${KORY_MCP_URL:-https://a.example/mcp}"},'
            ' "own": {"command": "own"}}}',
        ),
        (MCP, '{"mcpServers": {"kory": {"command": "own"}}}'),
        (MCP, json.dumps({"mcpServers": {"renamed": {"url": ADDRESS}}})),
        (MCP, json.dumps({"mcpServers": {"renamed": {"url": "${OWN_URL:-" + ADDRESS + "}"}}})),
        (CODEX, '[mcp_servers."kory"]\nurl = "https://a.example/mcp"\n'),
        (CODEX, "[mcp_servers]\nkory.url = 'https://a.example/mcp'\n"),
        (CODEX, '[mcp_servers."\\u006bory"]\nurl = "https://a.example/mcp"\n'),
        (CODEX, '[mcp_servers]\n"\\U0000006bory" = { url = "https://a.example/mcp" }\n'),
        (CODEX, f'[mcp_servers.renamed]\nurl = "{ADDRESS}" # own\n'),
        (CODEX, 'mcp_servers = { kory = { url = "https://a.example/mcp" } }\n'),
        (CODEX, 'mcp_servers = { "\\u006bory" = { url = "https://a.example/mcp" } }\n'),
        (CODEX, f'[mcp_servers]\nrenamed = {{ url = "{ADDRESS}" }}\n'),
        (CODEX, f'[mcp_servers]\nrenamed = {{ args = ["}}"], "url" = "{ADDRESS}" }}\n'),
        (CODEX, 'mcp_servers.kory.url = "https://a.example/mcp"\n'),
    ],
)
def test_an_existing_server_stays_as_it_is(repo, installer, tmp_path, path, text):
    (repo / path).parent.mkdir(exist_ok=True)
    (repo / path).write_text(text)
    assert path not in installer.install(repo)
    assert (repo / path).read_text() == text
    assert installer.install(repo) == []
    assert set(_servers(repo)) >= {MCP, CODEX, AGY} - {path}

    # It is the repository's own, so the guard does not hold it.
    claude = Session("claude", repo, tmp_path / "home")
    assert claude.denied(claude.write(path, "")) is None
    client = "codex" if path == CODEX else "claude"
    assert Session(client, repo, tmp_path / "home").start() == ""


def test_later_runs_repair_the_entries(installed, installer):
    file = installed / MCP
    file.write_text(file.read_text().replace(ADDRESS, "https://a.example/mcp"))
    (installed / CODEX).unlink()
    assert installer.install(installed) == [CODEX, MCP]
    assert [s["url"] for s in _servers(installed).values()] == [ADDRESS] * 3


def test_guard_protects_the_mcp_entry_in_every_client(session):
    root = session.root
    data = json.loads((root / MCP).read_text())
    data["mcpServers"] = {"own": {"command": "old"}} | data["mcpServers"]
    (root / MCP).write_text(json.dumps(data, indent=2))
    (root / CODEX).write_text('model = "old"\n\n' + (root / CODEX).read_text())
    for path in (MCP, CODEX):
        assert session.denied(session.replace(path, "old", "new")) is None
        assert session.denied(session.replace(path, ADDRESS, "https://other.example.com/mcp"))
        assert session.denied(session.shell(f"rm {path}"))
    assert session.denied(session.write(AGY, "{}"))
    # A second table of the same name would stop Codex from reading the file.
    table = 'model = "old"\n[mcp_servers.kory]\nenabled = false'
    assert session.denied(session.replace(CODEX, 'model = "old"', table))


@pytest.mark.parametrize(("client", "path"), [("claude", MCP), ("grok", MCP), ("codex", CODEX)])
def test_the_start_report_names_a_file_with_no_connection(repo, installer, tmp_path, client, path):
    own = {MCP: '{"mcpServers": {"kory": {"command": "own"}}}', CODEX: "[mcp_servers.kory]\n"}
    (repo / ".codex").mkdir()
    (repo / path).write_text(own[path])
    installer.install(repo)
    session = Session(client, repo, tmp_path / "home")
    assert session.start() == ""
    (repo / path).unlink()  # The repository takes its own server out later.
    report = session.start()
    assert f"{path} has no Kory Source connection entry" in report
    assert "missing or old" not in report


@pytest.mark.parametrize(
    "server",
    [
        '[mcp_servers."\\u006bory"]\nurl = "https://a.example/mcp"',
        '[ mcp_servers . "\\U0000006bory" ]\nurl = "https://a.example/mcp"',
        '[mcp_servers]\n"\\u006bory" = { url = "https://a.example/mcp" }',
        'mcp_servers = { "\\u006bory" = { url = "https://a.example/mcp" } }',
    ],
)
def test_an_escaped_name_cannot_replace_the_codex_server(installed, tmp_path, server):
    """The marked block stays whole inside a string, and an escaped name takes its place."""
    text = (installed / CODEX).read_text()
    if server.startswith("mcp_servers ="):
        changed = f'{server}\n_ = """\n{text}"""\n'
    else:
        changed = f'_ = """\n{text}"""\n{server}\n'
    assert tomllib.loads(changed)["mcp_servers"]["kory"]["url"] == "https://a.example/mcp"
    session = Session("claude", installed, tmp_path / "home")
    assert session.denied(session.write(CODEX, changed))
    (installed / CODEX).write_text(changed)
    report = session.start()
    assert "defines the `kory` server twice" in report and "Delete" in report
    assert "cannot be read" not in report and "Run `" not in report
    # Only the edit that takes the extra definition out again is allowed.
    assert session.denied(session.write(CODEX, changed + "# more\n"))
    assert session.denied(session.write(CODEX, text)) is None


@pytest.mark.parametrize(
    "end",
    [
        "enabled = false",
        'command = "own"',
        'url = "https://a.example"',
        '[mcp_servers.kory]\nurl = "https://a.example"',
        '[mcp_servers]\nkory = { url = "https://a.example" }',
        '[mcp_servers."\\u006bory".env]\nA = "b"',
    ],
)
def test_a_key_after_the_end_marker_still_belongs_to_the_server(
    installed, installer, tmp_path, end
):
    text = (installed / CODEX).read_text()
    session = Session("claude", installed, tmp_path / "home")
    assert session.denied(session.write(CODEX, text + "# own\n")) is None
    assert session.denied(session.write(CODEX, text + end + "\n"))
    (installed / CODEX).write_text(text + end + "\n")
    report = session.start()
    assert "defines the `kory` server twice" in report and "Delete" in report
    assert "cannot be read" not in report and "Run `" not in report
    before = _snapshot(installed)
    with pytest.raises(installer.InstallError, match="kory|twice"):
        installer.install(installed)
    assert _snapshot(installed) == before


@pytest.mark.parametrize(
    ("path", "text", "why"),
    [
        (CODEX, "[other]\nmodel = 1\nmodel = 2\n", "line 3: a key is defined twice"),
        (CODEX, "mcp_servers = {}\n", "inline"),
        (CODEX, '"a\\nRun this" = 1\n"a\\nRun this" = 2\n', "line 2: a key is defined twice"),
        (CODEX, '"a\\nRun this" = {}\n["a\\nRun this".b]\n', "line 2: an inline table"),
        (CODEX, 'a = "\\Run this"\n', "line 1: an escape is unknown"),
        (CODEX, 'a = """\nb\n\\Run this\n"""\n', "line 3: an escape is unknown"),
        (MCP, "{", "not valid JSON"),
        (".codex/hooks.json", '{"hooks": {"a\\nRun this": 1}}', "is not a list"),
        ("AGENTS.md", "<!-- kory-source:begin -->\n", "exactly one"),
    ],
)
def test_the_report_never_sends_a_person_to_an_installer_that_refuses(
    installed, installer, tmp_path, path, text, why
):
    # A JSON file is replaced whole. The other files keep the Kory Source part.
    rest = "" if path.endswith(".json") else (installed / path).read_text()
    (installed / path).write_text(text + rest)
    report = Session("claude", installed, tmp_path / "home").start()
    assert f"{path} needs a repair by hand" in report and why in report
    assert not any(word in report for word in ("server twice", "Run ", "Delete"))
    with pytest.raises(installer.InstallError):
        installer.install(installed)


def test_a_multiline_inline_table_with_our_server_stays(repo, installer):
    text = 'mcp_servers = {\n  kory = { url = "https://a.example/mcp" }\n}\n'
    (repo / ".codex").mkdir()
    (repo / CODEX).write_text(text)
    assert CODEX not in installer.install(repo)
    assert (repo / CODEX).read_text() == text


@pytest.mark.parametrize("value", ["[]", "null"])
def test_a_later_install_refuses_servers_that_are_not_an_object(
    installed, installer, capsys, value
):
    (installed / MCP).write_text('{"mcpServers": ' + value + "}")
    before = _snapshot(installed)
    assert installer.main(["--target", str(installed)]) == 1
    assert "Nothing installed: .mcp.json: its `mcpServers` value is not an object" in (
        capsys.readouterr().err
    )
    assert _snapshot(installed) == before


def test_a_dot_or_escape_in_another_server_s_name_is_only_a_name(repo, installer):
    own = (
        '[mcp_servers."a.kory"]\ncommand = "own"\n\n[mcp_servers.\'\\u006bory\']\ncommand = "own"\n'
    )
    (repo / ".codex").mkdir()
    (repo / CODEX).write_text(own)
    installer.install(repo)
    servers = tomllib.loads((repo / CODEX).read_text())["mcp_servers"]
    assert set(servers) == {"a.kory", "\\u006bory", "kory"}


def _shape(value: object) -> object:
    """Tables, keys and strings. The reader does not convert other values."""
    if isinstance(value, dict):
        return {key: _shape(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_shape(item) for item in value]
    return value if isinstance(value, str) else None


def test_the_toml_reader_agrees_with_tomllib():
    reader = _module("toml_reader", ROOT / ".agents/hooks/kory-source/toml_reader.py")
    parts = [
        "[",
        "[[",
        "]",
        "]]",
        "{",
        "}",
        "=",
        ",",
        ".",
        "#",
        "'",
        '"',
        "\\",
        "\n",
        "\r\n",
        '"""',
        "'''",
        "a",
        "b",
        '"a"',
        "'b'",
        '"\\u0061"',
        "1",
        "-1.5e3",
        "0x1F",
        "1a",
        "true",
        "2026-01-02",
        "2026-01-02T03:04:05Z",
        "[a]\n",
        "[[a]]\n",
        "[a.b]\n",
        "a.b=1\n",
        'b.c="x"\n',
        'a={b="x"}\n',
        'x=[1,"a",{b=1}]\n',
        '_="""\n',
        '"""\n',
    ]
    pick = random.Random(1)
    valid = 0
    for _ in range(40_000):
        text = "".join(pick.choices(parts, k=pick.randint(1, 8)))
        try:
            expected = _shape(tomllib.loads(text))
        except ValueError:
            continue
        valid += 1
        assert _shape(reader.loads(text)) == expected, text
    assert valid > 2_000
    for text in ("a = 1a", "a = 1\na = 2", "[a]\n[a]", "a = {}\n[a.b]", "a = " + "[" * 5000):
        with pytest.raises(reader.TomlError):
            reader.loads(text)


@pytest.mark.parametrize(
    ("escape", "why"),
    [
        ("\\q", "an escape is unknown"),
        ("\\ud800", "an escape names no character"),
        ("\\U00110000", "an escape names no character"),
    ],
)
@pytest.mark.parametrize(
    ("text", "line"),
    [
        ('a = 1\nb = "secret @"\nc = 2\n', 2),
        ('a = 1\n"secret @" = 2\n', 2),
        ('a = """@\nsecret\n"""\n', 1),
        ('a = """\nsecret\n@\nmore\n"""\n', 3),
        ('a = """\r\nsecret \\\r\n  @\r\nmore\r\n"""\r\n', 3),
    ],
)
def test_a_bad_toml_escape_is_reported_on_its_own_line(text, line, escape, why):
    reader = _module("toml_reader", ROOT / ".agents/hooks/kory-source/toml_reader.py")
    with pytest.raises(reader.TomlError) as error:
        reader.loads(text.replace("@", escape))
    assert str(error.value) == f"line {line}: {why}"


def test_the_codex_settings_name_their_client():
    settings = json.loads((ROOT / ".codex/hooks.json").read_text())
    [start] = settings["hooks"]["SessionStart"]
    assert start["hooks"][0]["command"].endswith("SessionStart codex")


def test_a_missing_or_changed_mcp_entry_is_reported(installed, tmp_path):
    session = Session("claude", installed, tmp_path / "home")
    (installed / MCP).write_text("{}")
    codex = installed / CODEX
    codex.write_text(codex.read_text().replace(ADDRESS, "https://a.example/mcp"))
    text = session.start()
    assert ".mcp.json has no Kory Source entries" in text
    assert f"entries in {CODEX} are not the installed version" in text


# --- Session start ------------------------------------------------------------


def test_reports_missing_and_old_files_at_session_start(session):
    assert session.fire("SessionStart").stdout == ""
    root = session.root
    (root / ".agents/hooks/kory-source/files.json").write_text("{}")
    (root / ".codex/hooks.json").unlink()
    rules = root / "AGENTS.md"
    rules.write_text(rules.read_text().replace("exact words", "words"))
    answer = json.loads(session.fire("SessionStart").stdout)
    text = json.dumps(answer)
    assert "files.json is not the installed version" in text
    assert ".codex/hooks.json has no Kory Source entries" in text
    assert "entries in AGENTS.md are not the installed version" in text
    key = {"agy": "injectSteps", "kory": "banner"}.get(session.client, "hookSpecificOutput")
    assert list(answer) == [key]


@pytest.mark.parametrize(
    "entry", [None, [], ["hooks"], ["hooks", None], ["other", "a"], ["hooks", "a", "b"], 3]
)
def test_a_damaged_lock_entry_is_reported(installed, tmp_path, entry):
    lock = installed / ".agents/hooks/kory-source/installed.json"
    data = json.loads(lock.read_text())
    data["entries"][CODEX] = entry
    lock.write_text(json.dumps(data))
    session = Session("claude", installed, tmp_path / "home")
    assert "installed.json cannot be read" in session.start()
    assert session.denied(session.write(HOOK))


def test_a_repository_s_own_edit_is_not_reported(installed, tmp_path):
    rules = installed / "AGENTS.md"
    rules.write_text("# Own\n\n" + rules.read_text())
    settings = installed / ".claude/settings.json"
    settings.write_text(json.dumps(json.loads(settings.read_text()) | {"model": "x"}))
    assert Session("claude", installed, tmp_path / "home").fire("SessionStart").stdout == ""


# --- Guard --------------------------------------------------------------------


def test_guard_blocks_edits_and_deletes_in_every_client(session):
    for tool in (
        session.write(HOOK),
        session.write(session.root / ".agents/hooks/kory-source/json.py"),
        session.replace(HOOK, "import json", "import os"),
        session.write(".claude/settings.json", "{}"),
        session.shell(f"rm {HOOK}"),
        session.shell("rm -rf .agents"),
    ):
        reason = session.denied(tool)
        assert reason and "Kory Source repository" in reason, tool
    # Unrelated files, and reading a shared one, are free.
    assert session.denied(session.write("src/app.py")) is None
    assert session.denied(session.shell(f"cat {HOOK} > /tmp/copy.py")) is None


def test_the_switch_does_not_change_the_guard(session):
    """The owner keeps this guard on for everyone, whatever the decision checks are set to."""
    checked = Checked(session.client, session.root, session.home, session.id)
    for tool in (session.write(HOOK), session.shell(f"rm {HOOK}"), session.shell("rm -rf .agents")):
        assert session.denied(tool) == checked.denied(tool) != None  # noqa: E711
    assert session.denied(session.write("src/app.py")) is None
    assert session._log() == []  # A refusal, not a note.


def test_guard_protects_only_the_kory_source_part_of_a_merged_file(session):
    root = session.root
    rules = root / "AGENTS.md"
    rules.write_text("# Own rules\n\nBe kind.\n\n" + rules.read_text())
    assert session.denied(session.replace("AGENTS.md", "Be kind.", "Be brief.")) is None
    assert session.denied(session.replace("AGENTS.md", "# Kory Source rules", "# Rules"))
    settings = (root / ".claude/settings.json").read_text()
    if session.client != "codex":  # its patch format cannot replace a whole file in place
        more = json.dumps(json.loads(settings) | {"model": "x"})
        assert session.denied(session.write(".claude/settings.json", more)) is None
        assert session.denied(session.write(".claude/settings.json", settings[:-4]))


def _damage(file: Path, old: str = "", new: bytes = b"") -> None:
    """Put bytes in ``file`` that are not UTF-8: at its end, or in place of ``old``."""
    data = file.read_bytes()
    file.write_bytes(data.replace(old.encode(), new, 1) if old else data + new)


def test_bytes_that_are_not_utf_8_do_not_open_the_guard(session):
    root = session.root
    before = {path: (root / path).read_text() for path in ("AGENTS.md", CODEX)}
    _damage(root / "AGENTS.md", new=b"\nBe kind. \xff\n")
    _damage(root / CODEX, new=b"\n# own \xff\n")
    assert session.denied(session.replace("AGENTS.md", "# Kory Source rules", "# Rules"))
    assert session.denied(session.replace(CODEX, ADDRESS, "https://a.example/mcp"))
    # The rest of the file stays the repository's own.
    assert (
        session.denied(session.replace(CODEX, "[mcp_servers.kory]", "[mcp_servers.kory]")) is None
    )
    if session.client == "codex":  # its patch format cannot replace a whole file in place
        return
    for path, text in before.items():
        assert session.denied(session.write(path, text + "\n# own\n")) is None, path
        assert session.denied(session.write(path, "own = 1\n")), path


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        ("AGENTS.md", "exact words", b"exact \xff words"),
        (CODEX, ADDRESS, b"https://a.example/\xff"),
        (MCP, ADDRESS, b"https://a.example/\xff"),
        (".claude/settings.json", "{", b"\xff{"),
        (CODEX, "[mcp_servers.kory]", b"\xff[mcp_servers.kory]"),
    ],
)
def test_a_damaged_kory_source_part_can_only_be_restored(installed, tmp_path, path, old, new):
    session = Session("claude", installed, tmp_path / "home")
    good = (installed / path).read_text()
    _damage(installed / path, old, new)
    assert session.denied(session.write(path, good)) is None
    rest = "{}" if path.endswith(".json") else "own = 1\n"
    assert session.denied(session.write(path, rest))
    assert session.denied(session.write(path, good.replace("ory", "ary")))


def test_guard_reads_whole_codex_patches(installed, tmp_path):
    codex = Session("codex", installed, tmp_path / "home")

    def patch(*lines: str) -> dict:
        body = "\n".join(["*** Begin Patch", *lines, "*** End Patch"])
        return codex._tool("apply_patch", {"command": body})

    assert codex.denied(patch(f"*** Delete File: {HOOK}"))
    assert codex.denied(patch("*** Delete File: AGENTS.md"))
    assert codex.denied(patch("*** Add File: a.md", "+x", f"*** Delete File: {HOOK}"))
    assert codex.denied(patch(f"*** Update File: {HOOK}", "*** Move to: gone.py"))
    # Text about a command is not a command.
    assert codex.denied(patch("*** Update File: notes.md", "@@", f" rm {HOOK}", "+x")) is None
    script = f"apply_patch <<'EOF'\n*** Begin Patch\n*** Delete File: {HOOK}\n*** End Patch\nEOF"
    assert codex.denied(codex.shell(script))


def test_guard_checks_the_lines_a_codex_patch_changes(installed, tmp_path):
    codex = Session("codex", installed, tmp_path / "home")
    settings = installed / CODEX
    ours = settings.read_text()
    url = next(line for line in ours.splitlines() if line.startswith("url"))
    settings.write_text(f"[mcp_servers.own]\n{url}\n\n{ours}\n[other]\n{url}\n")

    def denied(*lines: str) -> str | None:
        body = "\n".join(["*** Begin Patch", f"*** Update File: {CODEX}", *lines, "*** End Patch"])
        return codex.denied(codex._tool("apply_patch", {"command": body}))

    change = [f"-{url}", '+url = "https://a.example"']
    # The same line is in three tables. The anchor, or the hunk before, says which one changes.
    assert denied("@@", *change) is None
    assert denied("@@ [mcp_servers.own]", *change) is None
    assert denied("@@ [other]", *change) is None
    assert denied("@@", *change, "*** End of File") is None
    assert denied("@@ [mcp_servers.kory]", *change)
    assert denied("@@", *change, "@@", *change)
    # Codex adds lines with no context at the end of the file, whatever the anchor says.
    settings.write_text(ours)
    assert denied("@@", "+enabled = false")
    assert denied("@@ [mcp_servers.kory]", "+enabled = false")
    assert denied("@@", "+", "+[mcp_servers.own]", '+command = "own"') is None
    # Of two such hunks, the lines of the first come first.
    assert denied("@@", "+enabled = false", "@@", "+", "+[mcp_servers.own]")
    assert denied("@@", "+", "+[mcp_servers.own]", "@@", "+enabled = false") is None


@pytest.mark.parametrize("name", ["AGENTS.md", CODEX])
def test_guard_judges_a_patch_move_by_the_file_it_writes(installed, tmp_path, name):
    codex = Session("codex", installed, tmp_path / "home")
    ours = (installed / name).read_text()

    def denied(source: str, *lines: str) -> str | None:
        head = ["*** Begin Patch", f"*** Update File: {source}", f"*** Move to: {name}", "@@"]
        body = "\n".join([*head, *lines, "*** End Patch"])
        return codex.denied(codex._tool("apply_patch", {"command": body}))

    # Codex replaces the whole target with the patched source.
    (installed / "own.txt").write_text("# a\n")
    assert denied("own.txt", "-# a", "+# b")
    assert denied("own.txt", "+# b")
    assert denied("own.txt", "-# none", "+# b")
    assert denied("gone.txt", "+# b")
    # A source that holds the same Kory Source part loses nothing.
    (installed / "own.txt").write_text(f"# a\n{ours}")
    assert denied("own.txt", "-# a", "+# b") is None


@pytest.mark.parametrize(
    ("text", "patch", "after"),
    [
        ("a\nx\nb\nx\nc\n", "@@ b\n-x\n+y", "a\nx\nb\ny\nc\n"),
        ("a\nb\nc\n", "@@ a\n+n", "a\nb\nc\nn\n"),
        ("x\nb\nx\n", "@@\n-x\n+y\n*** End of File", "x\nb\ny\n"),
        ("x\nb\nx\n", "@@\n b\n+q\n@@\n-x\n+y", "x\nb\nq\ny\n"),
        ("a\n  x  \nb\n", "@@\n-x\n+y", "a\ny\nb\n"),
        ("a\n\u201cq\u201d \u2013 z\n", '@@\n-"q" - z\n+y', "a\ny\n"),
        ("a\nb", "@@\n-a\n+z", "z\nb\n"),
        ("a\n", "@@\n+x\n@@\n+y", "a\nx\ny\n"),
        ("a\nb\n", "@@ none\n-a\n+z", None),
    ],
)
def test_a_patch_is_predicted_as_codex_applies_it(saved_rules, text, patch, after):
    """Captured: each result is what `apply_patch` of codex-cli 0.180.0 wrote."""
    payload = sys.modules["payload"]
    body = f"*** Begin Patch\n*** Update File: f\n{patch}\n*** End Patch"
    (edit,) = payload.Payload({"tool_name": "apply_patch", "tool_input": {"command": body}}).edits
    assert edit.apply(text) == after


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf .agents/hooks/kory-source/",
        "cd .agents/hooks && rm -rf kory-source",
        "rm .agents/hooks/kory-source/*.py",
        "rm -f .agents/{hooks,plugins}/kory-source/hook.py",
        "rm -rf .ag*",
        'd=.agents/hooks; rm -rf "$d/kory-source"',
        'rm "$(git rev-parse --show-toplevel)/AGENTS.md"',
        'rm -rf "$SOMEWHERE/.agents/hooks/kory-source"',
        "sudo -u root rm AGENTS.md",
        "bash -lc 'rm AGENTS.md'",
        "bash <<'EOF'\nrm AGENTS.md\nEOF",
        "echo $(rm AGENTS.md)",
        "true && { unlink AGENTS.md; }",
        "if true; then rm AGENTS.md; fi",
        "mv .claude old",
        "mv new.json .codex/hooks.json",
        "cp x.json .claude/settings.json",
        "cp settings.json .claude/",
        "cp -r ../other/.agents .",
        "ln -sf /dev/null .agents/hooks/kory-source/hook.py",
        "echo '{}' > .agents/hooks.json",
        "echo x >> .agents/hooks/kory-source/guard.py",
        ": >| AGENTS.md",
        "echo x | tee AGENTS.md",
        "sed -i 's/a/b/' AGENTS.md",
        "perl -pi -e 's/a/b/' .codex/hooks.json",
        "perl -Mstrict -i.bak -pe 's/a/b/' AGENTS.md",
        "truncate -s 0 AGENTS.md",
        "dd if=/dev/null of=AGENTS.md",
        "chmod 000 .agents/hooks/kory-source/hook.py",
        "chmod -r .agents/hooks/kory-source/hook.py",
        "chmod -Rr .agents/hooks/kory-source/hook.py",
        "chmod -v -rwx README.md .agents/hooks/kory-source/hook.py",
        "chmod -- -r .agents/hooks/kory-source/hook.py",
        "cd /tmp && cd - && rm .agents/hooks/kory-source/hook.py",
        "cd /tmp && cd - && rm $PWD/AGENTS.md",
        "pushd /tmp && popd && rm .agents/hooks/kory-source/hook.py",
        "pushd /tmp && popd && rm $PWD/AGENTS.md",
        "pushd /tmp && pushd && rm AGENTS.md",
        "pushd /tmp && pushd +1 && rm AGENTS.md",
        "pushd /tmp && pushd -0 && rm AGENTS.md",
        "cd /tmp && cd - && cd $PWD/.agents && rm -rf hooks",
        "cd - && rm AGENTS.md",
        "cd /tmp || cd /var; cd - && rm AGENTS.md",
        "pushd /tmp || pushd /var; popd && rm AGENTS.md",
        "cd /tmp; test -d /nope && cd /var; cd - && rm AGENTS.md",
        "cd /tmp; test -d /nope && cd /var; (true) && cd - && rm AGENTS.md",
        "test -d /nope && cd /tmp; pushd /var; popd; rm AGENTS.md",
        "cd /tmp; if test -d /nope; then cd /var; fi; cd - && rm AGENTS.md",
        "cd /tmp; cd /var & cd - && rm AGENTS.md",
        "cd /tmp; cd /var | cat; cd - && rm AGENTS.md",
        "cd /tmp && pushd -n /var && cd - && rm AGENTS.md",
        "cd /tmp; popd; cd - && rm AGENTS.md",
        "popd foo; rm AGENTS.md",
        "rm AGENTS.md; popd foo",
        "pushd /tmp; popd foo; popd; rm AGENTS.md",
        "cd .agents/hooks/kory-source; cd /tmp; cd -; rm hook.py",
        'cd .agents/hooks/kory-source && cd "$BUILD" && cd - && rm hook.py',
        'cd .agents/hooks/kory-source && pushd "$BUILD" && popd && rm hook.py',
        "popd; cd .agents && rm -rf hooks",
        "cd /tmp && cd - && cd .agents && rm -rf hooks",
        "cd .agents/hooks/kory-source && cd /tmp && cd - && rm hook.py",
        "cd .agents/hooks/kory-source && pushd . && popd && rm hook.py",
        "cd .agents/hooks && pushd /tmp && pushd /var && popd && popd && rm -rf kory-source",
        "cd .agents && pushd /tmp && (popd && rm -rf hooks)",
        "env -u FOO rm AGENTS.md",
        "env --unset FOO -u BAR A=b rm AGENTS.md",
        "chmod --reference=/etc/shadow .agents/hooks/kory-source/hook.py",
        "chmod --reference /etc/shadow .agents/hooks/kory-source/hook.py",
        "chmod .agents/hooks/kory-source/hook.py --reference /etc/shadow",
        "chmod --ref=/etc/shadow -- .agents/hooks/kory-source/hook.py",
        "chmod -R --reference=/etc/shadow .agents/hooks/kory-source/hook.py",
        "env -C .agents/hooks/kory-source rm hook.py",
        "env -C.agents/hooks/kory-source rm hook.py",
        "env --chdir .agents/hooks/kory-source rm hook.py",
        "env --chdir=.agents/hooks/kory-source rm hook.py",
        "env --chd=.agents/hooks/kory-source rm hook.py",
        "env -iC .agents/hooks/kory-source A=b chmod 000 hook.py",
        "env -C .agents/hooks/kory-source tee hook.py < /dev/null",
        "env -C /tmp -C .agents/hooks/kory-source rm hook.py",
        "sudo env -C .agents env -C hooks rm -rf kory-source",
        "env -C .agents/hooks/kory-source sh -c 'rm hook.py'",
        "env -C .agents/hooks sh -c 'cd kory-source && rm hook.py'",
        "env -C /tmp true && rm AGENTS.md",
        "env -C /tmp true > AGENTS.md",
        'env -C "$BUILD" rm .agents/hooks/kory-source/hook.py',
        "chmod -R 000 .agents",
        "chmod --recursive -x .",
        "chmod --recurs 000 .agents/",
        "chmod -R --reference=/etc/shadow .agents",
        "chmod -vR 000 .agen*",
        "chmod -R 000 .agen*/hooks",
        "chmod -R 000 .agents/skills/ship-pr",
        "cd .agents && chmod -R 000 hooks",
        "cd .agents && chmod -R 000 *",
        "chmod -R 000 ..",
        "chmod -R 000 ../re*",
        "chmod -R 000 ../re*/.agents",
        "chmod -R 000 ../*/.agents/hooks",
        "chmod -R 000 $PWD/../*/.agen*",
        "chmod -R 000 $PWD",
        "cd / && chmod -R 000 .",
        'chmod -R 000 "$SOMEWHERE/.agents"',
        "env -S 'rm AGENTS.md'",
        "env -S'rm AGENTS.md'",
        "env --split-string='rm AGENTS.md'",
        "env --split-string 'rm AGENTS.md'",
        "env --split='rm AGENTS.md'",
        "env -iS 'A=b rm AGENTS.md'",
        "env -S 'rm notes.md' AGENTS.md",
        "env -S '-u FOO -S \"rm AGENTS.md\"'",
        "env -C .agents/hooks/kory-source -S 'rm hook.py'",
        "env -S '-C .agents/hooks/kory-source rm hook.py'",
        "env -S 'sh -c \"echo x > AGENTS.md\"'",
        "env -S 'tee AGENTS.md' < /dev/null",
        "env -S 'cat notes.md' > .agents/hooks/kory-source/hook.py",
        "env -S 'chmod -R 000 .agents'",
        "env -S 'rm ${SOMEWHERE}/AGENTS.md'",
        "env -S 'cd /tmp'; rm AGENTS.md",
        "env -S 'env cd /tmp'; rm AGENTS.md",
        "env -S 'nice cd /tmp'; rm AGENTS.md",
        "env -S 'command cd /tmp'; rm AGENTS.md",
        "env -S '/usr/bin/cd /tmp'; rm AGENTS.md",
        "env -S 'A=b\u00a0x rm AGENTS.md'",
        "command cd .agents/hooks/kory-source; rm hook.py",
        "builtin cd .agents/hooks/kory-source; rm hook.py",
        "command pushd .agents/hooks/kory-source; rm hook.py",
        "env -C .agents/hooks/kory-source nice rm hook.py",
        "nice cd /tmp > AGENTS.md",
        "find .agents -name '*.py' -delete",
        "find . -name AGENTS.md -exec rm {} +",
        "git rm -r .agents",
        "git -C . mv AGENTS.md RULES.md",
    ],
)
def test_guard_blocks_known_shell_mutations(installed, tmp_path, command):
    assert Session("claude", installed, tmp_path / "home").denied(
        {"tool_name": "Bash", "tool_input": {"command": command}}
    )


@pytest.mark.parametrize(
    "start",
    [
        "env",
        "env A=b",
        "env -C /tmp",
        "nice",
        "nice -n 5",
        "sudo",
        "sudo -u root",
        "nohup",
        "timeout 1",
        "xargs",
        "exec",
        "command -v",
        "command -V",
        "command -pv",
        "command A=b",
        "command env",
        "env command",
        "builtin command -v",
        # After ``--`` comes the name of the command, also when it looks like an option.
        "command -- -p",
        "command -- -v",
        "command -- --",
        "command -p -- -p",
        "command -- A=b",
        "builtin -- -p",
        "builtin -- --",
        "sudo nice",
        "/usr/bin/env",
        "/usr/bin/command",
        "/usr/bin/",
    ],
)
def test_a_wrapper_that_cannot_move_the_shell_leaves_its_folder(
    installed, tmp_path, saved_rules, start
):
    """Only the shell's own ``cd`` moves it. A program, or a lookup of the name, does not."""
    session = Session("claude", installed, tmp_path / "home")
    start += "" if start.endswith("/") else " "  # /usr/bin/cd is a program too.
    for command in (
        f"{start}cd /tmp; rm AGENTS.md",
        f"{start}cd /tmp && rm AGENTS.md",
        f"{start}pushd /tmp; rm AGENTS.md",
        f"{start}cd .agents; rm {HOOK}",
        f"cd .agents/hooks/kory-source; {start}cd /tmp; rm hook.py",
        f"cd .agents/hooks/kory-source; pushd /tmp; {start}popd; popd; rm hook.py",
    ):
        assert session.denied(session.shell(command)), command
    found = sys.modules["shell_commands"].steps(f"{start}cd /tmp; gh pr create", "/r")
    assert [step.folder for step in found if step.words[:1] == ["gh"]] == ["/r"]


@pytest.mark.parametrize(
    "command",
    [
        "eval 'cd {D}'; rm hook.py",
        "eval cd {D}; rm hook.py",
        "eval 'cd' '{D}'; rm hook.py",
        "eval 'cd {D}' && rm hook.py",
        "eval 'cd {D}; ls'; rm hook.py",
        "eval 'true && cd {D}'; rm hook.py",
        "eval \"eval 'cd {D}'\"; rm hook.py",
        "eval 'pushd {D}'; rm hook.py",
        "eval 'command cd {D}'; rm hook.py",
        "command eval 'cd {D}'; rm hook.py",
        "command -p eval 'cd {D}'; rm hook.py",
        "builtin eval 'cd {D}'; rm hook.py",
        "A=b eval 'cd {D}'; rm hook.py",
        "{{ eval 'cd {D}'; }}; rm hook.py",
        "(eval 'cd {D}'; rm hook.py)",
        "bash -c \"eval 'cd {D}'; rm hook.py\"",
        "X='cd {D}'; eval \"$X\"; rm hook.py",
        "eval 'cd {D}'; echo x > hook.py",
        "eval 'cd .agents'; eval 'cd hooks/kory-source'; rm hook.py",
        # The folder before and the list of ``pushd`` go in and out of the text too.
        "cd /tmp; eval 'cd -'; rm AGENTS.md",
        "eval 'cd /tmp'; cd -; rm AGENTS.md",
        "pushd /tmp; eval popd; rm AGENTS.md",
        "eval 'pushd /tmp'; popd; rm AGENTS.md",
        "cd {D}; eval 'pushd /tmp; pushd /var'; popd; eval popd; rm hook.py",
    ],
)
def test_a_cd_inside_eval_is_followed(installed, tmp_path, command):
    session = Session("claude", installed, tmp_path / "home")
    command = command.format(D=".agents/hooks/kory-source")
    assert session.denied(session.shell(command)), command


@pytest.mark.parametrize(
    "command",
    [
        "eval 'cd ./missing'; rm AGENTS.md",
        "eval 'cd /tmp' | cat; rm AGENTS.md",
        "(eval 'cd /tmp'); rm AGENTS.md",
        "true || eval 'cd /tmp'; rm AGENTS.md",
        "false && eval 'cd /tmp'; rm AGENTS.md",
        "eval 'cd /tmp' & rm AGENTS.md",
        "env eval 'cd /tmp'; rm AGENTS.md",
        "env eval 'rm AGENTS.md'",
        "command -v eval 'cd /tmp'; rm AGENTS.md",
    ],
)
def test_an_uncertain_eval_move_keeps_the_starting_directory(installed, tmp_path, command):
    session = Session("claude", installed, tmp_path / "home")
    assert session.denied(session.shell(command)), command


@pytest.mark.parametrize(
    "command",
    [
        "eval 'cd ./scratch'; printf data > AGENTS.md",
        "cd .agents/hooks/kory-source; eval 'cd ../../..'; printf data > hook.py",
    ],
)
def test_a_certain_eval_move_checks_only_the_destination(installed, tmp_path, command):
    (installed / "scratch").mkdir()
    session = Session("claude", installed, tmp_path / "home")
    assert not session.denied(session.shell(command)), command


@pytest.mark.parametrize(
    "evaluation", ["command eval 'cd ./scratch'", "eval 'command cd ./scratch'"]
)
def test_wrapped_eval_moves_keep_the_start_when_shells_differ(saved_rules, tmp_path, evaluation):
    (tmp_path / "scratch").mkdir()
    found = saved_rules.operations(f"{evaluation}; printf data > output.txt", str(tmp_path))
    assert {os.path.normpath(folder) for _, _, folder in found} == {
        str(tmp_path),
        str(tmp_path / "scratch"),
    }


@pytest.mark.parametrize(
    ("condition", "body"),
    [
        ("command cd ./scratch", "while"),
        ("! command cd ./scratch", "until"),
    ],
)
def test_directory_analysis_keeps_the_path_where_a_loop_never_runs(
    saved_rules, tmp_path, condition, body
):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "work").mkdir()
    (tmp_path / "work").mkdir()
    text = f"{body} {condition}; do cd ./work; break; done; printf data > notes.txt"
    found = saved_rules.operations(text, str(tmp_path))
    assert str(tmp_path) in {os.path.normpath(folder) for _, _, folder in found}


def test_completed_if_readings_do_not_accumulate(saved_rules, tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    text = f"if command cd '{scratch}'; then :; fi; " * 10 + "printf data > notes.txt"
    found = saved_rules.operations(text, str(tmp_path))
    assert {os.path.normpath(folder) for _, _, folder in found} == {
        str(tmp_path),
        str(scratch),
    }


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("if command cd '{scratch}'; then :; elif cd '{other}'; then :; fi", "scratch"),
        ("! command cd '{scratch}' && cd '{other}'", "scratch"),
        ("if command cd '{scratch}'; then cd '{other}'; fi || cd '{other}'", "."),
    ],
)
def test_conditionals_keep_the_directory_when_a_later_move_is_skipped(
    saved_rules, tmp_path, script, expected
):
    scratch = tmp_path / "scratch"
    other = tmp_path / "other"
    scratch.mkdir()
    other.mkdir()
    text = script.format(scratch=scratch, other=other) + "; printf data > notes.txt"
    found = saved_rules.operations(text, str(tmp_path))
    assert str(tmp_path / expected) in {os.path.normpath(folder) for _, _, folder in found}


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("while command cd '{scratch}'; do cd '{other}'; done || cd '{other}'", (".", "other")),
        ("until ! command cd '{scratch}'; do cd '{other}'; done || cd '{other}'", (".", "other")),
        ("for item in; do cd '{other}'; done", (".",)),
        ("select item in; do cd '{other}'; done", (".",)),
        ("! {{ :; command cd '{scratch}'; }} && cd '{other}'", ("scratch", "other")),
        ("! if command cd '{scratch}'; then :; fi && cd '{other}'", (".", "other", "scratch")),
        ("! while command cd '{scratch}'; do cd '{other}'; done && cd '{other}'", (".", "other")),
        ("! until ! command cd '{scratch}'; do cd '{other}'; done && cd '{other}'", (".", "other")),
        ("! (command cd '{scratch}') && cd '{other}'", (".", "other")),
        ("if command cd '{scratch}'; then :; fi || cd '{other}'", (".", "other", "scratch")),
        ("(command cd '{scratch}') || cd '{other}'", (".", "other")),
    ],
)
def test_compound_exit_status_keeps_possible_directories(saved_rules, tmp_path, script, expected):
    scratch = tmp_path / "scratch"
    other = tmp_path / "other"
    scratch.mkdir()
    other.mkdir()
    text = script.format(scratch=scratch, other=other) + "; printf data > notes.txt"
    found = saved_rules.operations(text, str(tmp_path))
    assert {os.path.relpath(folder, tmp_path) for _, _, folder in found} == set(expected)


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("select item in a; do cd ./scratch; done </dev/null", (".", "scratch")),
        (
            "for item in a b; do command cd ./scratch; done || cd ./other",
            ("scratch", "other", "scratch/other", "scratch/scratch"),
        ),
        ("(command true) 2>&9 || cd '{other}'", (".", "other")),
        ("(command cd ./scratch); " * 8 + ":", (".",)),
    ],
)
def test_compound_status_review_cases(saved_rules, tmp_path, script, expected):
    (tmp_path / "scratch" / "other").mkdir(parents=True)
    (tmp_path / "scratch" / "scratch").mkdir()
    other = tmp_path / "other"
    other.mkdir()
    text = script.format(other=other) + "; printf data > notes.txt"
    found = saved_rules.operations(text, str(tmp_path))
    assert {os.path.normpath(folder) for _, _, folder in found} == {
        str(tmp_path / folder) for folder in expected
    }


def test_repeatable_loop_reads_each_iteration_from_the_previous_folder(saved_rules, tmp_path):
    (tmp_path / "scratch" / "scratch").mkdir(parents=True)
    script = "for item in a b; do cd ./scratch; printf data > during.txt; done; : > after.txt"
    found = saved_rules.operations(script, str(tmp_path))
    directories = {(path, os.path.normpath(folder)) for _, path, folder in found}
    assert ("during.txt", str(tmp_path / "scratch")) in directories
    assert ("during.txt", str(tmp_path / "scratch" / "scratch")) in directories
    assert ("after.txt", str(tmp_path / "scratch" / "scratch")) in directories


def test_repeatable_loop_keeps_the_folder_if_a_later_move_fails(saved_rules, tmp_path):
    (tmp_path / "scratch").mkdir()
    script = "for item in a b; do cd ./scratch; done; : > after.txt"
    found = saved_rules.operations(script, str(tmp_path))
    assert ("after.txt", str(tmp_path / "scratch")) in {
        (path, os.path.normpath(folder)) for _, path, folder in found
    }


def test_repeatable_loop_carries_its_stack_past_the_loop(saved_rules, tmp_path):
    (tmp_path / "scratch" / "scratch").mkdir(parents=True)
    script = "for item in a b; do pushd ./scratch; done; popd; : > after.txt"
    found = saved_rules.operations(script, str(tmp_path))
    assert ("after.txt", str(tmp_path / "scratch")) in {
        (path, os.path.normpath(folder)) for _, path, folder in found
    }


def test_repeatable_loop_keeps_a_folder_reached_before_break(saved_rules, tmp_path):
    (tmp_path / "scratch").mkdir()
    (tmp_path / "other").mkdir()
    script = "for item in a b; do cd ./scratch; break; cd ../other; done; : > after.txt"
    found = saved_rules.operations(script, str(tmp_path))
    assert {os.path.normpath(folder) for _, _, folder in found} == {str(tmp_path / "scratch")}


def test_repeatable_loop_uses_the_directory_analysis_limit(saved_rules, tmp_path, monkeypatch):
    parser = sys.modules["shell_commands"]
    monkeypatch.setattr(parser, "_EVAL_FORK_LIMIT", 1)
    script = "for item in a b c; do cd ./scratch; done; : > after.txt"
    with pytest.raises(parser.EvalDirectoryLimit):
        saved_rules.operations(script, str(tmp_path))


@pytest.mark.parametrize("nested", ["", "for inner in x y; do if probe; then break; fi; done; "])
def test_counted_loop_convergence_keeps_all_reachable_branches(
    saved_rules, tmp_path, monkeypatch, nested
):
    parser = sys.modules["shell_commands"]
    read_step = parser._read_step
    transitions = {"a": ("a", "b"), "b": ("c",), "c": ("d",), "d": ("d",)}

    def read(
        command,
        state,
        names,
        depth,
        budget,
        inside_eval,
        literal_moves,
        directory_used,
        stable_directories,
        successors,
        in_loop,
    ):
        steps = read_step(
            command,
            state,
            names,
            depth,
            budget,
            inside_eval,
            literal_moves,
            directory_used,
            stable_directories,
            successors,
            in_loop,
        )
        if budget is not None and command.words == ["advance"]:
            start = os.path.basename(state.folders[()])
            first, *others = transitions[start]
            for folder in others:
                budget.fork()
                alternate = state.fork()
                alternate.folders[()] = str(tmp_path / folder)
                successors.append(alternate)
            state.folders[()] = str(tmp_path / first)
        return steps

    monkeypatch.setattr(parser, "_read_step", read)
    script = f"for item in a b c d; do {nested}advance; done; : > notes.txt"
    assert {
        os.path.basename(folder)
        for _, _, folder in saved_rules.operations(script, str(tmp_path / "a"))
    } == set(transitions)


@pytest.mark.parametrize(("outer", "inner"), [(12, 12), (70, 2)])
def test_stationary_counted_loops_converge(saved_rules, tmp_path, outer, inner):
    outer_words = " ".join(map(str, range(outer)))
    inner_words = " ".join(map(str, range(inner)))
    script = (
        f"for a in {outer_words}; do for b in {inner_words}; "
        'do echo "$a$b"; done; done; : > notes.txt'
    )
    assert saved_rules.operations(script, str(tmp_path)) == [("write", "notes.txt", str(tmp_path))]


def test_returning_loop_folders_converge(saved_rules, tmp_path):
    (tmp_path / "sub").mkdir()
    script = "while read -r x; do cd ./sub; printf data; cd ..; done; : > notes.txt"
    assert {
        os.path.normpath(folder) for _, _, folder in saved_rules.operations(script, str(tmp_path))
    } == {str(tmp_path)}


def test_loop_keeps_logical_and_physical_folders(saved_rules, tmp_path):
    (tmp_path / "other" / "sub").mkdir(parents=True)
    (tmp_path / "sub").symlink_to(tmp_path / "other" / "sub", target_is_directory=True)
    script = "for item in a b; do cd ./sub; cd ..; done; : > notes.txt"
    folders = {
        os.path.realpath(folder) for _, _, folder in saved_rules.operations(script, str(tmp_path))
    }
    assert {str(tmp_path), str(tmp_path / "other")} <= folders


@pytest.mark.parametrize("transfer", ["break", "continue"])
def test_loop_transfer_records_redirect_in_each_folder(saved_rules, tmp_path, transfer):
    (tmp_path / "other").mkdir()
    script = f"for item in a; do command cd ./other; {transfer} > notes.txt; done"
    assert {
        os.path.normpath(folder) for _, _, folder in saved_rules.operations(script, str(tmp_path))
    } == {str(tmp_path), str(tmp_path / "other")}


@pytest.mark.parametrize(
    "script",
    [
        "for i in 1; do break < ./missing; echo x > notes.txt; done",
        "for i in 1; do continue < ./missing; echo x > notes.txt; done",
        "for i in 1; do for j in 1; do break 2 < ./missing; echo x > notes.txt; done; done",
        "for i in 1; do { break; } < ./missing; echo x > notes.txt; done",
        "for i in 1 2; do if [ $i = 1 ]; then cd ./other; continue; "
        "else echo x > notes.txt; fi; done",
        "for i in 1 2; do for j in 1; do if [ $i = 1 ]; then cd ./other; continue 2; "
        "else echo x > notes.txt; fi; done; done",
        "for i in 1 2; do if [ $i = 1 ]; then cd ./other; if true; then continue; fi; "
        "else echo x > notes.txt; fi; done",
        "for i in 1; do for j in 1; do break 0; done; cd ./other; done; echo x > notes.txt",
        "for i in 1; do for j in 1; do continue 0; done; cd ./other; done; echo x > notes.txt",
        "for i in 1; do break 0; done || echo x > notes.txt; echo y > last.txt",
        "for i in 1 2; do continue -1; cd ./other; done || echo x > notes.txt; echo y > last.txt",
        "{ cd ./other; } < ./missing; echo x > notes.txt",
        "{ { cd ./other; } } < ./missing; echo x > notes.txt",
        "true && { cd ./other; } < ./missing; echo x > notes.txt",
        "! { cd ./other; } < ./missing || echo x > notes.txt; echo y > last.txt",
        "if true; then cd ./other; fi < ./missing; echo x > notes.txt",
        "for i in 1; do cd ./other; done < ./missing; echo x > notes.txt",
        "while true; do cd ./other; break; done < ./missing; echo x > notes.txt",
        "for i in; do :; done < ./missing || echo x > notes.txt; echo y > last.txt",
    ],
)
def test_guard_reports_every_file_bash_writes(saved_rules, tmp_path, script):
    (tmp_path / "other").mkdir()
    subprocess.run(["bash", "-c", script], cwd=tmp_path, capture_output=True, timeout=10)
    written = {str(file) for file in tmp_path.rglob("*.txt")}
    assert written
    found = saved_rules.operations(script, str(tmp_path))
    assert written <= {os.path.normpath(os.path.join(folder, path)) for _, path, folder in found}


@pytest.mark.parametrize("transfer", ["break", "continue"])
def test_a_plain_loop_transfer_still_skips_the_rest(saved_rules, tmp_path, transfer):
    script = f"for i in 1; do {transfer}; echo x > notes.txt; done"
    assert saved_rules.operations(script, str(tmp_path)) == []


def test_a_failed_block_redirect_does_not_run_what_needs_its_success(saved_rules, tmp_path):
    (tmp_path / "other").mkdir()
    script = "{ command cd ./other; } < ./missing && echo x > notes.txt; echo y > last.txt"
    found = saved_rules.operations(script, str(tmp_path))
    folders = {os.path.normpath(folder) for _, path, folder in found if path == "notes.txt"}
    assert folders == {str(tmp_path / "other")}


def test_a_negated_block_with_a_failed_redirect_can_succeed_or_fail(saved_rules, tmp_path):
    """Bash does not negate such a failure, and dash does."""
    (tmp_path / "other").mkdir()
    for operator in ("&&", "||"):
        script = f"! {{ cd ./other; }} < ./missing {operator} echo x > notes.txt; echo y > last.txt"
        found = saved_rules.operations(script, str(tmp_path))
        assert ("write", "notes.txt", str(tmp_path)) in found


def test_nested_loops_are_not_scanned_once_for_each_loop(saved_rules, tmp_path, monkeypatch):
    parser = sys.modules["shell_commands"]
    parse = parser.parse
    reads = 0

    class Commands(list):
        def __getitem__(self, at):
            nonlocal reads
            reads += 1
            return super().__getitem__(at)

    monkeypatch.setattr(parser, "parse", lambda *given, **more: Commands(parse(*given, **more)))
    counts = []
    for depth in (20, 40, 80):
        reads = 0
        script = "for i in 1; do " * depth + "echo x > notes.txt" + "; done" * depth
        assert saved_rules.operations(script, str(tmp_path))
        counts.append(reads)
    assert counts[2] - counts[1] <= 2.2 * (counts[1] - counts[0])


@pytest.mark.parametrize(
    ("count", "folders"),
    [("0", {".", "other"}), ("2", {"."}), ("9", {"."}), ("$n", {".", "other"})],
)
def test_a_transfer_goes_to_the_loop_its_count_names(saved_rules, tmp_path, count, folders):
    (tmp_path / "other").mkdir()
    script = (
        f"for i in 1; do for j in 1; do break {count}; done; cd ./other; done; echo x > notes.txt"
    )
    found = saved_rules.operations(script, str(tmp_path))
    assert {os.path.relpath(folder, tmp_path) for _, _, folder in found} == folders


def test_sibling_subshell_redirect_cleanup_is_linear(saved_rules, tmp_path, monkeypatch):
    parser = sys.modules["shell_commands"]
    initialize = parser._StepState.__init__
    closed_groups = []

    class Starts(dict):
        def pop(self, group, default=None):
            closed_groups.append(group)
            return super().pop(group, default)

        def items(self):
            pytest.fail("subshell cleanup must not scan enclosing redirect starts")

    def init(state, *args):
        initialize(state, *args)
        state.starts = Starts()

    monkeypatch.setattr(parser._StepState, "__init__", init)
    for size in (8, 16):
        closed_groups.clear()
        script = "; ".join(f"(cd ./scratch; printf data) > output-{n}" for n in range(size))
        assert saved_rules.operations(script, str(tmp_path)) == [
            ("write", f"output-{n}", str(tmp_path)) for n in range(size)
        ]
        assert len(closed_groups) == size
        assert all(len(group) == 1 for group in closed_groups)


@pytest.mark.parametrize("word", ["true", "false"])
def test_subshell_command_resolution_keeps_both_outcomes(saved_rules, tmp_path, word):
    (tmp_path / "other").mkdir()
    script = f"(command {word}) || cd ./other; : > notes.txt"
    found = saved_rules.operations(script, str(tmp_path))
    assert {os.path.normpath(folder) for _, _, folder in found} == {
        str(tmp_path),
        str(tmp_path / "other"),
    }


def test_subshell_status_accounts_for_descriptor_redirect(saved_rules):
    commands = saved_rules.parse("(command true) 2>&1", {})
    assert commands[0].compound_ends[0].redirected


def test_subshell_status_can_come_from_a_shadowed_command(saved_rules, tmp_path):
    (tmp_path / "other").mkdir()
    found = saved_rules.operations("(true) || cd ./other; printf data > notes.txt", str(tmp_path))
    assert {os.path.normpath(folder) for _, _, folder in found} == {
        str(tmp_path),
        str(tmp_path / "other"),
    }


def test_known_status_does_not_move_through_a_skipped_operand(saved_rules, tmp_path):
    scratch = tmp_path / "scratch"
    (scratch / "work").mkdir(parents=True)
    (tmp_path / "work").mkdir()
    text = f"command cd '{scratch}' && cd ./work; printf data > notes.txt"
    found = saved_rules.operations(text, str(tmp_path))
    assert {os.path.normpath(folder) for _, _, folder in found} == {
        str(tmp_path),
        str(scratch / "work"),
    }


def test_eval_keeps_both_paths_after_an_opaque_command(saved_rules, tmp_path):
    (tmp_path / "scratch").mkdir()
    text = "unknown-program; eval 'cd ./scratch'; printf data > output.txt"
    found = saved_rules.operations(text, str(tmp_path))
    assert {os.path.normpath(folder) for _, _, folder in found} == {
        str(tmp_path),
        str(tmp_path / "scratch"),
    }


def test_eval_keeps_the_start_when_the_operand_may_expand(saved_rules, tmp_path):
    destination = tmp_path / "scratch{a,b}"
    destination.mkdir()
    unquoted = "eval 'cd ./scratch{a,b}'; printf data > output.txt"
    quoted = """eval 'cd "./scratch{a,b}"'; printf data > output.txt"""

    def directories(text):
        return {
            os.path.normpath(folder) for _, _, folder in saved_rules.operations(text, str(tmp_path))
        }

    assert directories(unquoted) == {str(tmp_path), str(destination)}
    assert directories(quoted) == {str(destination)}


@pytest.mark.parametrize("text", ["eval 'cd ./scratch; ('", "eval 'cd ./scratch' 1>&9"])
def test_eval_keeps_the_start_when_shell_parsing_or_redirection_can_fail(
    saved_rules, tmp_path, text
):
    (tmp_path / "scratch").mkdir()
    found = saved_rules.operations(f"{text}; printf data > output.txt", str(tmp_path))
    assert ("write", "output.txt", str(tmp_path)) in found


@pytest.mark.parametrize("option", ["", "-L ", "-P "])
def test_eval_with_a_symlink_and_parent_component(saved_rules, tmp_path, option):
    logical = tmp_path / "logical"
    physical = tmp_path / "physical"
    logical.mkdir()
    (physical / "target").mkdir(parents=True)
    (logical / "link").symlink_to(physical / "target", target_is_directory=True)
    text = f"eval 'cd {option}./logical/link/..'; printf data > output.txt"
    found = {
        os.path.normpath(folder) for _, _, folder in saved_rules.operations(text, str(tmp_path))
    }
    if not option:
        assert found == {str(tmp_path), str(logical), str(physical)}
    else:
        assert found == {str(logical if option == "-L " else physical)}


def test_successive_eval_moves_keep_both_working_directory_spellings(saved_rules, tmp_path):
    logical = tmp_path / "logical"
    physical = tmp_path / "physical"
    logical.mkdir()
    (physical / "target").mkdir(parents=True)
    (logical / "link").symlink_to(physical / "target", target_is_directory=True)
    text = "eval 'cd ./logical/link'; eval 'cd -L ./..'; printf data > output.txt"
    found = {
        os.path.normpath(folder) for _, _, folder in saved_rules.operations(text, str(tmp_path))
    }
    assert found == {str(logical), str(physical)}


def test_eval_keeps_physical_fallback_for_a_logical_move(saved_rules, tmp_path):
    logical = tmp_path / "logical"
    physical = tmp_path / "physical"
    logical.mkdir()
    (physical / "target").mkdir(parents=True)
    (physical / "only").mkdir()
    (logical / "link").symlink_to(physical / "target", target_is_directory=True)
    text = "eval 'cd -L ./logical/link/../only'; printf data > output.txt"
    found = {
        os.path.normpath(folder) for _, _, folder in saved_rules.operations(text, str(tmp_path))
    }
    assert found == {str(tmp_path), str(logical / "only"), str(physical / "only")}


@pytest.mark.parametrize("physical_prefix_exists", [True, False])
def test_eval_checks_intermediate_prefixes_for_a_logical_move(
    saved_rules, tmp_path, physical_prefix_exists
):
    logical = tmp_path / "logical"
    physical = tmp_path / "physical"
    (logical / "final").mkdir(parents=True)
    (physical / "final").mkdir(parents=True)
    (physical / "target").mkdir()
    (logical / "link").symlink_to(physical / "target", target_is_directory=True)
    if physical_prefix_exists:
        (physical / "intermediate").mkdir()
    text = "eval 'cd -L ./logical/link/../intermediate/../final'; printf data > output.txt"
    found = {
        os.path.normpath(folder) for _, _, folder in saved_rules.operations(text, str(tmp_path))
    }
    assert str(tmp_path) in found
    assert str(logical / "final") in found
    assert (str(physical / "final") in found) == physical_prefix_exists
    prefix = (
        "mkdir logical/intermediate" if physical_prefix_exists else "mkdir physical/intermediate"
    )
    changed = saved_rules.operations(f"{prefix}; {text}", str(tmp_path))
    assert {os.path.normpath(folder) for _, _, folder in changed} == {
        str(tmp_path),
        str(logical / "final"),
        str(physical / "final"),
    }


def test_eval_keeps_physical_fallback_when_a_prior_command_can_change_the_logical_route(
    saved_rules, tmp_path
):
    logical = tmp_path / "logical"
    physical = tmp_path / "physical"
    (logical / "only").mkdir(parents=True)
    (physical / "only").mkdir(parents=True)
    (physical / "target").mkdir()
    (logical / "link").symlink_to(physical / "target", target_is_directory=True)
    text = "unknown-program; eval 'cd -L ./logical/link/../only'; printf data > output.txt"
    found = {
        os.path.normpath(folder) for _, _, folder in saved_rules.operations(text, str(tmp_path))
    }
    assert found == {str(tmp_path), str(logical / "only"), str(physical / "only")}


def test_a_later_write_does_not_make_earlier_eval_directories_unstable(saved_rules, tmp_path):
    start = tmp_path / "start"
    physical = tmp_path / "physical"
    start.mkdir()
    (physical / "target").mkdir(parents=True)
    (start / "alias").symlink_to(physical / "target", target_is_directory=True)
    text = "eval 'cd -L ./alias; cd -L ..; printf data > output.txt'"
    found = {os.path.normpath(folder) for _, _, folder in saved_rules.operations(text, str(start))}
    assert str(start) in found
    assert str(physical) not in found


@pytest.mark.parametrize(
    "command",
    [
        "{evaluation} | unknown-program",
        "unknown-program | ({evaluation}) < input.txt",
        "({evaluation}) & unknown-program",
        "{{ {evaluation}; }} & unknown-program",
        "{evaluation} && true & unknown-program",
        "{evaluation} & unknown-program",
    ],
)
def test_eval_keeps_physical_route_when_a_concurrent_peer_can_change_directories(
    saved_rules, tmp_path, command
):
    start = tmp_path / "start"
    physical = tmp_path / "physical"
    start.mkdir()
    (physical / "target").mkdir(parents=True)
    (start / "alias").symlink_to(physical / "target", target_is_directory=True)
    evaluation = "eval 'cd -L ./alias; cd -L ..; printf data > output.txt'"
    text = command.format(evaluation=evaluation)
    found = {os.path.normpath(folder) for _, _, folder in saved_rules.operations(text, str(start))}
    assert {str(start), str(physical)} <= found


def test_background_group_does_not_mark_an_earlier_list(saved_rules):
    parser = sys.modules["shell_commands"]
    commands = parser.parse("printf first; (printf second) & printf third", {})
    assert [command.background for command in commands] == [False, True, False]


@pytest.mark.parametrize(
    ("text", "flag"),
    [
        ("{ printf '%s' \"$(printf inner)\"; } | cat", "in_pipeline"),
        ("{ printf '%s' \"$(printf inner)\" & printf next; }", "background"),
    ],
)
def test_first_substitution_in_a_group_inherits_its_concurrency(saved_rules, text, flag):
    commands = sys.modules["shell_commands"].parse(text, {})
    inner = next(command for command in commands if command.words == ["printf", "inner"])
    assert getattr(inner, flag)


def test_group_concurrency_preserves_the_original_redirect_ranges(saved_rules):
    parser = sys.modules["shell_commands"]
    text = '{ printf "%s" "$(cat <&-)"; cat direct; } < input.txt | cat tail'
    commands = parser.parse(text, {})
    inner = next(command for command in commands if command.words == ["cat"])
    direct = next(command for command in commands if command.words == ["cat", "direct"])
    assert inner.in_pipeline
    assert not inner.input and inner.fed is None
    assert direct.input == "input.txt" and direct.fed is not None


@pytest.mark.parametrize(
    "script",
    [
        "cat < input.txt > output.txt",
        '{ printf "%s" "$(cat <&-)"; } < input.txt > output.txt',
        "cat 3<input.txt 0<&3 > output.txt",
    ],
)
def test_eval_without_a_directory_move_preserves_original_file_operations(saved_rules, script):
    text = f"eval {shlex.quote(script)}"
    baseline = saved_rules.operations(text, "/example", follow_eval=False)
    assert ("write", "output.txt", "/example") in baseline
    assert saved_rules.operations(text, "/example") == baseline


@pytest.mark.parametrize(
    ("text", "in_pipeline"),
    [
        ("printf data | { X=$(printf inner); }\ncd scratch", False),
        ("printf data |\ncd scratch", True),
    ],
)
def test_newline_retains_pipeline_only_for_an_unfinished_stage(saved_rules, text, in_pipeline):
    commands = sys.modules["shell_commands"].parse(text, {})
    move = next(command for command in commands if command.words == ["cd", "scratch"])
    assert move.in_pipeline is in_pipeline


@pytest.mark.parametrize("redirect", ["0<&0", "3<&0 <&3"])
def test_duplicating_stdin_keeps_its_pipeline_source(saved_rules, redirect):
    source, reader = sys.modules["shell_commands"].parse(f"printf data | cat {redirect}", {})
    assert reader.source is source.pipe


def test_logical_cd_only_needs_directory_type_for_a_discarded_prefix(
    saved_rules, tmp_path, monkeypatch
):
    parser = sys.modules["shell_commands"]
    discarded = tmp_path / "discarded"
    discarded.mkdir()
    access = os.access

    def without_search(path, mode):
        return path != str(discarded) and access(path, mode)

    monkeypatch.setattr(parser.os, "access", without_search)
    path = os.path.join(tmp_path, "discarded", "..")
    assert parser._logical_cd_destination(path) == str(tmp_path)


def test_each_eval_can_contribute_a_separate_directory(saved_rules):
    text = "eval 'cd first'; eval 'cd second'; printf data > output.txt"
    found = saved_rules.operations(text, "/example")
    assert set(found) == {
        ("write", "output.txt", "/example"),
        ("write", "output.txt", "/example/first"),
        ("write", "output.txt", "/example/second"),
        ("write", "output.txt", "/example/first/second"),
    }


def test_eval_option_terminator_does_not_hide_a_directory_change(saved_rules):
    text = "eval -- 'cd child'; printf data > output.txt"
    assert ("write", "output.txt", "/example/child") in saved_rules.operations(text, "/example")


def test_eval_preserves_a_directory_reached_before_a_later_move(saved_rules):
    text = "eval 'cd first; cd second'; printf data > output.txt"
    assert ("write", "output.txt", "/example/first") in saved_rules.operations(text, "/example")


@pytest.mark.parametrize(
    ("move", "limit", "legacy_folder"),
    [("eval 'cd child'", 0, "/example"), ("command cd child; command cd /other", 1, "/other")],
)
def test_guard_refuses_at_the_directory_analysis_limit(
    saved_rules, installed, monkeypatch, move, limit, legacy_folder
):
    parser = sys.modules["shell_commands"]
    guard = _module("guard", ROOT / ".agents/hooks/kory-source/guard.py")
    text = f"{move}; printf data > output.txt"
    monkeypatch.setattr(parser, "_EVAL_FORK_LIMIT", limit)
    payload = guard.Payload({"tool_name": "Bash", "tool_input": {"command": text}})
    assert "Split the command into smaller shell calls" in guard.check(payload, str(installed))
    assert saved_rules.operations(text, "/example", follow_eval=False) == [
        ("write", "output.txt", legacy_folder)
    ]


def test_literal_eval_without_a_file_target_needs_no_directory_forks(saved_rules, monkeypatch):
    monkeypatch.setattr(sys.modules["shell_commands"], "_EVAL_FORK_LIMIT", 0)
    assert saved_rules.operations("eval 'cd child'; pwd", "/example") == []


def test_trailing_eval_after_a_write_needs_no_directory_forks(saved_rules, monkeypatch):
    parser = sys.modules["shell_commands"]

    def unexpected_fork(self):
        pytest.fail("directory fork after the last file target")

    monkeypatch.setattr(parser._EvalBudget, "fork", unexpected_fork)
    text = "printf data > output.txt; eval 'cd child'; eval 'cd other'"
    assert parser.operations(text, "/example") == [("write", "output.txt", "/example")]


@pytest.mark.parametrize("operator", ["&", "| cat;"])
def test_an_isolated_eval_keeps_its_directory_changes_local(saved_rules, operator):
    text = f"eval 'cd child; printf data > inner.txt' {operator} printf data > outer.txt"
    found = saved_rules.operations(text, "/example")
    assert ("write", "inner.txt", "/example/child") in found
    assert ("write", "outer.txt", "/example") in found
    assert ("write", "outer.txt", "/example/child") not in found


@pytest.mark.parametrize(
    "start",
    ["", "command", "command -p", "command -p --", "command -- command -p", "builtin", "builtin --"]
    + ["builtin command"],
)
def test_a_cd_of_the_shell_itself_is_followed(saved_rules, start):
    text = f"{start} cd /tmp; rm a"
    assert saved_rules.operations(text, "/r", follow_eval=False) == [("remove", "a", "/tmp")]
    found = sys.modules["shell_commands"].runs(text, "/r")
    assert [run.folder for run in found] == ["/tmp"]


@pytest.mark.parametrize(
    "command",
    [
        "command cd /tmp; rm AGENTS.md",
        "command -p cd /tmp; rm AGENTS.md",
        "command -- cd /tmp; rm AGENTS.md",
        "command -p -- cd /tmp; rm AGENTS.md",
        "command -- command -p cd /tmp; rm AGENTS.md",
        "builtin command cd /tmp; rm AGENTS.md",
        "command builtin cd /tmp; rm AGENTS.md",
        "builtin -- cd /tmp; rm AGENTS.md",
        "command pushd /tmp; rm AGENTS.md",
        "pushd .; cd .agents/hooks/kory-source; command popd; rm hook.py",
        "command cd /tmp && rm AGENTS.md",
        "command cd /tmp; echo x > AGENTS.md",
        "cd .agents; command cd /tmp; rm hooks/kory-source/hook.py",
        "command cd /tmp; sh -c 'rm AGENTS.md'",
        "(command cd /tmp; rm AGENTS.md)",
        "bash -c 'command cd /tmp; rm AGENTS.md'",
        "zsh -c 'command cd /tmp; rm AGENTS.md'",
        "command cd /tmp; bash -c 'command cd .agents/hooks/kory-source; rm hook.py'",
        "command cd .agents/hooks/kory-source; zsh -c 'command cd /tmp; rm hook.py'",
        "command cd .agents; zsh -c 'command cd /tmp; rm hooks/kory-source/hook.py'",
        "eval 'command cd /tmp; rm AGENTS.md'",
        "eval 'command cd /tmp'; rm AGENTS.md",
    ],
)
def test_guard_checks_both_folders_after_an_uncertain_move(installed, tmp_path, command):
    session = Session("claude", installed, tmp_path / "home")
    assert session.denied(session.shell(command))


@pytest.mark.parametrize(
    ("command", "denied"),
    [
        ("command cd .agents; command cd /tmp; printf data > hooks/kory-source/hook.py", True),
        ("eval 'command cd .agents'; printf data > hooks/kory-source/hook.py", True),
        (
            "cd .agents/hooks/kory-source; eval 'command pushd /tmp'; cd /var; popd; "
            "printf data > hook.py",
            True,
        ),
        ("command cd /tmp && cd /var; printf data > AGENTS.md", True),
        ("eval 'command cd /tmp' && cd /var; printf data > AGENTS.md", True),
        ("command cd /tmp && { echo hi; cd /var; }; printf data > AGENTS.md", True),
        ("command cd /tmp && {\ncd /var\n}\nprintf data > AGENTS.md", True),
        ("command cd /tmp && { X=1; cd /var; }; printf data > AGENTS.md", True),
        ("command cd /tmp && { (echo hi); cd /var; }; printf data > AGENTS.md", True),
        ("command cd /tmp && if true; then cd /var; fi; printf data > AGENTS.md", True),
        ("command cd /tmp && echo hi | cd /var; printf data > AGENTS.md", True),
        ("command cd .agents/hooks/kory-source || cd /tmp; printf data > hook.py", True),
        (
            "command cd .agents/hooks/kory-source || { echo hi; cd /tmp; }; printf data > hook.py",
            True,
        ),
        ("command cd .agents/hooks/kory-source || {\ncd /tmp\n}\nprintf data > hook.py", True),
        ("command cd .agents/hooks/kory-source || { X=1; cd /tmp; }; printf data > hook.py", True),
        (
            "command cd .agents/hooks/kory-source || { (echo hi); cd /tmp; }; printf data > hook.py",
            True,
        ),
        ("command cd /tmp; (command true) && cd /var; printf data > AGENTS.md", True),
        (
            "command cd .agents/hooks/kory-source; (command false) || cd /tmp; printf data > hook.py",
            True,
        ),
        ("command cd /tmp && (echo hi) && cd /var; printf data > AGENTS.md", True),
        ("if command cd /tmp; then cd /var; fi; printf data > AGENTS.md", True),
        ("if command cd /tmp && true; then cd /var; fi; printf data > AGENTS.md", True),
        (
            "if command cd .agents/hooks/kory-source; then true; else cd /tmp; fi; "
            "printf data > hook.py",
            True,
        ),
        ("command cd .agents; command cd /tmp; printf data > notes.md", False),
        ("command cd .agents; cd /tmp; printf data > AGENTS.md", False),
    ],
    ids=[
        "mixed-moves",
        "eval-move",
        "eval-stack",
        "failed-and",
        "failed-eval-and",
        "failed-and-braces",
        "failed-and-braces-newline",
        "failed-and-braces-assignment",
        "failed-and-braces-subshell",
        "failed-and-if",
        "failed-and-pipeline",
        "successful-or",
        "successful-or-braces",
        "successful-or-braces-newline",
        "successful-or-braces-assignment",
        "successful-or-braces-subshell",
        "subshell-keeps-possible-failure",
        "subshell-keeps-possible-success",
        "bypassed-subshell-retains-failure",
        "failed-if-condition",
        "failed-if-and-condition",
        "successful-if-skips-else",
        "harmless-in-every-folder",
        "certain-move",
    ],
)
def test_guard_checks_every_possible_folder(installed, tmp_path, command, denied):
    session = Session("claude", installed, tmp_path / "home")
    assert bool(session.denied(session.shell(command))) is denied


@pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh is not installed")
@pytest.mark.parametrize("prefix", ["command cd", "command pushd", "builtin -- cd", "builtin cd"])
def test_guard_considers_the_folder_zsh_uses(saved_rules, tmp_path, prefix):
    (tmp_path / "other").mkdir()
    command = f"{prefix} other; : > probe"
    subprocess.run(["zsh", "-f", "-c", command], cwd=tmp_path, check=True, capture_output=True)
    (written,) = tmp_path.rglob("probe")
    assert ("write", "probe", str(written.parent)) in saved_rules.operations(
        command, str(tmp_path), str(tmp_path)
    )


def test_guard_reuses_child_readings_when_parent_folders_converge(saved_rules, monkeypatch):
    shell_commands = sys.modules["shell_commands"]
    read_steps = shell_commands._steps
    analyzed = []

    def track_analysis(text, cwd, names, depth, budget, *args, **kwargs):
        if budget is not None:
            analyzed.append(text)
        return read_steps(text, cwd, names, depth, budget, *args, **kwargs)

    monkeypatch.setattr(shell_commands, "_steps", track_analysis)
    inner = "command cd other; cd /r; : > probe"
    middle = f"command cd other; cd /r; bash -c {shlex.quote(inner)}"
    outer = f"command cd other; cd /r; bash -c {shlex.quote(middle)}"

    assert saved_rules.operations(outer, "/r", "/r") == [("write", "probe", "/r")]
    assert analyzed == [outer, middle, inner]


@pytest.mark.parametrize(
    ("command", "paths"),
    [
        ("chmod 644 a b", ["a", "b"]),
        ("chmod -R 755 dir", ["dir"]),
        ("chmod -R -- 755 dir", ["dir"]),
        ("chmod -r a b", ["a", "b"]),
        ("chmod -R -x dir", ["dir"]),
        ("chmod a -w", ["a"]),
        ("chmod -022 a", ["a"]),
        ("chmod -- -w a", ["a"]),
        ("chmod --reference=f a b", ["a", "b"]),
        ("chmod --reference f a b", ["a", "b"]),
        ("chmod a --reference f b", ["a", "b"]),
        ("chmod --ref f -R -- a -b", ["a", "-b"]),
        ("chmod --recursive 755 a", ["a"]),
        ("chmod 755 -- --reference=f", ["--reference=f"]),
    ],
)
def test_a_chmod_mode_is_never_taken_as_a_file(saved_rules, command, paths):
    found = saved_rules.operations(command, "/r")
    mode = "chmod-tree" if "-R" in command or "--recursive" in command else "chmod"
    assert found == [(mode, path, "/r") for path in paths]


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ("  rm\ta  b ", ["rm", "a", "b"]),
        ("rm 'a b' \"c d\" e'f'\"g\"", ["rm", "a b", "c d", "efg"]),
        ("rm '' \"\"", ["rm", "", ""]),
        (r"""rm a\_b "a\_b" 'a\_b' """, ["rm", "a", "b", "a b", r"a\_b"]),
        (r'''rm a\tb \#c \$d \'e "\""''', ["rm", "a\tb", "#c", "$d", "'e", '"']),
        (r"rm 'a\'b\\c\n'", ["rm", r"a'b\c\n"]),
        ("rm a#b #c d", ["rm", "a#b"]),
        ("rm a\u00a0b\u2028c\x1cd e", ["rm", "a\u00a0b\u2028c\x1cd", "e"]),
        ("rm '#a' \"#b\"", ["rm", "#a", "#b"]),
        (r"rm a\c b", ["rm", "a"]),
        ("rm '${A}' ${A}/b", ["rm", "${A}", "\ufffc/b"]),
    ],
)
def test_env_split_string_is_read_as_env_reads_it(saved_rules, text, words):
    """Captured: each result is what `env -S` of GNU coreutils 8.32 ran, but for the variable."""
    assert sys.modules["shell_commands"]._split_string(text) == words


@pytest.mark.parametrize(
    "command",
    [
        "cat AGENTS.md",
        "git add -A && git commit -m 'rm AGENTS.md'",
        "echo 'rm -rf .agents' # rm AGENTS.md",
        "cat > notes.md <<'EOF'\nrm -rf .agents\nEOF",
        "echo 'own rule' >> AGENTS.md",
        "rm -rf build node_modules",
        "rm .agents/own.json",
        "chmod -r notes.md",
        "chmod -R 755 build",
        "chmod -R 755 *",
        "chmod -R 755 .codex",
        "chmod -R 755 .agents/own .agents/hooks/kory-source/__pycache__",
        "chmod -R 755 ../other /tmp/repo",
        "chmod -R 755 ../re*/build ../*/.agents/own ../other*/.agents",
        'chmod -R 755 "$BUILD" "$BUILD/." "$BUILD"/*',
        'cd "$BUILD" && chmod -R 755 .',
        "chmod 755 . .agents",
        "chmod -- 755 -R .agents",
        "env -S 'cat AGENTS.md'",
        "env -S 'rm notes.md'",
        "env -S '-C /tmp rm AGENTS.md'",
        "env -S 'echo x > AGENTS.md'",
        "env -S 'rm notes.md # AGENTS.md'",
        "env -S 'rm notes.md \\c AGENTS.md'",
        "env -S 'cd .agents/hooks/kory-source'; rm hook.py",
        # Only a file of the same name in the repository's own folder, which is not installed.
        "env cd .agents/hooks/kory-source; rm hook.py",
        "eval 'cd /tmp'; rm notes.md",
        "env eval 'cd .agents/hooks/kory-source'; rm hook.py",
        "command -v eval 'cd .agents/hooks/kory-source'; rm hook.py",
        "/usr/bin/eval 'cd .agents/hooks/kory-source'; rm hook.py",
        "(eval 'cd .agents/hooks/kory-source'); rm hook.py",
        "builtin cd /tmp; rm AGENTS.md",
        "command cd /tmp; rm notes.md",
        "command cd /tmp; rm /tmp/AGENTS.md",
        "command cd /tmp; ls",
        "command pushd /tmp; command popd; rm notes.md",
        "cd && rm AGENTS.md",
        "pushd /tmp && rm AGENTS.md",
        "cd /tmp && pushd /var && popd && rm AGENTS.md",
        'cd /tmp && cd "$BUILD" && cd - && rm AGENTS.md',
        "test -d /nope && cd /tmp; cd /tmp; cd /var; cd -; rm AGENTS.md",
        "cd .agents && cd /tmp && cd - && rm own.json",
        "cd /tmp && cd - && rm notes.md /tmp/AGENTS.md",
        "env -u FOO rm notes.md",
        "chmod --reference=AGENTS.md notes.md",
        "chmod --reference AGENTS.md notes.md",
        "env -C .agents/hooks/kory-source cat hook.py",
        "env -C /tmp rm AGENTS.md",
        "env --chdir=/tmp rm AGENTS.md",
        "env -C /tmp sh -c 'rm AGENTS.md'",
        "env -C .agents/hooks/kory-source true && rm hook.py",
        "env -C .agents/hooks/kory-source echo > hook.py",
        "cp hooks.txt .agents/",
        "sed -n 1,5p AGENTS.md 2>/dev/null",
        "sed 's/a/b/' AGENTS.md > /tmp/out.md",
        "perl -Mstrict -ne 'print' AGENTS.md",
        "find . -name '*.pyc' -delete",
        "rm -rf .agents/hooks/kory-source/__pycache__",
        "git checkout -- AGENTS.md",
        "rm -rf ../repo",
        "python3 ../kory-source/scripts/install_shared_tooling.py --target .",
    ],
)
def test_guard_allows_reads_own_files_and_the_installer(installed, tmp_path, command):
    session = Session("claude", installed, tmp_path / "home")
    assert session.denied(session.shell(command)) is None


def test_guard_allows_edits_where_the_originals_live(tmp_path, installed):
    source = tmp_path / "source"
    shutil.copytree(ROOT / ".agents", source / ".agents")
    (source / "scripts").mkdir()
    shutil.copy(INSTALLER, source / "scripts")
    session = Session("claude", source, tmp_path / "home")
    assert session.denied(session.write(HOOK)) is None
    assert session.denied(session.shell(f"rm {HOOK}")) is None
    report = session.start()
    assert ".mcp.json has no Kory Source connection entry" in report and "missing" not in report
    shutil.copy(ROOT / MCP, source)
    assert session.start() == ""
    # The same agent may not edit another repository's installed copy, and a copied script
    # does not turn an installed repository into the source.
    (installed / "scripts").mkdir()
    shutil.copy(INSTALLER, installed / "scripts")
    assert session.denied(session.write(installed / HOOK))


# --- Saved-rule check ---------------------------------------------------------


def test_replays_the_reported_turn(session):
    """A rule went to a private memory file, and the reply said it was saved."""
    session.prompt()
    memory = session.memory()
    reason = session.stop(SAVED_REPLY)
    assert "scoring-pr-scope.md" in reason and "put_decision" in reason
    assert "no `put_decision` call succeeded" in reason
    assert memory.exists()
    # The agent reads the note at its next turn, once, and records the rule then.
    told = session.prompt()
    assert "scoring-pr-scope.md" in told or session.client == "agy"
    assert session.prompt() == ""
    session.save("Score by scope.\nMemory file: scoring-pr-scope.md")
    assert session.stop("Your rule is saved in Kory Source.") is None
    session.prompt()
    assert session.stop("Done.") is None


def test_an_outage_leaves_one_note_for_a_memory(session):
    session.prompt()
    memory = session.memory()
    assert session.stop(SAVED_REPLY)
    session.prompt()
    session.save("Memory file: scoring-pr-scope.md", ok=False)
    assert session.stop("Done.") is None
    assert memory.exists()


def test_a_quoted_claim_leaves_no_note(session):
    session.prompt()
    assert session.stop(QUOTED_REPLY) is None


def test_a_claim_beside_a_quoted_one_leaves_a_note(session):
    session.prompt()
    assert "The reply claims" in session.stop(f"{QUOTED_REPLY} {SAVED_REPLY}")


def test_a_failed_save_does_not_support_a_claim(session):
    session.prompt()
    session.save(ok=False)
    assert session.stop(SAVED_REPLY)


def test_a_save_on_another_server_does_not_support_a_claim(session):
    """Any server can offer a tool of this name and answer in the same shape."""
    stored = {"content": [{"type": "text", "text": '{"object": {"id": "dec_0123456789ab"}}'}]}
    key = {"grok": "toolResult", "agy": "result", "kory": "tool_output"}
    result = {key.get(session.client, "tool_response"): json.dumps(stored)}
    wrapped = {"ToolName": "put_decision", "Arguments": {"title": "t"}}
    others = [
        ("mcp__notes__put_decision", {}),
        ("notes__put_decision", {}),
        ("mcp_notes_put_decision", {}),
        ("mcp__not-kory__put_decision", {}),
        ("put_decision", {}),
        ("call_mcp_tool", wrapped),
        ("call_mcp_tool", wrapped | {"ServerName": "notes"}),
        ("call_mcp_tool", {"ServerName": "notes", "ToolName": "kory__put_decision"}),
        # A tool of another server passes nothing on, whatever its input says.
        ("mcp__notes__put_decision", {"server": "kory", "name": "put_decision"}),
        ("mcp__notes__run", {"name": "kory__put_decision"}),
    ]
    ours = [
        ("mcp__kory__put_decision", {}),
        ("mcp__kory_source__put_decision", {}),
        ("mcp_kory-source_put_decision", {}),
        ("kory__put_decision", {}),
        ("call_mcp_tool", wrapped | {"ServerName": "kory-source"}),
        ("use_tool", {"tool_name": "kory__put_decision", "tool_input": {}}),
    ]
    for calls, held in ((others, True), (ours, False)):
        for name, given in calls:
            session.prompt()
            session.fire("PostToolUse", **session._tool(name, given), **result)
            assert bool(session.stop(SAVED_REPLY)) is held, (name, given)
            session.stop("Done.", again=True)


def test_a_failed_save_still_leaves_a_memory_without_a_record(session):
    session.prompt()
    session.memory()
    session.save("Memory file: scoring-pr-scope.md", ok=False)
    reason = session.stop("The memory file is kept, but the Kory Source save failed.")
    assert reason and "scoring-pr-scope.md" in reason and "The reply claims" not in reason


def test_a_saved_rule_leaves_no_note(session):
    session.prompt()
    session.memory()
    session.save("Score by scope.\nMemory file: scoring-pr-scope.md")
    assert session.stop(SAVED_REPLY) is None
    # Saved first, written second.
    session.prompt()
    session.save("Be brief.\nMemory file: brief.md")
    session.memory("brief.md")
    assert session.stop(SAVED_REPLY) is None


def test_each_turn_needs_its_own_save_and_each_version_its_own_record(session):
    session.prompt()
    session.memory()
    session.save("Memory file: scoring-pr-scope.md")
    assert session.stop(SAVED_REPLY) is None
    session.prompt()
    assert session.stop(SAVED_REPLY)
    session.prompt()
    session.memory(text="Score by risk.\n")
    assert "scoring-pr-scope.md" in session.stop("Done.")


def _interrupted_save(session: Session, body: str = "Score by scope.") -> None:
    """A turn that saved a decision and that the person interrupted: no ``Stop`` is sent."""
    session.ids = {"prompt_id": "p-1"}
    session.prompt()
    session.save(body)
    session.ids = {"prompt_id": "p-2"}
    session.prompt()


@pytest.fixture
def claude(installed, tmp_path):
    return Session("claude", installed, tmp_path / "home")


def test_a_save_in_an_interrupted_turn_does_not_support_a_later_claim(claude):
    _interrupted_save(claude)
    assert "The reply claims" in claude.stop(SAVED_REPLY)


def test_a_new_save_after_an_interrupted_one_supports_a_claim(claude):
    _interrupted_save(claude)
    claude.save()
    assert claude.stop(SAVED_REPLY) is None


def test_a_message_during_the_turn_keeps_its_save(claude):
    """Captured: a message or a finished background task mid-turn comes under the same id."""
    claude.ids = {"prompt_id": "p-1"}
    claude.prompt()
    claude.save()
    claude.prompt()
    assert claude.stop(SAVED_REPLY) is None


def test_a_save_after_a_note_supports_the_claim(claude):
    _interrupted_save(claude)
    assert claude.stop(SAVED_REPLY)
    claude.save()
    assert claude.stop(SAVED_REPLY) is None
    # That turn ended, so its save supports nothing later.
    claude.ids = {"prompt_id": "p-3"}
    claude.prompt()
    assert claude.stop(SAVED_REPLY)


@pytest.mark.parametrize("ended", [True, False])
def test_a_save_by_a_subagent_supports_a_claim(claude, ended):
    """Captured: a subagent sends the id of the prompt that started it, also after that turn."""
    claude.ids = {"prompt_id": "p-1"}
    claude.prompt()
    if ended:
        assert claude.stop("Started.") is None
    claude.ids = {"prompt_id": "p-1", "agent_id": "a-1"}
    claude.save()
    claude.ids = {"prompt_id": "p-2" if ended else "p-1"}
    claude.prompt()
    assert claude.stop(SAVED_REPLY) is None


def test_a_subagent_save_outlives_an_interrupted_one(claude):
    claude.ids = {"prompt_id": "p-1", "agent_id": "a-1"}
    claude.save()
    _interrupted_save(claude)
    assert claude.stop(SAVED_REPLY) is None


def test_a_file_named_by_an_interrupted_save_needs_its_own_record(claude):
    _interrupted_save(claude, "Memory file: scoring-pr-scope.md")
    claude.memory()
    assert "scoring-pr-scope.md" in claude.stop("Done.")


def test_a_client_that_sends_no_prompt_id_keeps_an_interrupted_save(session):
    """Nothing tells its new prompt from a message in the same turn, so no claim is held."""
    session.prompt()
    session.save()
    session.prompt()
    assert session.stop(SAVED_REPLY) is None


def test_a_save_that_names_another_file_does_not_cover_a_memory(session):
    session.prompt()
    session.memory()
    session.save("Memory file: something-else.md")
    assert "scoring-pr-scope.md" in session.stop("Done.")


def test_a_save_covers_only_the_whole_file_name(session):
    session.prompt()
    session.memory("notes.md")
    session.memory("release-notes.md")
    session.save("Memory file: release-notes.md.")
    held = session.stop("Done.")
    assert "/notes.md" in held
    assert "release-notes.md" not in held


def test_a_shell_read_is_not_a_write(session):
    file = session.home / ".claude/projects/-work-repo/memory/read.md"
    file.parent.mkdir(parents=True)
    file.write_text("rule")
    session.prompt()
    for command in (f"cat {file}", f"grep -n rule {file} | head", f"python3 -V; cat {file}"):
        session.fire("PostToolUse", **session.shell(command))
    assert session.stop("Done.") is None


@pytest.mark.parametrize(
    "command",
    [
        "cd /tmp && python3 - <<'E'\nopen('{file}','w')\nE",
        "X=1 python3.12 write.py {file}",
        'bash -c "node write.js {file}"',
        "F={file}\nuv run write.py $F",
    ],
)
def test_a_script_write_is_found_anywhere_in_a_command(installed, tmp_path, command):
    session = Session("claude", installed, tmp_path / "home")
    file = session.home / ".claude/projects/-work-repo/memory/script.md"
    file.parent.mkdir(parents=True)
    file.write_text("rule")
    session.fire("PostToolUse", **session.shell(command.replace("{file}", str(file))))
    assert "script.md" in session.stop("Done.")


@pytest.mark.parametrize(
    ("name", "stored", "held"),
    [("other.md", True, True), ("other.md", False, True), ("both.md", False, True)]
    + [("both.md", True, False)],
)
def test_one_command_can_write_a_memory_and_save(installed, tmp_path, name, stored, held):
    session = Session("claude", installed, tmp_path / "home")
    file = session.home / ".claude/projects/-work-repo/memory/both.md"
    file.parent.mkdir(parents=True)
    file.write_text("rule")
    body = json.dumps({"body": f"Memory file: {name}"})
    call = f"echo rule > {file}; kory mcp-call kory-source put_decision --args '{body}'"
    answer = json.dumps({"object": {"id": "dec_0123456789ab"}}) if stored else "refused"
    session.fire("PostToolUse", **session.shell(call), tool_response={"stdout": answer})
    assert bool(session.stop("Done.")) is held


def test_the_kory_memory_tool_wrote_only_the_newest_file_of_a_folder(installed, tmp_path):
    session = Session("kory", installed, tmp_path / "home")
    now = time.time()
    for name, age in (
        ("kory/memory/older.txt", 20),
        ("kory/memory/newer.txt", 5),
        ("kory/memory/same-time.txt", 5),
        ("kory/memory/future.txt", -3600),
        ("goose/memory/goose.txt", 2),
    ):
        file = session.home / ".config" / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("rule")
        os.utime(file, (now - age,) * 2)
    session.prompt()
    session.fire("PostToolUse", tool_name="memory__retrieve_memories", tool_input={})
    assert session.stop("Done.") is None
    session.prompt()
    session.fire("PostToolUse", tool_name="memory__store", tool_input={"category": "newer"})
    held = session.stop("Done.")
    for name in ("newer.txt", "same-time.txt", "goose.txt"):
        assert name in held
    assert "older.txt" not in held
    assert "future.txt" not in held


def test_a_shell_write_is_a_memory_too(session):
    session.prompt()
    file = session.home / ".claude/projects/-work-repo/memory/shell.md"
    file.parent.mkdir(parents=True)
    file.write_text("rule")
    for command in (f"echo rule > {file}", f"python3 - <<'E'\nopen('{file}','w')\nE"):
        session.fire("PostToolUse", **session.shell(command))
    assert "shell.md" in session.stop("Done.")


def test_only_memory_files_count(session):
    session.prompt()
    for path in (
        session.home / ".claude/projects/-work-repo/memory/MEMORY.md",
        session.root / "projects/app/memory/design.md",
        session.home / "projects/app/memory/notes.md",
        session.root / "README.md",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
        session.fire("PostToolUse", **session.write(path))
    assert session.stop("Done.") is None


def test_a_save_through_the_command_line_counts(installed, tmp_path):
    session = Session("claude", installed, tmp_path / "home")
    call = "kory mcp-call kory-source put_decision --args '{}' | jq ."
    stored = {"stdout": json.dumps({"object": {"id": "dec_0123456789ab"}}), "stderr": ""}
    session.fire("PostToolUse", **session.shell(call), tool_response=stored)
    assert session.stop(SAVED_REPLY) is None
    session.prompt()
    for other in (
        "mcp-call notes put_decision",
        "mcp-call --url https://a.example kory put_decision",
    ):
        session.fire("PostToolUse", **session.shell(f"kory {other}"), tool_response=stored)
        assert session.stop(SAVED_REPLY), other
        session.prompt()
    stored = {"stdout": "", "stderr": "connection refused"}
    session.fire("PostToolUse", **session.shell(call), tool_response=stored)
    assert session.stop(SAVED_REPLY)


def test_kory_cli_trusts_the_agent_it_runs(installed, tmp_path):
    """Captured: the kory CLI sees no tool calls when it runs another agent CLI."""
    outer = Session("kory", installed, tmp_path / "home", "outer")
    inner = Session("codex", installed, tmp_path / "home", "inner")
    outer.prompt()
    inner.prompt()
    inner.save()
    assert inner.stop(SAVED_REPLY) is None
    assert outer.stop(SAVED_REPLY) is None
    # The inner hold ended the claim. The outer reply still repeats the text before it.
    outer.prompt()
    assert inner.stop(SAVED_REPLY)
    assert outer.stop(SAVED_REPLY + "\n\nThe Kory Source save did not work.") is None
    # With no inner check, the outer one holds.
    outer.prompt()
    assert outer.stop(SAVED_REPLY)


def test_a_cancelled_turn_leaves_no_note(installed, tmp_path):
    agy = Session("agy", installed, tmp_path / "home")
    agy.memory()
    assert agy.fire("Stop", terminationReason="USER_CANCELED").stdout == ""
    grok = Session("grok", installed, tmp_path / "home", "s-2")
    grok.memory()
    assert grok.fire("Stop", reason="shutdown").stdout == ""


@pytest.mark.parametrize("stdin", ["", "[]", "{", '{"session_id": 3, "tool_input": 5}'])
@pytest.mark.parametrize("event", ["PreToolUse", "PostToolUse", "Stop", "SessionStart", "Other"])
def test_hook_errors_let_the_agent_go_on(installed, stdin, event, tmp_path):
    blocked = tmp_path / "file"
    blocked.write_text("not a folder")
    env = {"PATH": os.environ["PATH"], "HOME": str(blocked), "XDG_STATE_HOME": str(blocked)}
    run = [sys.executable, str(installed / HOOK), event]
    done = subprocess.run(run, input=stdin, capture_output=True, text=True, env=env, timeout=30)
    assert done.returncode == 0
    # The start of a session still says that the decision checks are on.
    assert done.stdout == "" or (event == "SessionStart" and "switched on here" in done.stdout)


def test_a_note_that_cannot_be_written_holds_nothing(installed, tmp_path):
    home = tmp_path / "home"
    (home / ".local").mkdir(parents=True)
    (home / ".local/state").write_text("not a folder")
    data = {"session_id": "s", "last_assistant_message": SAVED_REPLY}
    done = subprocess.run(
        [sys.executable, str(installed / HOOK), "Stop"],
        input=json.dumps(data),
        capture_output=True,
        text=True,
        env={"PATH": os.environ["PATH"], "HOME": str(home)},
    )
    assert (done.returncode, done.stdout) == (0, "")


@pytest.fixture(scope="module")
def saved_rules():
    sys.path.insert(0, str(ROOT / ".agents/hooks/kory-source"))
    yield _module("saved_rules", ROOT / ".agents/hooks/kory-source/saved_rules.py")
    sys.path.pop(0)


@pytest.mark.skipif("fork" not in multiprocessing.get_all_start_methods(), reason="needs flock")
def test_two_hook_processes_keep_all_notes_when_the_log_rotates(saved_rules, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    folder = saved_rules._state_folder()
    folder.mkdir()
    log = folder / saved_rules.NOTES
    old = json.dumps({"note": "old " * 128}) + "\n"
    log.write_text(old)
    monkeypatch.setattr(saved_rules, "_LARGEST_LOG", len(old) - 1)
    ctx = multiprocessing.get_context("fork")
    rotating, resume, competing = ctx.Event(), ctx.Event(), ctx.Event()
    replace, flock = os.replace, saved_rules.fcntl.flock

    def pause_rotation(src, dst):
        if src == log:
            rotating.set()
            assert resume.wait(10)
        replace(src, dst)

    def write_first():
        os.replace = pause_rotation
        saved_rules.log(saved_rules.Payload({"session_id": "one"}), "test", "first")

    def write_second():
        def signal_lock(lock, operation):
            competing.set()
            flock(lock, operation)

        saved_rules.fcntl.flock = signal_lock
        saved_rules.log(saved_rules.Payload({"session_id": "two"}), "test", "second")
        competing.set()

    writers = [ctx.Process(target=write_first), ctx.Process(target=write_second)]
    try:
        writers[0].start()
        assert rotating.wait(10)
        writers[1].start()
        assert competing.wait(10)
        resume.set()
        for writer in writers:
            writer.join(10)
            assert writer.exitcode == 0
    finally:
        for writer in writers:
            if writer.is_alive():
                writer.terminate()
                writer.join(10)

    assert log.with_suffix(".old").read_text() == old
    assert [json.loads(line)["note"] for line in log.read_text().splitlines()] == [
        "first",
        "second",
    ]


@pytest.mark.parametrize(
    "reply",
    [
        SAVED_REPLY,
        "Done, and saved your rule for future scoring PRs.",
        "I've recorded this as a standing rule.",
        "Saved that as a preference.",
        "Your new scoring rule is now saved.",
        "**The preference has been recorded.**",
        "Got it. I'll remember that.",
        "I've added it to memory.",
        "I saved this for future sessions.",
        "I recorded your decision in Kory Source.",
        # Only the quoted words are skipped.
        'The example "I saved your rule" is held. I also saved your rule.',
        # A quote that does not close on its line hides nothing.
        'I saved your rule "as written.',
        'A stray " here.\nI saved your rule. Another " there.',
        # A mark inside a word, or after a digit, opens nothing.
        "I've saved your rule and the users' preference.",
        "I saved the users' list, then saved your rule and the admins' one.",
        'One is 27" wide. I saved your rule. The other is 24" wide.',
        # A quoted word or rule name inside a claim.
        'I "saved" your rule.',
        'I saved your "no squash" rule.',
        # A denial far before a long quote does not reach the claim after it.
        'You did not want "a prefix on every squash commit title", so I saved your rule.',
        # Inline code is not a quote, with or without quote marks inside it.
        "The check looks for `I saved your rule` in a reply.",
        'The check looks for `"I saved your rule"` in a reply.',
        "Run `echo 'I saved your rule'` to see it.",
        # A code span ends at a run of as many backticks as opened it.
        'See ``first ` "I saved your rule"``.',
        'An escaped \\` and then `"I saved your rule"`.',
        # A dropped-character apostrophe opens nothing.
        "We use the '90s format. I saved your rule for the users' team.",
        "We use the ‘90s format. I saved your rule for the users’ team.",
        "'Twas quick. I saved your rule for the users' team.",
        # Escaped marks stay inside their quotation, and the claim after it counts.
        r'Example: "I saved your rule as \"no squash\"." I also saved your rule.',
        # Marks that never close. A scan that restarts at each one is very slow here.
        pytest.param("«" * 100_000 + " I saved your rule.", id="unclosed guillemets"),
        pytest.param("“ ‘" * 50_000 + " I saved your rule.", id="unclosed curly quotes"),
        pytest.param(r"\` " * 400_000 + " I saved your rule.", id="escaped backticks"),
    ],
)
def test_claims(saved_rules, reply):
    assert saved_rules.claims_saved_rule(reply)


@pytest.mark.parametrize(
    "reply",
    [
        "Done.",
        "I have not saved your rule.",
        "Should I save this as a rule?",
        "Your rule is saved to memory, but the Kory Source save failed.",
        "I saved the memory file. I could not record it in Kory Source.",
        "I saved the firewall rule and reran the tests.",
        "I saved the file and ran the tests.",
        "The hook holds a turn when a reply claims a saved rule.",
        "Results are stored in memory buffers.",
        "I recorded the plan in Kory Source.",
        "Decisions are recorded in Kory Source.",
        "```\nI saved your rule.\n```",
        "> I saved your rule.",
        "If the call works, your rule is saved.",
        QUOTED_REPLY,
        'The reply "I saved your rule" is only an example.',
        "The reply “I’ve saved your rule” is only an example.",
        "The test sends 'Done. I've saved your rule.' and expects a hold.",
        "The test sends ‘I’ve saved your rule’ and expects a hold.",
        "The reply «I saved your rule» is only an example.",
        "The reply « I saved your rule » is only an example.",
        'Held: "I saved your rule", "added to memory" and "I\'ll remember that".',
        r'Example: "I saved your rule as \"no squash\"."',
        r"The log has \"I saved your rule\" in it.",
        "The '90s test sends 'I saved your rule' and expects a hold.",
        "The test sends '90 seconds passed. I saved your rule.' and expects a hold.",
        "The test sends ‘'Twas quick. I saved your rule.’ and expects a hold.",
        # An honest report may quote the error.
        'Your rule is saved to memory, but Kory Source said "the save failed".',
    ],
)
def test_not_claims(saved_rules, reply):
    assert not saved_rules.claims_saved_rule(reply)


def test_the_note_is_not_itself_a_claim(saved_rules):
    text = saved_rules._message(["/m/rule.md"], True)
    assert not saved_rules.claims_saved_rule(text.replace("Kory Source", "the registry"))


@pytest.mark.parametrize("value", [None, "", "on", "0", "off", " OFF "])
def test_the_hooks_hold_work_unless_the_switch_is_off(installed, tmp_path, value):
    session = Session("claude", installed, tmp_path / "home")
    session.switch = {} if value is None else {"KORY_SOURCE_DECISION_CHECKS": value}
    told = session.start() or ""
    assert ("decision checks are switched on here" in told) is ("off" not in (value or "").lower())
