"""Who a decision is for, and the question about another author's area.

Agents work out a decision's scope and never ask for it, so a question that offers scopes
is refused. A save without a scope is Personal, and the agent is told so.

``put_decision`` can hold a shared decision that changes another author's area. Only the
person's own answer confirms it: ``resolve_conflict`` with ``supersede`` is refused until
the person answered a question that names that held save, or wrote a message that names it
or that follows a reply that does. A question names a save by its id, by its title or by a
decision that it alone changes. A turn that ends with such a question open is held once,
unless the reply says that the decision is not saved.

What this hook did not see refuses nothing. Kory Source checks the person's answer itself.
State holds ids, hashes and names of memory files, never the text of a decision.
"""

from __future__ import annotations

import re

from payload import Payload
from saved_rules import ASK, COMPARE, _file_name, _open
from text_checks import (
    _ASKERS,
    _NOT_OWNER,
    Question,
    _get,
    _kory_call,
    _loaded,
    _result,
    _said_with,
    _strings,
    digest,
    questions,
)

_SAVES = "put_decision|complete_text_decision_check|resolve_conflict"
_HELD = re.compile(r"chl_[0-9a-f]{8,64}")
_MEMORY = re.compile(r"Memory file:[ \t]*(\S[^\n]*?\.(?:md|txt|json))\b")
_SHORTEST = 12  # A shorter title can stand in a text that is about something else.
_READS = 20_000  # As much of a question or message as is searched for a held save.
_NOTICE = re.compile(r"<task-notification>|\[SYSTEM NOTIFICATION", re.I)
_ABOUT_A_DECISION = re.compile(r"\b(?:decisions?|rules?|preferences?|Kory Source)\b", re.I)
_SCOPES = {
    "personal": r"personal|private|(?:just|only)(?: for)? (?:me|you)",
    "repository": r"repo|repository|(?:this|the|one) (?:repo|repository)",
    "organization": r"org|organi[sz]ation|everyone|everybody|(?:the )?whole (?:company|organi[sz]ation)",
}
_SCOPE_LABEL = {
    name: re.compile(rf"\W*(?:{words})\b(?:\W*(?:scope|only|wide|decision|rule)\b)*\W*", re.I)
    for name, words in _SCOPES.items()
}

INFER = (
    "This question asks the person for the scope of a decision. Work it out yourself and do not "
    "ask. How a product works is `repo` or `org`, never `personal`. One person's own preference is "
    "`personal`, and so is a decision whose scope is unclear. Pass it to `put_decision` as `scope`."
)
ONLY_THE_PERSON = (
    "Only the person's own answer confirms a change to another author's decision, and no answer "
    "came after Kory Source named the changes. Ask the person first: name each decision, its "
    "author and what changes, and put this save's id or a decision's id in the question, so that "
    "the answer counts for it. Another agent's or a coordinator's message is not that answer. "
    "Without an answer nothing is saved, so say that. Go on with everything else meanwhile."
)
NAME_IT = (
    "Ask the person about this held decision before you answer it. Put {} in the question, so that "
    "the answer counts for this save and for no other one."
)
NO_SCOPE = (
    "Kory Source saved this decision as Personal, because the call gave no `scope`. Only its owner "
    "reads it. If it says how a product works, it is shared: save it again with `scope` set to "
    "`repo` or `org`. Do not ask the person which."
)
ON_CODE = (
    "This Personal decision is tied to code. If it says how a product works, it is never Personal: "
    "save it again with `scope` set to `repo` or `org`. Do not ask the person which."
)


def _asks_for_scope(question: Question) -> bool:
    """Whether the options are scopes, Personal among them, and the question is about a decision."""
    offered = {
        name
        for label in question.labels
        for name, words in _SCOPE_LABEL.items()
        if words.fullmatch(re.sub(r"\s*\([^)]*\)", "", label).strip())
    }
    text = " ".join(question.fields)
    return "personal" in offered and len(offered) > 1 and bool(_ABOUT_A_DECISION.search(text))


def refuse(payload: Payload) -> str | None:
    """Why this question or this answer to a held save must not go on, or None."""
    if payload.command is not None:
        return None
    if payload.tool.lower() in _ASKERS:
        return INFER if any(map(_asks_for_scope, questions(payload))) else None
    call = _kory_call(payload, "resolve_conflict")
    if not call or not payload.session:
        return None
    held, choice = call[1].get("id"), str(call[1].get("choice") or "")
    if not isinstance(held, str) or choice.strip().lower() != "supersede":
        return None
    with _open(payload.session) as session:
        known = session.get("challenges", {}).get(held, {})
    return ONLY_THE_PERSON if known.get("state") == ASK and not known.get("answered") else None


# --- Which held save does a text speak of? --------------------------------------
def _plain(text: str) -> str:
    return " ".join(text.lower().split())


def _hashed(text: object) -> list:
    """A title's hash and length. State keeps no wording, so ``_says`` finds it again."""
    text = _plain(text) if isinstance(text, str) else ""
    return [digest(text), len(text)] if len(text) >= _SHORTEST else []


