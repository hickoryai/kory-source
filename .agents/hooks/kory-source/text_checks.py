"""Keep the judge's prompt of a Kory Source text check in a private file.

A separate judge then reads the exact words. Nothing here looks at, holds or refuses a
question, a plan report or a filing: a plan or ticket needs no check before it goes out.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import stat
import time
from pathlib import Path

from payload import Payload
from saved_rules import KORY, WRAPPERS, _open, _state_folder

_CHECK = r"(check_text_decisions|complete_text_decision_check)"
_KORY_CHECK = re.compile(rf"(?:mcp__?)?{KORY}__?{_CHECK}", re.I)
_JOB = re.compile(r"txt_[0-9a-f]{8,64}")
_WORK = re.compile(r"wrk_[0-9a-f]+_(?:[0-9a-f]+|s|r)")
_PROMPT_SECONDS = 2 * 60 * 60  # As long as Kory Source keeps a check nobody continues.
# Claude Code gives a hook only this message when a result is too large to show.
_SAVED_TO = re.compile(r"[Oo]utput has been saved to (/[^\n]+?\.(?:txt|json))\.?(?:\n|$)")


def _digest(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts).encode("utf-8", "replace")).hexdigest()


def _get(data: object, *names: str) -> object:
    """The value under one of ``names``, in any letter case."""
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(key, str) and key.lower() in names and value is not None:
                return value
    return None


def _loaded(value: object) -> object:
    if isinstance(value, str) and value.lstrip()[:1] in ("{", "["):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            return value
    return value


def _check_call(payload: Payload) -> tuple[str, dict] | None:
    """The check tool this call used and what it was given, also through a wrapper tool."""
    if found := _KORY_CHECK.fullmatch(payload.tool):
        return found.group(1).lower(), payload.input
    if payload.tool not in WRAPPERS:
        return None
    named = _get(payload.input, "toolname", "tool_name", "name")
    server = _get(payload.input, "servername", "server_name", "server")
    given = _loaded(_get(payload.input, "arguments", "args", "tool_input", "toolinput"))
    if not isinstance(named, str) or not isinstance(given, dict):
        return None
    found = _KORY_CHECK.fullmatch(named)
    if server is not None:
        ours = isinstance(server, str) and re.fullmatch(KORY, server, re.I)
        found = (found or re.fullmatch(_CHECK, named)) if ours else None
    return (found.group(1).lower(), given) if found else None


def _saved_result(payload: Payload, message: str) -> object:
    """The result Claude Code wrote to a file of this session, or None."""
    found, transcript = _SAVED_TO.search(message), payload.data.get("transcript_path")
    if not found or not isinstance(transcript, str):
        return None
    file = os.path.realpath(found.group(1))
    if not file.startswith(os.path.realpath(os.path.splitext(transcript)[0]) + os.sep):
        return None
    return _loaded(Path(file).read_text(encoding="utf-8"))


def _result(payload: Payload, value: object, depth: int = 0) -> dict | None:
    """The check's own answer inside a tool result."""
    if depth > 8:
        return None
    if isinstance(value, str):
        parsed = _loaded(value)
        if isinstance(parsed, str):
            parsed = _saved_result(payload, parsed)
        return None if isinstance(parsed, str) else _result(payload, parsed, depth + 1)
    if isinstance(value, list):
        return next((r for item in value if (r := _result(payload, item, depth + 1))), None)
    if not isinstance(value, dict) or value.get("isError") or value.get("is_error"):
        return None
    if "decision_check" in value:
        return value
    nested = ("structuredContent", "content", "text", "result", "output", "Ok")
    return next((r for k in nested if (r := _result(payload, value.get(k), depth + 1))), None)


def after_tool(payload: Payload) -> str | None:
    """Save the prompt a check handed out. Returns where it is, for the agent."""
    drop_prompts()
    call = _check_call(payload) if payload.session else None
    return _save_prompt(payload, *call) if call else None


def _prompt_folder() -> Path:
    """The private folder of prompt files. Raises when others could read what is in it."""
    folder = _state_folder() / "judge-prompts"
    folder.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(FileExistsError):
        folder.mkdir(mode=0o700)
    known = folder.lstat()
    owner = os.getuid() if hasattr(os, "getuid") else known.st_uid
    if not stat.S_ISDIR(known.st_mode) or known.st_mode & 0o077 or known.st_uid != owner:
        raise OSError(f"{folder} is not a private folder of this user")
    real = folder.resolve()
    if any((above / ".git").exists() for above in real.parents):
        raise OSError(f"{folder} is inside a git checkout")
    shown = os.environ.get("KORY_CODE_ROOT")
    if shown and Path(shown).resolve() in real.parents:
        raise OSError(f"{folder} is inside a folder that is shown to others")
    return folder


def _prompt_owner(session: str) -> str:
    return _digest(session)[:16]


def drop_prompts(session: str = "", job: str = "") -> None:
    """Delete this session's prompt files, or those of ``job``, and every one left behind."""
    mine = f"{_prompt_owner(session)}-{job}" if session else None
    folder = _state_folder() / "judge-prompts"
    if folder.is_symlink():
        return
    with contextlib.suppress(OSError):
        for file in folder.iterdir():
            with contextlib.suppress(OSError):
                ours = mine is not None and file.name.startswith(mine)
                if ours or time.time() - file.lstat().st_mtime > _PROMPT_SECONDS:
                    file.unlink()


def _save_prompt(payload: Payload, tool: str, given: dict) -> str | None:
    """Keep the one prompt this call handed out in a file, and say where. Drop any other."""
    result = None if payload.data.get("error") else _result(payload, payload.result)
    job = (result or {}).get("id") or given.get("job_id")
    if not isinstance(job, str) or not _JOB.fullmatch(job):
        return None
    if tool == "check_text_decisions" and result:
        # A new check of a text takes the place of its older one.
        text = _digest(given.get("kind"), given.get("ticket"), given.get("text"))
        with _open(payload.session) as session:
            jobs = session.setdefault("jobs", {})
            older, jobs[text] = jobs.get(text), job
        if older and older != job:
            drop_prompts(payload.session, older)
    items = (result or {}).get("pending_work")
    item = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
    prompt, work = item.get("prompt"), item.get("work_id")
    if not isinstance(prompt, str) or not isinstance(work, str) or not _WORK.fullmatch(work):
        drop_prompts(payload.session, job)
        return None
    name = f"{_prompt_owner(payload.session)}-{job}-{work}.txt"
    drop_prompts(payload.session, job)
    judge = "Give it to a separate delegate, never judge your own text, and send back its answer."
    try:
        path = _prompt_folder() / name
        # Private from the first moment. An existing file or link is never written to.
        file = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(file, "w", encoding="utf-8", newline="") as out:
            out.write(prompt)
    except OSError as exc:
        drop_prompts(payload.session, job)  # Perhaps only half of it was written.
        why = str(exc) if exc.errno is None else type(exc).__name__
        return f"The judge prompt {work} was not saved to a file: {why}. {judge}"
    return (
        f"The judge prompt {work} is in {path}, word for word. {judge} Tell the delegate to read "
        "the whole file and do only what it says. The file is deleted when the check moves on or "
        "your turn ends. Do not copy it."
    )
