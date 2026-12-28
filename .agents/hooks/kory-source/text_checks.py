"""Refuse to offer or file a plan or ticket in which a Kory Source check found a conflict.

Four actions are looked at: a question that offers ``Create EPIC``, a ``createEpic`` request, a
request to the agent tickets route, and an issue the Linear CLI creates. The
check is the agent's own ``check_text_decisions`` call, read from its result.

Only a finding holds a text. A gap never does: a check that is down, refused, unfinished or
not possible lets the text go on, and the log gets one line. The hook asks once for a check of a
text for which none was started. The same action then goes on without one. A question that shows
a text as not checked still counts when the owner picks the option that files it.

A worker's plan report is held too, when its ``Plan check:`` line is missing, gives no
reason for ``not checked``, or is not what the check said. A true ``findings`` or ``not
checked`` line is sent, so that the plan can reach the owner.

A message to a worker follows the same rule: a finding holds its text, a gap is asked about once
and logged. A check counts for one send. The exact ship and plan approval commands need none.

State holds hashes, kinds, ticket, job and worker ids, verdicts and decision ids, never the text
of a plan, a ticket or a message.
A check's prompt is the one exception. It is in a private file of its own until
the check is over, so that the agent that wrote the text reads the exact words.
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import os
import re
import stat
import time
from collections.abc import Iterator
from pathlib import Path
from posixpath import normpath
from typing import NamedTuple
from urllib.parse import unquote

from payload import Payload
from saved_rules import KORY, WRAPPERS, _open, _state_folder, log
from shell_commands import SHELLS, UNKNOWN, Run, Unreadable, parse, runs, scripts

_CHECK = r"(check_text_decisions|complete_text_decision_check)"
_KORY_CHECK = re.compile(rf"(?:mcp__?)?{KORY}__?{_CHECK}", re.I)
# Only these client tools ask the owner.
_ASKERS = {"askuserquestion", "request_user_input", "ask_user_question", "ask_question"}
_JOB = re.compile(r"txt_[0-9a-f]{8,64}")
_WORK = re.compile(r"wrk_[0-9a-f]+_(?:[0-9a-f]+|s|r)")
_PROMPT_SECONDS = 2 * 60 * 60  # As long as Kory Source keeps a check nobody continues.
_REPORT = re.compile(r"/api/agent/report/?(?:[?#].*)?$")
_RESULT = re.compile(r"^\W*Plan check:[ \t]*(clean|findings|not checked)\b([^\n]*)", re.I | re.M)
# A plan's marks as a command holds them, where a line break can be an escape.
_NAMES_PLAN = re.compile(r"#[ \t]+Plan to approve\b|(?:\b|\\[nr])Plan check:", re.I)
_COUNTS = re.compile(r"(\d+) of (\d+)")
_SAID = {"clean": "clean", "failed": "findings"}
# Claude Code gives a hook only this message when a result is too large to show.
_SAVED_TO = re.compile(r"[Oo]utput has been saved to (/[^\n]+?\.(?:txt|json))\.?(?:\n|$)")
_OFFER = "create epic"
_FILE = "file as shown"
# With ``ticket``, the line names a ticket and all the text below it is the body.
_SHOWN = re.compile(
    r"^#{1,6}[ \t]+Not checked(?P<ticket>[ \t]+ticket)?:[ \t]*(?P<name>\S.*?)[ \t]*$", re.I | re.M
)
# What ends a shown text when the question goes on: this line, or notes on the owner's recorded
# decisions, each a quoted link and why it does not answer the question. Other lines could be
# a part of the text. Neither counts in a code block.
_END = re.compile(r"###[ \t]+End of text\s*", re.I)
_NOTE = re.compile(
    r' {0,3}(?:[-*>][ \t]+)?Owner said:[ \t]*"\[.+\]\(\S+\)"[ \t]*(?:->|→)[ \t]*\S.*', re.I
)
# The parts of Markdown that decide where a fenced code block starts and ends.
_QUOTE = re.compile(r" {0,3}> ?")
_ITEM = re.compile(r" {0,3}([-*+]|\d{1,9}[.)])( +|$)")
_RULE = re.compile(r" {0,3}([-*_])(?: *\1){2,}")
_HEADING = re.compile(r" {0,3}#{1,6}(?: |$)")
_FENCE = re.compile(r" {0,3}(`{3,}(?=[^`]*$)|~{3,})")
_FENCE_END = re.compile(r" {0,3}(`{3,}|~{3,})")
_NESTED = 50  # More levels than anyone writes, so that no line takes long.
_PLAN = re.compile(r"^#{1,6}[ \t]+Plan to approve\b[^\n]*$", re.I | re.M)
_PLAN_LINE = re.compile(r"^\W*Plan check:", re.I | re.M)
_PREVIEW = re.compile(r"\?preview=([\w-]+)/(\w[\w.-]*\.md)\b")
_PATH = r"(?<![\w./~-])((?:~?/|\.{1,2}/)?[\w.-]+(?:/[\w.-]+)*"
_PLAN_FILE = re.compile(_PATH + r"\.md)\b")
# A file that can hold a report. In JSON its line breaks are escapes.
_REPORT_FILE = re.compile(_PATH + r"\.(?:md|json|txt))\b")
# A relay can answer for an owner who is away, and says so.
_NOT_OWNER = re.compile(r"\bunattended\b|\bnot the owner\b", re.I)
_ROUTE = re.compile(r"/api/agent/(tickets?)$")
_MESSAGE = re.compile(r"/api/agent/sessions/([^/]+)/message$")
_NAMES_MESSAGE = re.compile(r"/api/agent/sessions/.{0,80}?/message\b", re.S)
# The relay's own list of workers, as an agent asks for it.
_WORKERS = re.compile(r"(?:http://)?(?:127\.0\.0\.1|localhost):([0-9]+)/api/agent/sessions/?", re.I)
# The port of the relay that runs this session. Another local program could name any ticket.
_PORT = "KORY_CODE_RELAY_PORT"
_NAMES_PORT = re.compile(rf"\$(?:{_PORT}\b|\{{{_PORT}\}})")
_RETRIES = re.compile(r"\s*(?:--?)?retr", re.I)
# What a pipe may do to that list. Another filter could write a ticket of its own.
_WORKER_FILTERS = {".", ".sessions", "[.sessions[]|{id,ticket}]"}
# Whole messages that are commands of the relay, not words for a worker.
_SHIPS = re.compile(r"/ship-pr\s+https://github\.com/[\w.-]+/[\w.-]+/pull/\d+", re.I | re.A)
_APPROVES = "/approve-plan"
_MUTATION = re.compile(r"\bissue(?:Batch)?Create\b")
_SENDS = re.compile(
    r"urlopen|requests\.|httpx\.|http\.client|fetch\(|subprocess|os\.system|exec\w*\(|spawn\w*\("
    r"|\bsocket\b|\.request\(|aiohttp|urllib3|axios|XMLHttpRequest|Net::HTTP|LWP|HTTP::Tiny"
    r"|require\(['\"](?:node:)?(?:net|https?|undici)['\"]\)"
)
# Two strings next to each other, or joined with a plus.
_JOINED = re.compile(r"""(['"])\s*\+?\s*[bfru]{0,2}\1""")
_IN_SCRIPT = re.compile(
    r"/api/agent/tickets\b|createEpic|linear['\",\s]+(?:issue|i)['\",\s]+create\b"
    r"|linear['\",\s]+api\b.*\bissue(?:Batch)?Create\b",
    re.S,
)
_SEND_CLIENTS = {"wget", "http", "https", "xh", "xhs", "curlie"}
_FINDINGS = 10
_CURL_VALUES = set("AbcCdDeEFhHKmoPQrtTuUwxXyYz")
_CURL_LONG = re.compile(
    r"--(?:header|user|user-agent|max-time|connect-timeout|output|write-out|cookie|cookie-jar|"
    r"retry|retry-delay|retry-max-time|referer|proxy|cacert|cert|key|resolve|unix-socket|"
    r"oauth2-bearer|proxy-user|proxy-header|aws-sigv4|capath|cert-type|key-type|pass|ciphers|"
    r"interface|limit-rate|max-redirs|max-filesize|netrc-file|output-dir|dump-header|range|"
    r"etag-save|etag-compare|trace|trace-ascii|stderr|connect-to|noproxy|proto|variable)"
)
# The only lines a config file may hold. After a dash, "=" and ":" are part of the option.
_NAMES = (
    r"header|user|user-agent|oauth2-bearer|cookie|cacert|cert|key|netrc|netrc-file|insecure|"
    r"silent|show-error|fail|location|compressed|max-time|connect-timeout|retry|retry-delay"
)
_CURL_HARMLESS = re.compile(
    rf"(?:(?:{_NAMES})(?=[\s=:]|$)|(?:--(?:{_NAMES})|-[HuAbEksSfLm])(?=\s|$))"
)
_TICKET = re.compile(r"[A-Z][A-Z0-9]*-[0-9]+", re.I)
_TICKET_WORDS = ("createEpic", "title", "body", "description", "children", "epic")

HOW_TO_CHECK = (
    "Call the Kory Source `check_text_decisions` tool with the exact text, `ticket` set to the "
    "ticket it belongs to, and `kind` set to `plan` or `ticket`. A ticket's text is its title, a "
    "blank line, then its body. Answer each prompt yourself and finish the job with "
    "`complete_text_decision_check`. It needs no separate judge, helper or delegate. Any later "
    "change to the text needs a new check."
)
HOW_TO_GO_ON = (
    "The hook asks for this only once for each text. If the check is missing, fails or does not "
    "finish, do the same again without it and ask nobody: the text goes on, and the hook logs that "
    "it was not checked. Only a conflict that a check found stops it."
)
NO_PICK = (
    "This CLI does not give its hooks the owner's answer, so a pick on a question files nothing "
    "here. The text needs no pick: file it without a question, also when it could not be checked."
)
HOW_TO_CHECK_A_MESSAGE = (
    "Call the Kory Source `check_text_decisions` tool with the exact message, `kind` set to `plan` "
    "and `ticket` set to the worker's ticket. Answer each prompt yourself and finish the job with "
    f"`complete_text_decision_check`. One check counts for one send. {HOW_TO_GO_ON}"
)
HOW_TO_CORRECT = (
    "Read each named decision and change the message so that the conflict is gone. Then check the "
    "new text and send it. Ask the owner only when no change can settle it, and go on with work "
    "that does not depend on the answer."
)
HOW_TO_SEND_A_MESSAGE = (
    "Put the request in the command itself, so that nothing can change it between this check and "
    "the send. Write the worker's id out, and the message as JSON on one line:\n"
    'curl -s -X POST "http://127.0.0.1:${KORY_CODE_RELAY_PORT}/api/agent/sessions/<id>/message" '
    '-H "X-Kory-Agent-Session: ${KORY_CODE_SESSION_ID}" -H "Content-Type: application/json" '
    "--data-binary @- <<'EOF'\n"
    '{"message": "<the exact text>"}\n'
    "EOF\n"
)
HOW_TO_SHOW_THE_TICKET = (
    "To let the hook read a worker's ticket, list your workers in a command of its own: `curl -s "
    '"http://127.0.0.1:${KORY_CODE_RELAY_PORT}/api/agent/sessions" -H "X-Kory-Agent-Session: '
    "${KORY_CODE_SESSION_ID}\" | jq -c '[.sessions[] | {id, ticket}]'`."
)


# --- Texts --------------------------------------------------------------------
def _clean(text: str) -> str:
    return text.replace("\r\n", "\n").strip()


def digest(text: str) -> str:
    return hashlib.sha256(_clean(text).encode("utf-8", "replace")).hexdigest()


def _exact(text: str) -> str:
    """The hash of ``text`` with its blank space and line ends as they are."""
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def ticket_id(value: object) -> str:
    """The ticket ``value`` names, or "" when it names none that a check could name too."""
    value = value.strip() if isinstance(value, str) else ""
    return value.upper() if _TICKET.fullmatch(value) else ""


def _about(checks: dict, texts: list[str], kind: str, ticket: str = "") -> list[dict]:
    """The checks of one of ``texts`` as this ``kind``, for ``ticket`` when it is known.

    Without a known ticket, a finding for any ticket comes before a clean check for another.
    """
    keys = {digest(text) for text in texts}
    found = []
    for key, check in checks.items():
        of, _, rest = key.partition(":")
        named, _, text = rest.rpartition(":")
        if text in keys and of == kind and (not ticket or named == ticket):
            found.append(check)
    return sorted(found, key=lambda check: check.get("verdict") != "failed")


def ticket_text(title: object, body: object) -> str:
    """The one text a ticket is checked as."""
    if not isinstance(title, str) or not title.strip():
        raise Unreadable("a ticket in it has no title that can be read")
    if body is not None and not isinstance(body, str):
        raise Unreadable(f"the body of {title.strip()!r} is not text")
    text = _clean(f"{title.strip()}\n\n{(body or '').strip()}")
    if UNKNOWN in text:
        raise Unreadable("a title or body in it is built by the shell")
    return text


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _strings(item)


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


# --- What did the check say? ---------------------------------------------------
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


def _whole(value: object) -> bool:
    return type(value) is int and value > 0


def _made_with_checks_on(check: dict) -> bool:
    """Whether the server says so. One from before the switch says nothing, and lists no notes."""
    return check.get("checks_on") is True or not {"checks_on", "notes"} & check.keys()


def _verdict(result: dict) -> tuple[str, list]:
    """``clean``, ``failed`` or ``unchecked``, and each finding without its wording."""
    check = result.get("decision_check")
    if not isinstance(check, dict):
        return "unchecked", []
    contradictions, cited = check.get("contradictions"), check.get("agent_requirements")
    found = []
    for rows, cites in ((contradictions, False), (cited, True)):
        for row in rows if isinstance(rows, list) else []:
            row = row if isinstance(row, dict) else {}
            clause = str(row.get("text_clause") or "")
            relation = "cites" if cites else str(row.get("relation") or "contradicts")
            found.append([relation, str(row.get("decision_id") or ""), digest(clause), len(clause)])
    more = [result.get(f"{name}_remaining") for name in ("contradictions", "agent_requirements")]
    if found or any(map(_whole, more)):
        return "failed", found
    scope = check.get("scope")
    clean = (
        result.get("state") == "succeeded"
        and result.get("next_result_offset") is None
        and "item_fragment" not in result
        and check.get("status") == "ran"
        and check.get("complete") is True
        and _whole(check.get("total"))
        and check.get("checked") == check.get("total")
        and not check.get("left_out")
        and _made_with_checks_on(check)
        and check.get("chain_trusted") is True
        and isinstance(scope, dict)
        and scope.get("status") == "ran"
        and contradictions == []
        and cited == []
    )
    return ("clean" if clean else "unchecked"), []


def _over(result: dict) -> bool:
    """Whether the check compared every decision and named no finding, clean or not.

    A check that was refused, timed out or lost a judge may have missed a rule, so it is not over.
    Neither is one that left decisions out, or that a server made with its checks off: there a
    contradiction can be a note.
    """
    check = result.get("decision_check")
    if not isinstance(check, dict):
        return False
    scope, reasons = check.get("scope"), check.get("reasons")
    why = [
        check.get("reason"),
        *(reasons if isinstance(reasons, list) else []),
        scope.get("reason") if isinstance(scope, dict) else None,
    ]
    return (
        not any(str(reason or "").startswith("judge_") for reason in why)
        and not check.get("left_out")
        and _made_with_checks_on(check)
        and check.get("contradictions") == []
        and check.get("agent_requirements") == []
        and check.get("chain_trusted") is True
        and _whole(check.get("total"))
        and check.get("checked") == check.get("total")
        and result.get("state") == "succeeded"
        and result.get("next_result_offset") is None
        and "item_fragment" not in result
    )


def after_tool(payload: Payload, cwd: str, holds: bool = True) -> str | None:
    """Note what a check said, or that the owner picked to file the texts a question showed.

    Returns what the agent should know: where a check's prompt is, or what a plan report lacks.
    Without ``holds``, the switch is off and only the prompt matters.
    """
    drop_prompts()
    if not payload.session:
        return None
    if payload.client == "kory" and payload.result is not None:
        with _open(payload.session) as session:
            session["results"] = True
    if call := _check_call(payload):
        try:
            _note_check(payload, *call)
        finally:
            told = _save_prompt(payload, *call)
        return told
    if not holds:
        return None
    if payload.command is not None:
        _note_workers(payload, cwd)
        return _report_note(payload, cwd)
    # Any other tool can return anything, so only the client's question tool counts.
    if payload.tool.lower() in _ASKERS and (texts := _picked(payload)):
        with _open(payload.session) as session:
            _add(session, "picked", [f"{kind}:{digest(text)}" for kind, text in texts])
    return None


def _note_started(payload: Payload, tool: str, given: dict) -> None:
    """A check that failed to start is a gap, so the hook does not ask for another one."""
    text = given.get("text")
    if tool == "check_text_decisions" and isinstance(text, str) and text.strip():
        kind = str(given.get("kind") or "plan").strip().lower()
        with _open(payload.session) as session:
            _add(session, "asked", [f"{kind}:{digest(text)}"])


def _add(session: dict, name: str, keys: list[str]) -> None:
    known = session.setdefault(name, [])
    known += [key for key in dict.fromkeys(keys) if key not in known]


def _note_check(payload: Payload, tool: str, given: dict) -> None:
    result = None if payload.data.get("error") else _result(payload, payload.result)
    if result is None:
        _note_started(payload, tool, given)
        return
    job = result.get("id")
    job = job if isinstance(job, str) and _JOB.fullmatch(job) else None
    with _open(payload.session) as session:
        jobs, checks = session.setdefault("jobs", {}), session.setdefault("checks", {})
        text = given.get("text")
        if tool == "check_text_decisions":
            if not isinstance(text, str) or not text.strip():
                return
            kind = str(given.get("kind") or "plan").strip().lower()
            key = f"{kind}:{ticket_id(given.get('ticket'))}:{digest(text)}"
            if job:
                # Only the newest job speaks for a text. A late page of an older one is dropped.
                for old_job in [name for name, of in jobs.items() if of == key and name != job]:
                    del jobs[old_job]
                jobs[job] = key
                session.setdefault("exact", {})[key] = [job, _exact(text)]
        elif job and job == given.get("job_id") and job in jobs:
            key = jobs[job]
        else:
            return
        verdict, found = _verdict(result)
        said = result.get("decision_check")
        counts = [said.get("checked"), said.get("total")] if isinstance(said, dict) else []
        before = checks.get(key, {})
        if verdict == "failed":
            old = before.get("found", []) if before.get("job") == job else []
            found = [*old, *(row for row in found if row not in old)]
            checks[key] = {"verdict": verdict, "found": found, "job": job, "counts": counts}
        elif (
            not before
            or before.get("verdict") == "unchecked"
            and job
            # A clean page cannot clear a finding on another page of the same job.
            or verdict == "clean"
            and (before.get("verdict") != "failed" or before.get("job") != job)
            # A new check takes the place of an older clean one before it has finished.
            # A call that returned no job says nothing about the text.
            or tool == "check_text_decisions"
            and job
            and before.get("verdict") == "clean"
            and before.get("job") != job
        ):
            checks[key] = {
                "verdict": verdict,
                "job": job,
                "counts": counts,
                "compared_all": _over(result),
            }


# --- The check's prompt --------------------------------------------------------------------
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
    return digest(session)[:16]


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
        # A new check of a text takes the place of its older ones.
        with _open(payload.session) as session:
            jobs = dict(session.get("jobs", {}))
        for old in _kept(payload.session) - set(jobs):
            drop_prompts(payload.session, old)
    items = (result or {}).get("pending_work")
    item = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
    prompt, work = item.get("prompt"), item.get("work_id")
    if not isinstance(prompt, str) or not isinstance(work, str) or not _WORK.fullmatch(work):
        drop_prompts(payload.session, job)
        return None
    name = f"{_prompt_owner(payload.session)}-{job}-{work}.txt"
    drop_prompts(payload.session, job)
    answer = (
        "Answer it yourself, in this session. It needs no separate judge, helper or delegate. Send "
        "your answer with `complete_text_decision_check`."
    )
    try:
        path = _prompt_folder() / name
        # Private from the first moment. An existing file or link is never written to.
        file = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(file, "w", encoding="utf-8", newline="") as out:
            out.write(prompt)
    except OSError as exc:
        drop_prompts(payload.session, job)  # Perhaps only half of it was written.
        why = str(exc) if exc.errno is None else type(exc).__name__
        return f"The check prompt {work} was not saved to a file: {why}. {answer}"
    return (
        f"The check prompt {work} is in {path}, word for word. Read the whole file and do only "
        f"what it says. {answer} The file is deleted when the check moves on or "
        "your turn ends. Do not copy it."
    )


def _kept(session: str) -> set[str]:
    """The jobs of ``session`` that still have a prompt file."""
    mine = _prompt_owner(session) + "-"
    names = [file.name for file in (_state_folder() / "judge-prompts").glob(mine + "*")]
    return {name[len(mine) :].split("-")[0] for name in names}


# --- A worker's plan report ------------------------------------------------------------------
def _reported(command: str, cwd: str, sent: bool) -> tuple[list[str], str]:
    """The text of each report in ``command``, and why one more cannot be read, or "".

    Once it was ``sent``, its files are as curl read them.
    """
    found, hidden = [], ""
    try:
        for run in runs(command, cwd):
            name = os.path.basename(run.words[0])
            route = any(map(_REPORT.search, run.words))
            if name in _SEND_CLIENTS and route:
                hidden = f"`{name}` is not read here: use `curl`"
            if name != "curl":
                continue
            run.settled = run.settled or sent
            try:
                if route:
                    found.append(_summary(run))
                    given = _curl_parts(run)
                    _refuse_config(run, given)
                    if _several(run) or given.extra:
                        raise Unreadable("its `curl` also sends something that is not read here")
                else:
                    _refuse_hidden_route(run)
            except Unreadable as exc:
                hidden = str(exc)
        if any(_SENDS.search(text) and "/api/agent/report" in text for text in scripts(command)):
            hidden = "a script sends it: use `curl`"
    except Unreadable as exc:
        hidden = str(exc)
    return found, hidden


def _refuse_hidden_route(run: Run) -> None:
    """Raise when this ``curl`` names no report route but could still send a report."""
    given = _curl_parts(run)
    if not given.data and not given.unread:
        return
    _refuse_config(run, given)
    routes = ("/api/agent/report", "/api/agent/report/")
    if any(_could_be(_url_path(url), *routes) for url in given.urls):
        raise Unreadable("its URL is built by the shell")


def _summary(run: Run) -> str:
    """The text of the one report that this ``curl`` sends."""
    data = _curl_parts(run).data
    if len(data) != 1:
        raise Unreadable("it has no single JSON body")
    summary = _get(_loaded(_sent(run, *data[0])), "summary")
    if not isinstance(summary, str) or UNKNOWN in summary:
        raise Unreadable("its summary is built by the shell")
    return summary


def _is_plan(text: str) -> bool:
    return bool(_PLAN.search(text) or _PLAN_LINE.search(text))


def _names_plan(command: str, folder: str) -> bool:
    """Whether a report that cannot be read is a plan, by its command or a file that one names."""
    if _NAMES_PLAN.search(command):
        return True
    for name in dict.fromkeys(_REPORT_FILE.findall(command)):
        with contextlib.suppress(Unreadable):
            text = _read(name, folder)
            if _is_plan(text) or not name.endswith(".md") and _NAMES_PLAN.search(text):
                return True
    return False


def _refuse_report(payload: Payload, cwd: str) -> str | None:
    """Why a plan report must not be sent as it is. Any other report goes on."""
    command = payload.command or ""
    if "/api/agent/report" not in command:
        return None
    folder = payload.command_cwd or cwd
    reports, hidden = _reported(command, folder, sent=False)
    plans = [text for text in reports if _is_plan(text)]
    wrong = [why for text in plans if (why := _lacks(payload, text))]
    if not wrong:
        if not hidden or not (plans or _names_plan(command, folder)):
            return None
        return (
            f"This plan report is refused, because it cannot be read: {hidden}. Write the request "
            "to a file first. Then send that file in a command of its own with `curl -d @<file>`."
        )
    return (
        f"This plan report is refused: {' '.join(wrong)} See `Check your own plan` in the "
        "`create-plan` skill, correct the report and send it again. A true `findings` line, or "
        "`not checked` with its reason, is sent."
    )


def _report_note(payload: Payload, cwd: str) -> str | None:
    """What a sent report lacks if it is a plan. One that links a pull request is not a plan."""
    command = payload.command or ""
    if "/api/agent/report" not in command or re.search(r"/pull/\d", command):
        return None
    reports, hidden = _reported(command, payload.command_cwd or cwd, sent=True)
    lacks = [
        why
        for text in reports
        if not re.search(r"/pull/\d", text) and (why := _lacks(payload, text))
    ]
    notes = []
    if lacks:
        notes.append(
            f"If this report is a plan: {' '.join(lacks)} See `Check your own plan` in the "
            "`create-plan` skill, then report it again."
        )
    if hidden:
        notes.append(
            f"Kory Source cannot read this report: {hidden}. If it is a plan, make sure that it "
            "has a `Plan check:` line. Next time, write the request to a file and send it with "
            "`curl -d @<file>`."
        )
    return " ".join([*notes, "Nothing was refused."]) if notes else None


def _lacks(payload: Payload, text: str) -> str | None:
    heading = _PLAN.search(text)
    # A line inside the plan is the plan's own text, not the report's result.
    line = _RESULT.search(text[: heading.start()] if heading else text)
    if not line:
        return (
            "it has no `Plan check:` line above the plan that says `clean`, `findings` or `not "
            "checked`, so nobody can see whether it was checked."
        )
    said, rest = line.group(1).lower(), line.group(2)
    if said == "not checked" and not re.search(r"[:;(,.-]\s*(?!none compared)[A-Za-z]", rest):
        return "its `Plan check: not checked` line gives no reason."
    checks, results = {}, payload.result is not None
    if payload.session:
        with _open(payload.session) as session:
            checks = session.get("checks", {})
            results = results or session.get("results", False)
    if payload.client == "kory" and not results and not checks and said != "not checked":
        return (  # An older kory CLI. Whoever reads the report would believe the line.
            f"its line says `{said}`, but this CLI gives its hooks no check result, so nothing "
            "here shows that. Say `not checked` with this reason."
        )
    plan = _headed(text)
    if not plan:
        if said == "not checked":
            return None
        return "it has no `## Plan to approve` heading above the plan, so its result cannot be compared."
    check = next(iter(_about(checks, _forms(plan), "plan")), {})
    was = _SAID.get(check.get("verdict", ""), "not checked")
    if said != was:
        return f"its line says `{said}`, but for this exact text the last check here says `{was}`."
    counts = check.get("counts") or []
    if was != "not checked" and all(map(_whole, counts)) and len(counts) == 2:
        given = _COUNTS.search(rest)
        if not given or [int(n) for n in given.groups()] != counts:
            return f"its line must say `{counts[0]} of {counts[1]} decisions compared`."
    return None


# --- Questions ------------------------------------------------------------------
class Question:
    def __init__(self, data: dict):
        self.data = data
        options = _loaded(_get(data, "options", "choices"))
        self.options = options if isinstance(options, list) else []
        self.labels = []
        for option in self.options:
            label = option if isinstance(option, str) else _get(option, "label", "title", "value")
            self.labels.append(label if isinstance(label, str) else "")
        # An owner sees these. Any other key, such as an id, can hold text nobody was shown.
        texts = [text for name in ("question", "prompt") for text in _strings(_get(data, name))]
        self.fields = [*texts, *_strings(_get(data, "header")), *_strings(self.options)]
        self.shown = [block for text in texts for block in _blocks(text)]
        self.tickets = [found for text in texts for found in _split(text)[0]]
        self.unclear = [found.name for found in self.tickets if found.unclear]
        self.hidden = any(map(_blocks, _strings(self.options)))
        self.open_code = any(map(_hides_a_card_line, texts))

    @property
    def names(self) -> list[str]:
        found = [_get(self.data, name) for name in ("id", "question", "header", "prompt")]
        return [name for name in found if isinstance(name, str)]

    def offers(self, *wanted: str) -> bool:
        return any(_label(label) in wanted for label in self.labels)

    @property
    def pick_is_deliberate(self) -> bool:
        """A client may answer for an absent owner with the first or the recommended option."""
        return self.offers(_OFFER, _FILE) and not any(
            _label(label) in (_OFFER, _FILE) and (at == 0 or "recommended" in label.lower())
            for at, label in enumerate(self.labels)
        )


def _label(label: str) -> str:
    return re.sub(r"\s*\(recommended\)\s*$", "", label.strip(), flags=re.I).casefold()


def _inside(rest: str, blocks: list[int]) -> tuple[int, str]:
    """How many of the open ``blocks`` a line goes on with, and the line without their marks."""
    for n, width in enumerate(blocks):
        quote = None if width else _QUOTE.match(rest)
        if not quote and (not width or rest[:width].strip()):
            return n, rest
        rest = rest[quote.end() if quote else width :]
    return len(blocks), rest


def _opened(rest: str, room: int, in_text: bool) -> tuple[list[int], str]:
    """The quotes and list items that start on a line, and the line without their marks."""
    found: list[int] = []
    while len(found) < room:
        if quote := _QUOTE.match(rest):
            found.append(0)
            rest = rest[quote.end() :]
            continue
        item = None if _RULE.fullmatch(rest) else _ITEM.match(rest)
        if not item:
            break
        # In running text, only a list that starts at one and is not empty can begin.
        if in_text and not found and (item.end() == len(rest) or item[1][:-1] not in ("", "1")):
            break
        found.append(item.end() if 0 < len(item[2]) < 5 else item.end(1) + 1)
        rest = rest[found[-1] :]
    return found, rest


def _prose(text: str) -> Iterator[tuple[int, str, bool]]:
    """The start of each line of ``text``, the line, and whether it is outside fenced code.

    As in Markdown, a block ends at its own closing line or with the list item or quote it is
    in. A block that nothing ends goes on to the end of the text.
    """
    at, fence, in_text, empty = 0, "", False, False
    blocks: list[int] = []  # The open quotes, as 0, and list items, as the width of their mark.
    for line in text.splitlines(keepends=True):
        start, at = at, at + len(line)
        kept, rest = _inside(line.expandtabs(4).rstrip(), blocks)
        if fence and kept == len(blocks):
            end = _FENCE_END.fullmatch(rest)
            if end and end[1].startswith(fence):
                fence = ""
            yield start, line, False
            continue
        if empty and not rest and kept == len(blocks):
            kept -= 1  # A list item with nothing in it ends at a blank line.
        same = in_text and kept == len(blocks)
        new, rest = _opened(rest, _NESTED - kept, same)
        mark = _FENCE.match(rest)
        words = bool(rest) and not (mark or _RULE.fullmatch(rest) or _HEADING.match(rest))
        if new or not (in_text and words):  # Else the line goes on with the text above it.
            blocks = blocks[:kept] + new
            in_text = words and not rest.startswith("    ")
        fence = mark[1] if mark else ""
        empty = bool(new and new[-1] and not rest)
        yield start, line, not fence


def _hides_a_card_line(field: str) -> bool:
    """Whether a code block that is never closed holds a line that has a meaning on a card."""
    hidden = False  # In a closed block, the prose after it sets this back.
    for _, line, prose in _prose(f"{field}\n\nend"):
        hidden = not prose and (hidden or _card_line(line))
    return hidden


def _card_line(line: str) -> bool:
    return bool(_SHOWN.match(line) or _END.fullmatch(line) or _NOTE.fullmatch(line.rstrip()))


class Shown(NamedTuple):
    """A text a card shows, with the name in its ``Not checked`` line."""

    name: str
    text: str
    ended: bool  # Another line of the card ends it.
    marked: bool  # Its line says that it is a ticket.

    @property
    def kind(self) -> str:
        return "ticket" if self.marked or self.name.casefold() != "plan" else "plan"

    @property
    def unclear(self) -> bool:
        """Whether its first line can be the ticket's title again, or the start of the body."""
        first = self.text.partition("\n")[0].strip()
        return self.kind == "ticket" and not self.marked and first == self.name


def _split(field: str) -> tuple[list[Shown], list[str]]:
    """Each shown text, and the parts around them."""
    shown: list[Shown] = []
    around = []
    name, marked, start = "", False, 0
    for at, line, prose in _prose(field):
        mark = _SHOWN.match(line) if prose else None
        if not mark and not (name and prose and _END.fullmatch(line)):
            continue
        part = field[start:at]
        if name:
            shown.append(Shown(name, _clean(part), not mark, marked))
        else:
            around.append(part)
        name, start = mark["name"].strip() if mark else "", at + len(line)
        marked = bool(mark and mark["ticket"])
    if name:
        shown.append(Shown(name, _clean(field[start:]), False, marked))
    else:
        around.append(field[start:])
    return shown, around


def _without_notes(text: str) -> str:
    """``text`` without the notes on decisions that are its last lines. Its first line stays."""
    lines = list(_prose(text))
    end = len(text)
    for at, line, prose in reversed(lines[1:]):
        if line.strip():
            if not prose or not _NOTE.fullmatch(line.rstrip()):
                break
            end = at
    return _clean(text[:end])


def _blocks(field: str) -> list[tuple[str, str, str]]:
    """The name, text and kind of each text ``field`` shows under its own ``Not checked`` line.

    Notes on decisions at the end can belong to the text or to the question. The owner saw
    the text both ways, so it counts with and without them. A ticket counts only with the
    title in that line and all the text below it as its body. A text that is unclear about
    its title does not count.
    """
    found = []
    for shown in _split(field)[0]:
        name, text = shown.name, shown.text
        if shown.unclear:
            continue
        forms = [text]
        if not shown.ended and (rest := _without_notes(text)) != text:
            forms.append(rest)
        if shown.kind == "ticket":
            forms = [ticket_text(name, form) for form in forms]
        found += [(name, form, shown.kind) for form in forms]
    return found


def questions(payload: Payload) -> list[Question]:
    asked = _loaded(_get(payload.input, "questions"))
    if not isinstance(asked, list):
        asked = [payload.input]
    found = [Question(item) for item in asked if isinstance(item, dict)]
    return [question for question in found if question.options]


def _answers(result: object, question: Question, only: bool) -> list[str]:
    """What was answered to ``question``: Claude Code maps its text, Codex its id."""
    result = _loaded(result)
    if isinstance(result, list):
        return next((a for item in result if (a := _answers(item, question, only))), [])
    if not isinstance(result, dict):
        return []
    answers = _loaded(result.get("answers"))
    if not isinstance(answers, dict):
        nested = ("structuredContent", "content", "text", "result", "output")
        return next((a for k in nested if (a := _answers(result.get(k), question, only))), [])
    value = next((answers[name] for name in question.names if name in answers), None)
    if value is None and only and len(answers) == 1:
        value = next(iter(answers.values()))
    return list(_strings(value))


def _said_with(value: object, depth: int = 0) -> Iterator[str]:
    """Every text of a result except the questions it repeats. An error counts as no owner."""
    value = _loaded(value)
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        if depth > 8 or value.get("isError") or value.get("is_error"):
            yield "not the owner"
            return
        for key, item in value.items():
            if key != "questions":
                yield from _said_with(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from _said_with(item, depth + 1)


def _picked(payload: Payload) -> list[tuple[str, str]]:
    """The kind and text of each text the owner picked to file."""
    asked = [question for question in questions(payload) if question.shown]
    if not asked or payload.data.get("error"):
        return []
    result = _loaded(payload.result)
    # The names of the answers repeat the question, which may quote anything.
    if any(_NOT_OWNER.search(text) for text in _said_with(result)):
        return []
    texts = []
    only = len(questions(payload)) == 1
    for question in asked:
        answer = [a for a in _answers(result, question, only) if not a.startswith("user_note:")]
        approves = len(answer) == 1 and _label(answer[0]) in (_OFFER, _FILE)
        if approves and question.pick_is_deliberate and question.offers(_label(answer[0])):
            texts += [(kind, text) for _, text, kind in question.shown]
    return texts


# --- Where is the plan of a Create EPIC offer? ------------------------------------
def _headed(text: str) -> str | None:
    found = _PLAN.search(text)
    return _clean(text[found.start() :]) if found else None


def _forms(text: str) -> list[str]:
    """The text, and the text without a bare ``Plan to approve`` heading above it."""
    first, _, rest = _clean(text).partition("\n")
    bare = re.fullmatch(r"#{1,6}[ \t]+Plan to approve[ \t]*:?[ \t]*", first, re.I)
    return [text, rest] if bare and rest.strip() else [text]


def _read(path: str, folder: str) -> str:
    try:
        return Path(folder, os.path.expanduser(path)).read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        raise Unreadable(f"the file {path} cannot be read ({type(exc).__name__})") from None


def _named_files(fields: list[str], folder: str) -> list[tuple[str, str]]:
    text = "\n".join(fields)
    if links := list(dict.fromkeys(_PREVIEW.findall(text))):
        root = os.environ.get("KORY_CODE_ROOT")
        if not root:
            raise Unreadable("the linked plan cannot be found from here: name the file's full path")
        paths = [os.path.join(root, "mocks", *link) for link in links]
        return [(os.path.basename(path), _read(path, folder)) for path in paths]
    names = dict.fromkeys(_PLAN_FILE.findall(text))
    found = [n for n in names if os.path.isfile(os.path.join(folder, os.path.expanduser(n)))]
    return [(name, _read(name, folder)) for name in found]


def _said(entry: dict) -> tuple[str, str]:
    """Who one transcript line is from, and its text. A tool result is from nobody."""
    message = entry.get("message") or entry.get("payload") or entry
    if not isinstance(message, dict):
        return "", ""
    content = message.get("content")
    parts = content if isinstance(content, list) else [{"type": "text", "text": content}]
    kinds = ("text", "output_text", "input_text")
    texts = [
        part["text"]
        for part in parts
        if isinstance(part, dict)
        and part.get("type") in kinds
        and isinstance(part.get("text"), str)
    ]
    role = message.get("role") if texts and not entry.get("isMeta") else ""
    return (role if role in ("user", "assistant") else ""), "\n\n".join(texts)


def _reply(payload: Payload) -> str:
    """This turn's reply, or nothing when the transcript has not caught up with this call.

    Claude Code runs the hook before it writes the message that holds the call.
    An older plan of the same turn must not pass for the one just shown.
    """
    path = payload.data.get("transcript_path")
    call = payload.data.get("tool_use_id")
    if not isinstance(path, str) or not isinstance(call, str) or not call:
        return ""
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    texts: list[str] = []
    seen = False
    for line in reversed(lines):
        seen = seen or f'"{call}"' in line
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        who, text = _said(entry) if isinstance(entry, dict) else ("", "")
        if who == "user":
            break
        if who:
            texts.append(text)
    return "\n\n".join(reversed(texts)) if seen else ""


def _plans(payload: Payload, question: Question, only: bool) -> list[tuple[str, str]]:
    """The name and text of each plan one offer is about.

    It is in the question, in a file the question names, or in the reply when this is
    the ``only`` offer. A reply does not say which of two offers it is for. A file that only
    the text of a plan names is not a plan.
    """
    fields = [part for field in question.fields for part in _split(field)[1]]
    inline = [("the plan", plan) for field in fields if (plan := _headed(field))]
    fields = [_PLAN.split(field, maxsplit=1)[0] for field in fields]
    folder = payload.cwd or os.getcwd()
    if found := inline + _named_files(fields, folder):
        return found
    reply = _reply(payload) if only else ""
    if _PREVIEW.search(reply):
        return _named_files([reply], folder)
    plan = _headed(reply)
    return [("the plan", plan)] if plan else []


# --- Which tickets does a shell command file? ----------------------------------
# The name, the checked text and the parent ticket, which is "" when the request names none.
Filed = tuple[str, str, str]


def _entries(body: dict) -> list[Filed]:
    """The name, checked text and parent of each ticket in one request to the tickets route."""

    def one(data: object) -> Filed:
        if not isinstance(data, dict):
            raise Unreadable("a ticket in it is not an object")
        words, more = data.get("body"), data.get("description")
        if words and more and words != more:
            raise Unreadable("a ticket in it has a body and a different description")
        words = words or more
        text = ticket_text(data.get("title"), words)
        parent = ticket_id(data.get("parentId")) or ticket_id(body.get("parentId"))
        return str(data["title"]).strip(), text, parent

    children = body.get("children")
    if children is not None and not isinstance(children, list):
        raise Unreadable("its children are not a list")
    epic = [one(body["epic"])] if isinstance(body.get("epic"), dict) else []
    own = ("title", "body", "description")
    if children is None and not epic or any(body.get(key) for key in own):
        epic.append(one(body))
    return epic + [one(child) for child in children or []]


def _request(raw: str, route: str) -> list[Filed]:
    try:
        body = json.loads(raw)
    except ValueError:
        raise Unreadable("its body is not JSON that can be read before the shell runs") from None
    if not isinstance(body, dict):
        raise Unreadable("its body is not an object")
    if "createEpic" in body:
        epic = body["createEpic"]
        if not isinstance(epic, dict):
            raise Unreadable("createEpic is not an object")
        return _entries({"children": [], **epic, "title": epic.get("title")})
    if route != "tickets":
        return []
    words = ("title", "body", "description", "children", "epic")
    if body.get("retry") is not None and not any(body.get(key) for key in words):
        return []  # Sends no text of its own.
    return _entries(body)


def _url_path(url: str) -> str:
    """The path of ``url``. It starts with ``UNKNOWN`` when the shell builds its host."""
    url = re.sub(r"\{[^{}]*\}", UNKNOWN, url)  # curl fills in {a,b} itself.
    scheme, mark, rest = url.partition("://")
    host, slash, path = (rest if mark else scheme).partition("/")
    path = unquote(re.split(r"[?#]", slash + path)[0])
    path = re.sub(r"\[[^\[\]]*\]", UNKNOWN, path)
    path = normpath(path) if path else ""
    return (UNKNOWN if UNKNOWN in host else "") + path


def _could_be(path: str, *routes: str) -> bool:
    """Whether the shell could still make ``path`` one of ``routes``."""
    pattern = ".*".join(map(re.escape, path.split(UNKNOWN)))
    return UNKNOWN in path and any(re.fullmatch(pattern, route) for route in routes)


def _route(url: str) -> tuple[str, bool]:
    """The ticket route ``url`` names, or "", and whether the shell could still make it one."""
    path = _url_path(url)
    if found := _ROUTE.search(path):
        return found.group(1), False
    return "", _could_be(path, "/api/agent/ticket", "/api/agent/tickets", "/api/agent/tickets/")


def _sent(run: Run, name: str, value: str) -> str:
    """What one data option of ``curl`` sends."""
    if not value.startswith("@") or name == "--data-raw":
        return value
    return run.stdin_text() if value == "@-" else run.file(value[1:])


def _several(run: Run) -> bool:
    """Whether one ``curl`` makes separate requests: ``--next``, or ``-:`` for short."""
    for word in run.words:
        if word == "--next":
            return True
        if re.match(r"-[^-]", word):
            # The rest of a word is the value of the first option that takes one.
            flags = itertools.takewhile(lambda letter: letter not in _CURL_VALUES, word[1:])
            if ":" in flags:
                return True
    return False


def _hidden(run: Run, data: list[tuple[str, str]], config: bool) -> list[Filed]:
    """What ``curl`` files when only the shell knows its URL: nothing, unless its body could."""
    why = "its URL is built by the shell"
    split = _several(run) or any(name == "--json" for name, _ in data)
    if config or len(data) > 1 and split:
        raise Unreadable(why)
    # curl joins several values with "&". An encoded one is never JSON.
    raw = "&".join(_sent(run, n, v) if n != "--data-urlencode" else "=" for n, v in data)
    try:
        body = json.loads(raw)
    except ValueError:
        if raw.lstrip().startswith(("{", UNKNOWN)) and UNKNOWN in raw:
            raise Unreadable(f"{why}, and so is its body") from None
        return []  # The ticket routes take only JSON.
    if not isinstance(body, dict) or not any(body.get(word) for word in _TICKET_WORDS):
        return []
    try:
        return _request(raw, "tickets")
    except Unreadable as exc:
        raise Unreadable(
            f"{why} and its body can be a ticket, but {exc}. If it files none, write the URL out"
        ) from None


def _config_sends(run: Run, path: str) -> bool:
    """Whether a config file of ``curl`` has any option that is not known to be harmless."""
    try:
        text = run.file(path)
    except Unreadable as exc:
        raise Unreadable(f"its config file can add a request, and {exc}") from None
    lines = [line.strip() for line in text.split("\n")]
    return not all(_CURL_HARMLESS.match(line) for line in lines if line and line[0] != "#")


class CurlParts(NamedTuple):
    urls: list[str]
    data: list[tuple[str, str]]
    method: str
    extra: bool  # It sends something that is not read here, such as a form.
    config: bool
    configs: list[str]

    @property
    def unread(self) -> bool:
        return self.extra or bool(self.configs)


def _curl_parts(run: Run) -> CurlParts:
    """What the options of one ``curl`` say."""
    urls, data, method, extra, config = [], [], "", False, False
    configs = []
    args = iter(run.words[1:])
    for arg in args:
        if arg.startswith("--"):
            name, given, value = arg.partition("=")
            if name in ("--json", "--url", "--request") or name.startswith("--data"):
                value = value if given else next(args, "")
                if name == "--url":
                    urls.append(value)
                elif name == "--request":
                    method = value
                else:
                    data.append((name, value))
            elif name.startswith(("--form", "--config", "--upload-file", "--expand-")):
                extra = extra or name != "--config"
                config = config or not name.startswith("--form")
                value = value if given else next(args, "")
                urls += [UNKNOWN] if name == "--expand-url" else []
                configs += [value] if name == "--config" else []
            elif not given and _CURL_LONG.fullmatch(name):
                next(args, "")
        elif arg.startswith("-") and len(arg) > 1:
            for at, letter in enumerate(arg[1:], 2):
                if letter in _CURL_VALUES:
                    value = arg[at:] or next(args, "")
                    if letter == "d":
                        data.append(("--data", value))
                    elif letter == "X":
                        method = value
                    extra = extra or letter in "FT"
                    config = config or letter in "KT"
                    configs += [value] if letter == "K" else []
                    break
        else:
            urls.append(arg)
    return CurlParts(urls, data, method, extra, config, configs)


def _refuse_config(run: Run, given: CurlParts) -> None:
    """Raise when a config file of this ``curl`` could hold a URL or a body."""
    later = given.configs and _several(run)
    alone = given.config and not given.urls
    if alone or later or any(_config_sends(run, path) for path in given.configs):
        raise Unreadable("its URL or body is in a config file")


def _curl(run: Run) -> list[Filed]:
    """What one ``curl`` posts to a ticket route."""
    given = _curl_parts(run)
    _refuse_config(run, given)
    urls, data, method, _, config, _ = given
    unread = given.unread
    found = [_route(url) for url in urls]
    routes = [route for route, _ in found if route]
    maybe = any(maybe for _, maybe in found)
    if not routes and not maybe:
        return []
    if not data and not unread and method.upper() in ("", "GET", "HEAD"):
        return []
    if not routes:
        return _hidden(run, data, config)
    if unread or len(data) != 1 or data[0][0] == "--data-urlencode":
        raise Unreadable("its body is not one JSON value")
    # curl sends the one body to every URL.
    if maybe and "tickets" not in routes:
        return _hidden(run, data, config)
    return _request(_sent(run, *data[0]), "tickets" if "tickets" in routes else "ticket")


_GQL = re.compile(
    r'\s*(?:(?P<note>#[^\n\r]*)|"""(?P<block>(?:\\"""|[\s\S])*?)"""|(?P<text>"(?:\\.|[^"\\\n])*")|\$(?P<var>\w+)'
    r"|(?P<mark>[{}\[\]():])|(?P<word>[^\s,{}\[\]():\"#]+)),?"
)


def _graphql(tokens: list[tuple[str, str]], names: dict) -> object:
    """The GraphQL value at the start of ``tokens``, with each variable filled in."""
    if not tokens:
        raise Unreadable("the mutation is not complete")
    kind, value = tokens.pop(0)
    if kind == "var":
        if value not in names:
            raise Unreadable(f"the variable ${value} has no value that can be read")
        return names[value]
    if kind == "block":
        return value.replace('\\"""', '"""')
    if kind == "text":
        return json.loads(value)
    if (kind, value) == ("mark", "["):
        items = []
        while tokens and tokens[0] != ("mark", "]"):
            items.append(_graphql(tokens, names))
        tokens[:1] = []
        return items
    if (kind, value) in (("mark", "{"), ("mark", "(")):
        fields = {}
        while tokens and tokens[0][1] not in ("}", ")"):
            key = tokens.pop(0)[1]
            if not tokens or tokens.pop(0) != ("mark", ":"):
                raise Unreadable("the mutation cannot be read")
            fields[key] = _graphql(tokens, names)
        tokens[:1] = []
        return fields
    return None  # A number, a name or true: never a title or a body.


def _linear_api(run: Run, words: list[str]) -> list[Filed]:
    query, names = "", {}
    args = iter(words)
    for arg in args:
        name, given, value = arg.partition("=")
        if name in ("--variable", "--variables-json"):
            value = value if given else next(args, "")
            if name == "--variable":
                key, _, word = value.partition("=")
                names[key] = run.file(word[1:]) if word.startswith("@") else _loaded(word)
            else:
                loaded = _loaded(value)
                if not isinstance(loaded, dict):
                    raise Unreadable("its variables are not JSON that can be read")
                names.update(loaded)
        elif not arg.startswith("-") and (not query or "{" in arg):
            query = arg
    query = query or run.stdin_text()
    # A comment or a string that names the mutation calls nothing.
    read = [
        (str(token.lastgroup), str(token.group(str(token.lastgroup))))
        for token in _GQL.finditer(query)
        if token.lastgroup != "note"
    ]
    calls = [
        at for at, (kind, word) in enumerate(read) if kind == "word" and _MUTATION.search(word)
    ]
    if UNKNOWN in query and not calls:
        raise Unreadable("its query is built by the shell")
    found = []
    for at in calls:
        tokens = read[at + 1 :]
        if tokens[:1] != [("mark", "(")]:
            continue  # The name of the operation, not the call.
        given = _graphql(tokens, names)
        given = _loaded(given.get("input", given)) if isinstance(given, dict) else given
        issues = given.get("issues", [given]) if isinstance(given, dict) else given
        if not isinstance(issues, list) or not issues:
            raise Unreadable("the mutation's issues cannot be read")
        for issue in issues:
            if not isinstance(issue, dict) or issue.get("descriptionData"):
                raise Unreadable("the mutation's title and description cannot be read")
            text = ticket_text(issue.get("title"), issue.get("description"))
            found.append((str(issue["title"]).strip(), text, ticket_id(issue.get("parentId"))))
    if calls and not found:
        raise Unreadable("the mutation cannot be read")
    return found


def _linear_create(run: Run, words: list[str]) -> list[Filed]:
    if {"-h", "--help"} & set(words):
        return []
    title = body = parent = None
    args = iter(words)
    for arg in args:
        name, given, value = arg.partition("=")
        if name in ("-t", "--title", "-d", "--description", "--description-file"):
            value = value if given else next(args, "")
            if name in ("-t", "--title"):
                title = value
            else:
                body = run.file(value) if name.endswith("-file") else value
        elif name in ("-p", "--parent"):
            parent = value if given else next(args, "")
        elif re.match(r"-p\S", arg):
            parent = arg[2:]
        elif re.match(r"-[td]\S", arg):
            title, body = (arg[2:], body) if arg[1] == "t" else (title, arg[2:])
    return [(str(title).strip(), ticket_text(title, body), ticket_id(parent))]


def filings(command: str, cwd: str) -> list[Filed]:
    """The name, text and parent of every ticket ``command`` files. Raises when one cannot be read."""
    found = []
    for run in runs(command, cwd):
        name, words = os.path.basename(run.words[0]), run.words[1:]
        if name == "curl":
            found += _curl(run)
        elif name == "linear":
            plain = [at for at, word in enumerate(words) if not word.startswith("-")]
            for at in plain[:2]:  # A global option may take a value before the subcommand.
                if words[at] in ("issue", "i") and words[at + 1 : at + 2] == ["create"]:
                    found += _linear_create(run, words[at + 2 :])
                    break
                if words[at] == "api":
                    found += _linear_api(run, words[at + 1 :])
                    break
        elif name in _SEND_CLIENTS:
            sends = any(re.match(r"--(?:post|body|method|raw)|POST$", word) for word in words)
            for route, maybe in map(_route, words):
                if route == "tickets" or route and "createEpic" in command or maybe and sends:
                    raise Unreadable(f"`{name}` is not read here: use `curl`")
        elif name in SHELLS | {"eval"}:
            raise Unreadable("it runs too many shells inside each other")
    texts = (_JOINED.sub("", unquote(script)) for script in scripts(command))
    if any(_SENDS.search(text) and _IN_SCRIPT.search(text) for text in texts):
        raise Unreadable("a script sends it: use `curl` or `linear issue create` directly")
    return found


# --- A message to a worker --------------------------------------------------------
def _is_command(text: str) -> bool:
    """Whether the whole message is the relay's exact ship or plan approval command."""
    if _SHIPS.fullmatch(text.strip()):
        return True
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[:1] == [_APPROVES] and all(x.startswith("Investigated:") for x in lines[1:])


def _worker(url: str) -> tuple[str, bool]:
    """The worker whose message route ``url`` names, or "", and whether the shell could make it one."""
    path = _url_path(url)
    if found := _MESSAGE.search(path):
        return found.group(1), False
    named = re.search(r"/([A-Za-z0-9-]+)/message$", path)
    return "", _could_be(path, f"/api/agent/sessions/{named.group(1) if named else 'x'}/message")


def _message(raw: str) -> str:
    """The words the relay takes from one request body, or "" when it refuses the body itself."""
    try:
        body = json.loads(raw)
    except ValueError:
        raise Unreadable("its body is not JSON that can be read before the shell runs") from None
    if not isinstance(body, dict):
        return ""
    text = body["message"] if "message" in body else body.get("prompt")
    if not isinstance(text, str) or not text.strip():
        return ""
    if UNKNOWN in text:
        raise Unreadable("its text is built by the shell")
    return text


class Message(NamedTuple):
    worker: str
    text: str
    repeats: bool


def _messages(command: str, cwd: str) -> list[Message]:
    """Every message ``command`` sends, except the exact commands."""
    try:
        found = runs(command, cwd)
    except Unreadable:
        if _NAMES_MESSAGE.search(command):
            raise
        return []  # ``filings`` gives the reason.
    sent = []
    for run in found:
        name = os.path.basename(run.words[0])
        if name in _SEND_CLIENTS and any(_worker(word)[0] for word in run.words[1:]):
            raise Unreadable(f"`{name}` is not read here: use `curl`")
        if name != "curl":
            continue
        given = _curl_parts(run)
        targets = [_worker(url) for url in given.urls]
        workers = [worker for worker, _ in targets if worker]
        if any(maybe for _, maybe in targets):
            _refuse_hidden_message(run, given)
        if not workers:
            continue
        if not given.data and not given.unread:
            continue
        _refuse_config(run, given)
        if given.extra or len(given.data) != 1 or given.data[0][0] == "--data-urlencode":
            raise Unreadable("its body is not one JSON value")
        text = _message(_sent(run, *given.data[0]))
        if text and not _is_command(text):
            sent += [Message(worker, text, _repeats(run, given)) for worker in workers]
    texts = (_JOINED.sub("", unquote(script)) for script in scripts(command))
    if any(_SENDS.search(text) and _NAMES_MESSAGE.search(text) for text in texts):
        raise Unreadable("a script sends it: use `curl` directly")
    return sent


def _refuse_hidden_message(run: Run, given: CurlParts) -> None:
    """Raise when only the shell knows the URL and the body could be words for a worker."""
    try:
        texts = [_message(_sent(run, name, value)) for name, value in given.data]
    except Unreadable:
        return  # ``filings`` reads the same request, and refuses a body that it cannot read.
    if any(text and not _is_command(text) for text in texts):
        raise Unreadable(
            "its URL is built by the shell. If it does not go to a worker, write the URL out"
        )


def _repeats(run: Run, given: CurlParts) -> bool:
    """Whether this ``curl`` could send its message more than once. A check counts for one send."""
    lines = [line for path in given.configs for line in run.file(path).split("\n")]
    options = [word for word in run.words[1:] if word.startswith("--")]
    return run.repeats or any(map(_RETRIES.match, options + lines))


def _message_gap(session: dict, sent: Message, ticket: str, used: list[str]) -> tuple[str, str]:
    """Why no clean check speaks for this send, or "", and the key under which to ask for one."""
    key = f"plan:{digest(sent.text)}"
    checks = _about(session.get("checks", {}), [sent.text], "plan")
    own = session.get("checks", {}).get(f"plan:{ticket}:{digest(sent.text)}") if ticket else None
    if not checks:
        return "no check of it was started", key
    if not ticket:
        return "the hook has not seen the worker's ticket", key
    if not own:
        return "its check names another ticket", key
    job = own.get("job")
    if own.get("verdict") != "clean" or not job:
        return "its check did not finish", ""
    if session.get("exact", {}).get(f"plan:{ticket}:{digest(sent.text)}") != [
        job,
        _exact(sent.text),
    ]:
        return "its check read other blank space or line ends", key
    if job in used:
        return "its check was used for an earlier send", f"used:{job}"
    used.append(job)
    return ("the command can send it more than once", f"used:{job}") if sent.repeats else ("", "")


def _message_finding(session: dict, text: str, ticket: str) -> dict | None:
    """The check that found a problem in this text, also one that did not finish."""
    checks = session.get("checks", {})
    own = checks.get(f"plan:{ticket}:{digest(text)}", {}) if ticket else {}
    if own.get("verdict") in ("failed", "clean"):
        return own if own["verdict"] == "failed" else None
    found = _about(checks, [text], "plan")
    return next((check for check in found if check.get("verdict") == "failed"), None)


def _refuse_message(payload: Payload, cwd: str) -> str | None:
    """Why a message to a worker must not be sent now, or None.

    Only a finding holds it. For a gap the hook asks once, and then the message goes on with a
    line in the log.
    """
    if not payload.session:
        return None  # Nothing can remember a check or that the hook asked for one.
    command = payload.command or ""
    try:
        sent = _messages(command, payload.command_cwd or cwd)
    except Unreadable as exc:
        return _refuse_unread(payload, command, str(exc))
    if not sent:
        return None
    lines, asks, gaps = [], [], []
    with _open(payload.session) as session:
        tickets, asked = session.get("workers", {}), session.get("asked", [])
        used = list(session.get("sent", []))
        for one in sent:
            name = "a worker" if UNKNOWN in one.worker else f"worker {one.worker}"
            ticket = tickets.get(one.worker, "")
            if check := _message_finding(session, one.text, ticket):
                lines.append(f"- {name}: the check found a problem")
                lines += [_finding(row, one.text) for row in check.get("found", [])[:_FINDINGS]]
                continue
            why, key = _message_gap(session, one, ticket, used)
            if why and key and key not in asked:
                asks.append((name, why, key))
            elif why:
                gaps.append((name, why))
        if not lines and not asks:
            session["sent"] = used
        _add(session, "asked", [key for _, _, key in asks])
    if lines:
        return "\n".join(["This message to a worker is refused:", *lines, HOW_TO_CORRECT])
    if asks:
        rows = [f"- {name}: {why}" for name, why, _ in asks]
        head = "This message to a worker has no clean check yet:"
        return "\n".join([head, *rows, HOW_TO_CHECK_A_MESSAGE, HOW_TO_SHOW_THE_TICKET])
    for name, why in gaps:
        _log_gap(payload, f"A message to {name} went on without a clean check: {why}.")
    return None


def _refuse_unread(payload: Payload, command: str, why: str) -> str | None:
    """The same for a message that the hook cannot read, so it cannot look for its check."""
    key = f"command:{digest(command)}"
    with _open(payload.session) as session:
        checks = session.get("checks", {}).items()
        known = any(k.startswith("plan:") and c.get("verdict") == "failed" for k, c in checks)
        if not known and key in session.get("asked", []):
            _log_gap(payload, "A message to a worker went on: the hook could not read it.")
            return None
        _add(session, "asked", [key])
    after = (
        "A check in this session found a problem, and the hook cannot see whether this is that text."
        if known
        else HOW_TO_GO_ON
    )
    return (
        f"This message to a worker cannot be read: {why}. {HOW_TO_SEND_A_MESSAGE}An exact "
        f"`/ship-pr <PR URL>` or `/approve-plan` needs no check. {after}"
    )


def _log_gap(payload: Payload, note: str) -> None:
    with contextlib.suppress(OSError):  # The message may go on without its note.
        log(payload, "text_checks", note)


def _note_workers(payload: Payload, cwd: str) -> None:
    """Note the ticket of each worker in the relay's own answer to one plain request."""
    command = payload.command or ""
    if "/api/agent/sessions" not in command or payload.data.get("error"):
        return
    if not _lists_workers(command, payload.command_cwd or cwd):
        return
    if rows := dict(_worker_rows(payload.result)):
        with _open(payload.session) as session:
            session.setdefault("workers", {}).update(rows)


def _lists_workers(command: str, cwd: str) -> bool:
    """Whether ``command`` only asks this relay for workers, or starts one, and shows the answer."""
    port = os.environ.get(_PORT, "")
    port = port if port.isdecimal() else "0"
    text = _NAMES_PORT.sub(port, command)
    found = parse(text, {"HOME": os.path.expanduser("~"), "PWD": cwd})
    # An assignment or a redirect of the input could put another answer in place of the relay's.
    odd = any(one.opened or one.stdin or one.group or one.in_block for one in found)
    if not 1 <= len(found) <= 2 or odd:
        return False
    first, *then = found
    if not first.words or first.words[0] != "curl" or first.before:
        return False
    given = _curl_parts(Run(first.words, "", cwd, True, True))
    relay = _WORKERS.fullmatch(given.urls[0]) if len(given.urls) == 1 else None
    if given.unread or not relay or relay[1] != port:
        return False
    if not then:
        return True
    name, *args = then[0].words or [""]
    args = [arg for arg in args if not re.fullmatch(r"-[cMrS]+", arg)]
    kept = len(args) == 1 and re.sub(r"\s", "", args[0]) in _WORKER_FILTERS
    return name == "jq" and then[0].before == "|" and kept


def _worker_rows(value: object, depth: int = 0) -> Iterator[tuple[str, str]]:
    """The id and ticket of each worker in a tool result, in whatever shape the client has it."""
    value = _loaded(value)
    if depth > 8:
        return
    if isinstance(value, str):
        # Some clients put lines of their own above the output.
        for start in re.finditer(r"^(?=[\[{])", value, re.M):
            with contextlib.suppress(ValueError, RecursionError):
                yield from _worker_rows(
                    json.JSONDecoder().raw_decode(value, start.end())[0], depth + 1
                )
                return
    elif isinstance(value, list):
        for item in value:
            yield from _worker_rows(item, depth + 1)
    elif isinstance(value, dict) and not (value.get("isError") or value.get("is_error")):
        if isinstance(value.get("id"), str) and "ticket" in value:
            ticket = value["ticket"]
            yield value["id"], ticket_id(ticket.get("id") if isinstance(ticket, dict) else ticket)
            return
        for name in (
            "sessions",
            "structuredContent",
            "content",
            "text",
            "result",
            "output",
            "stdout",
            "Ok",
        ):
            yield from _worker_rows(value.get(name), depth + 1)


# --- The gate -------------------------------------------------------------------
def _clause(text: str, key: str, size: int) -> str:
    """The part of ``text`` with this hash. State keeps no wording, so it is found again here."""
    text = _clean(text)
    starts = range(len(text) - size + 1) if size else ()
    return next((text[at : at + size] for at in starts if digest(text[at : at + size]) == key), "")


def _finding(row: list, text: str) -> str:
    relation, decision, key, size = row
    clause = _clause(text, key, size)
    ours = f'"{clause}"' if clause else "the text"
    if relation == "cites":
        return f"  - {ours} cites the agent record {decision} as a requirement. An agent wrote it."
    if relation == "unrequested":
        return f"  - {ours} is work that the owner's request {decision} does not ask for."
    return f"  - {ours} {relation} the decision {decision}."


def _refusal(action: str, open_texts: list[tuple[str, str, dict]]) -> str:
    failed = any(check for _, _, check in open_texts)
    why = "A Kory Source check found a problem" if failed else "No Kory Source check was started"
    lines = [f"{action} is refused. {why}:"]
    for name, text, check in open_texts:
        lines.append(f"- {name}: {'the check found a problem' if check else 'not checked'}")
        lines += [_finding(row, text) for row in check.get("found", [])[:_FINDINGS]]
    if failed:
        lines.append(
            "Read each named decision. Fix the text and check it again, or ask the owner one "
            "question that names both sides. That question must not offer `Create EPIC`."
        )
    if not all(check for _, _, check in open_texts):
        lines += [HOW_TO_CHECK, HOW_TO_GO_ON]
    return "\n".join(lines)


def _found(payload: Payload, texts: list, kind: str) -> list:
    """The texts in which the last check as this ``kind`` found a problem, each with that check."""
    if not payload.session:
        return []
    with _open(payload.session) as session:
        checks = session.get("checks", {})
    return [row for row in _with_checks(checks, texts, kind) if row[2].get("verdict") == "failed"]


def _with_checks(checks: dict, texts: list, kind: str) -> list[tuple[str, str, dict]]:
    """Each text with the check that speaks for it: a finding first, then a clean one."""
    rows = []
    for name, text, *parent in texts:
        known = _about(checks, _forms(text) if kind == "plan" else [text], kind, *parent)
        order = {"failed": 0, "clean": 1}
        best = min(known, key=lambda check: order.get(check.get("verdict"), 2), default={})
        rows.append((name, text, best))
    return rows


def _open_texts(payload: Payload, texts: list, kind: str) -> list[tuple[str, str, dict]]:
    """The texts that may not go on: each with a finding, and one to check that never was.

    The hook asks for a check of a text once. After that, and after any check that did not
    finish, the text goes on with a line in the log.
    """
    if not payload.session:
        return []  # Nothing can remember a check or that the hook asked for one.
    gaps, open_texts = [], []
    with _open(payload.session) as session:
        picked, asked = session.get("picked", []), session.get("asked", [])
        for name, text, check in _with_checks(session.get("checks", {}), texts, kind):
            keys = [f"{kind}:{digest(f)}" for f in (_forms(text) if kind == "plan" else [text])]
            # A pick saved by an earlier release names no kind.
            old = [key.partition(":")[2] for key in keys]
            verdict = check.get("verdict")
            if verdict == "failed":
                open_texts.append((name, text, check))
            elif verdict == "clean" or {*keys, *old} & set(picked):
                continue
            elif check or set(keys) & set(asked):
                gaps.append((text, check))
            else:
                open_texts.append((name, text, {}))
                _add(session, "asked", keys)
    for text, check in gaps if not open_texts else []:
        how = "no finished check"
        if check.get("compared_all"):
            how = "{} of {} decisions compared, no finding".format(*check["counts"])
        note = f"The {kind} {digest(text)[:12]} went on not checked: {how}."
        with contextlib.suppress(OSError):  # The text may go on without its note.
            log(payload, "text_checks", note)
    return open_texts


def _needs_no_question(payload: Payload, asked: list[Question]) -> bool:
    """Whether a check of every shown ticket is over with no finding, so that it just files.

    The card can leave out the ticket's title. With no end line, it can go on with words of
    its own below the ticket.
    """
    shown = [
        ([*([] if it.marked else [it.text]), f"{it.name}\n\n{it.text}"], it.ended)
        for question in asked
        for it in question.tickets
    ]
    if not payload.session or not shown:
        return False
    with _open(payload.session) as session:
        checks = session.get("checks", {})
    over = {
        key.rpartition(":")[2]
        for key, check in checks.items()
        if key.startswith("ticket:")
        and (check.get("compared_all") or check.get("verdict") == "clean")
        if check.get("verdict") != "failed"
    }
    return all(
        any(over & ({digest(text)} if ended else _starts(text)) for text in forms)
        for forms, ended in shown
    )


def _starts(text: str) -> set[str]:
    """The digest of each run of whole lines from the start of ``text``."""
    found, read = set(), hashlib.sha256()
    for line in _clean(text).splitlines(keepends=True):
        if line.strip():
            here = read.copy()
            here.update(line.rstrip().encode("utf-8", "replace"))
            found.add(here.hexdigest())
        read.update(line.encode("utf-8", "replace"))
    return found


def _check_questions(payload: Payload) -> str | None:
    asked = questions(payload)
    offering = [question for question in asked if question.offers(_OFFER)]
    showing = [q for q in asked if q.shown or q.unclear or q.offers(_FILE)]
    if not offering and not showing:
        return None
    if _get(payload.input, "answers"):
        return "Only the owner answers this question. Ask it with no `answers` in it."
    action = "This `Create EPIC` offer" if offering else "This question"
    if any(q.open_code for q in (*offering, *showing)):
        return (
            f"{action} is refused. A code block in it is never closed, so a line that starts or "
            "ends a text, or a note below it, is shown as code. Close the code block and ask again."
        )
    if showing:
        if payload.client == "kory":
            return f"{action} is refused. {NO_PICK}"
        blocks = [block for question in showing for block in question.shown]
        bad = [
            row
            for of in ("plan", "ticket")
            for row in _found(payload, [block[:2] for block in blocks if block[2] == of], of)
        ]
        if bad:
            return _refusal(action, bad)
        if not offering and _needs_no_question(payload, showing):
            return (
                f"{action} is refused, because nobody has to answer it. The check of this text is "
                "over and found no conflict. File the ticket now, with that exact text and parent. "
                "The hook writes down that it was not checked. If you changed either, check it again."
            )
        if unclear := [name for q in showing for name in q.unclear]:
            return (
                f"{action} is refused. The text of the ticket {unclear[0]!r} starts with its title, so "
                "the owner cannot tell whether that line is a part of the body. Show the ticket "
                "under the line `### Not checked ticket: <title>`, with only its exact body below."
            )
        if not all(
            q.pick_is_deliberate and q.shown and all(row[1] for row in q.shown) for q in showing
        ):
            return (
                f"{action} is refused, because its answer would let nothing through: it must show "
                "each text in full in the question itself, not in a `preview`, and the option that "
                f"files must be neither first nor recommended. {HOW_TO_CHECK} {HOW_TO_GO_ON}"
            )
    for question in offering:
        if reason := _check_offer(payload, question, action, len(offering) == 1):
            return reason
    return None


def _check_offer(payload: Payload, question: Question, action: str, only: bool) -> str | None:
    """Each offer needs a checked plan of its own."""
    try:
        plans = _plans(payload, question, only)
    except Unreadable as exc:
        return f"{action} is refused: {exc}."
    shown = question.shown
    if not plans and not any(kind == "plan" for _, _, kind in shown):
        return (
            f"{action} is refused, because the hook cannot find the plan it is about. Put the plan "
            "in a Markdown file and name the file's full path in the question, or put the plan in "
            f"the question under the heading `## Plan to approve`. {HOW_TO_CHECK}"
            + (" Text in an option's `preview` does not count." if question.hidden else "")
        )
    keys = {digest(text) for _, text, kind in shown if kind == "plan"}
    plans = [row for row in plans if not keys & set(map(digest, _forms(row[1])))]
    if left := _open_texts(payload, plans, "plan"):
        return _refusal(action, left)
    return None


def refuse(payload: Payload, cwd: str) -> str | None:
    """Why this offer, filing, plan report or message must not go on, or None."""
    command = payload.command
    if command is None:
        return _check_questions(payload)
    if reason := _refuse_report(payload, cwd) or _refuse_message(payload, cwd):
        return reason
    try:
        texts = filings(command, payload.command_cwd or cwd)
    except Unreadable as exc:
        return (
            f"This ticket filing is refused, because its text cannot be read: {exc}. Write the "
            "request to a file first, and its URL in full. Then send that file in a command of its own, with "
            "`curl -d @<file>` or `linear issue create --title <title> --description-file <file>`. "
            f"{HOW_TO_CHECK}"
        )
    if left := _open_texts(payload, texts, "ticket"):
        rows = [(f"ticket {name!r}", text, check) for name, text, check in left]
        reason = _refusal("This ticket filing", rows)
        if "curl" in command and re.search(r"[$`]", command):
            reason += "\nIf the request files no ticket, write the URL out in full."
        return reason
    return None