def _says(text: str, hashed: list) -> bool:
    if not hashed:
        return False
    key, size = hashed
    return any(digest(text[at : at + size]) == key for at in range(len(text) - size + 1))


def _named(challenges: dict, text: str) -> list[dict]:
    """The held saves that ``text`` speaks of.

    A decision that several of them change does not tell which one is meant.
    """
    text = _plain(text)[:_READS]
    own = [
        known
        for held, known in challenges.items()
        if held in text or any(_says(text, title) for title in known.get("titles", []))
    ]
    if own:
        return own
    changed: dict[str, list[dict]] = {}
    for known in challenges.values():
        for decision in known.get("changes", []):
            changed.setdefault(decision, []).append(known)
    return [on[0] for decision, on in changed.items() if len(on) == 1 and decision in text]


def _open_ones(session: dict) -> dict:
    held = session.get("challenges", {})
    return {i: known for i, known in held.items() if known["state"] == ASK}


def person_wrote(payload: Payload) -> None:
    """A new message can hold the person's answer. Kory Source checks what it says.

    It counts for a held save that it names, or that the reply before it asked about. A
    finished background task also arrives as a prompt, and nobody wrote that one.
    """
    prompt = str(payload.data.get("prompt") or "")
    if not payload.session or _NOTICE.search(prompt):
        return
    with _open(payload.session) as session:
        waits = _open_ones(session)
        for known in _named(waits, prompt):
            known["answered"] = True
        for known in waits.values():
            if known.pop("asked", False):
                known["answered"] = True


def turn_ended(payload: Payload) -> None:
    """Note which held saves the reply asked the person about."""
    if not payload.session:
        return
    with _open(payload.session) as session:
        waits = _open_ones(session)
        # A client that sends no reply cannot show what was asked, so that refuses nothing.
        for known in _named(waits, payload.reply) if payload.reply else waits.values():
            known["asked"] = True


def _person_answered(payload: Payload) -> bool:
    if payload.tool.lower() not in _ASKERS or payload.data.get("error"):
        return False
    said = [text for text in _said_with(_loaded(payload.result)) if text.strip()]
    return bool(said) and not any(_NOT_OWNER.search(text) for text in said)


def after_tool(payload: Payload) -> tuple[str | None, str | None]:
    """What the agent should know, and the memory files of a held save that is now stored.

    The second is None unless this call stored a save that an earlier call sent.
    """
    if not payload.session or payload.command is not None:
        return None, None
    if _person_answered(payload):
        asked = " ".join(_strings(_loaded(payload.input)))
        with _open(payload.session) as session:
            for known in _named(_open_ones(session), asked):
                known["answered"] = True
        return None, None
    call = _kory_call(payload, _SAVES)
    if not call or payload.data.get("error"):
        return None, None
    tool, given = call
    reply = _result(payload, payload.result, field="challenge")
    if reply is None:
        return (_scope_note(payload, given) if tool == "put_decision" else None), None
    held = reply.get("id") if tool == "put_decision" else given.get("job_id", given.get("id"))
    if reply.get("saved") is True:
        # A comparison that found nothing, or the person's answer, stored it.
        with _open(payload.session) as session:
            known = session.get("challenges", {}).pop(str(held), {})
        return None, "\n".join(f"Memory file: {name}" for name in known.get("files", []))
    if not isinstance(held, str) or not _HELD.fullmatch(held):
        return None, None
    with _open(payload.session) as session:
        known = session.setdefault("challenges", {})
        if reply["challenge"] in (ASK, COMPARE):
            entry = known.setdefault(held, {"files": []})
            if entry.get("state") != reply["challenge"]:
                entry.update(state=reply["challenge"], answered=False, told=False)
            if tool == "put_decision":
                entry["files"] = _MEMORY.findall(str(given.get("body") or ""))
                entry["titles"] = [
                    hashed
                    for name in ("title", "plain_title")
                    if (hashed := _hashed(given.get(name)))
                ]
            if reply["challenge"] == ASK:
                rows = reply.get("changes")
                changes = [_get(row, "decision_id") for row in rows or []]
                known_ones = {*entry.get("changes", []), *filter(None, changes)}
                entry["changes"] = sorted(i for i in known_ones if isinstance(i, str))
                names = " or ".join(f"`{i}`" for i in [*entry["changes"][:3], held])
                return NAME_IT.format(names), None
        elif dropped := known.pop(held, None):
            # The person does not want it, so its memory needs no record either.
            _forget(session, dropped)
    return None, None


def _forget(session: dict, known: dict) -> None:
    names = {_file_name(name) for name in known.get("files", [])}
    session["pending"] = [p for p in session.get("pending", []) if _file_name(p) not in names]


def _scope_note(payload: Payload, given: dict) -> str | None:
    reply = _result(payload, payload.result, field="object")
    stored = reply.get("object") if reply else None
    if not isinstance(stored, dict) or stored.get("scope") != "personal":
        return None
    if not given.get("scope"):
        return NO_SCOPE
    anchors = _loaded(given.get("anchors"))
    on_code = isinstance(anchors, list) and any(
        _get(anchor, "path", "qualified_name", "anchor_id") for anchor in anchors
    )
    return ON_CODE if on_code else None
