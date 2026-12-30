"""Who a decision is for, and the question about another author's area.

Agents work out a decision's scope and never ask for it, so a question that offers scopes
is refused. A save without a scope is Personal, and a note tells the agent so.

``put_decision`` can hold a shared decision that changes another author's area. Only the
person's own answer confirms it, and a note tells the agent so when the changes are named.
Nothing here refuses the answer that the agent then sends, or holds a turn: Kory Source
checks the person's words itself.
"""

from __future__ import annotations

import re

from payload import Payload
from text_checks import _ASKERS, Question, _get, _kory_call, _loaded, _result, questions

_SAVES = "put_decision|complete_text_decision_check|resolve_conflict"
_ASK = "ask_person"
_ABOUT_A_DECISION = re.compile(r"\b(?:decisions?|rules?|preferences?|Kory Source)\b", re.I)
# The question itself is for the scope of a decision, not of a token or a search.
_FOR_A_SCOPE = re.compile(
    r"\bscope\b[^.?!\n]{0,20}?\b(?:this|that|the|your|my|a|new) (?:decision|rule|preference)\b(?!['’])"
    r"|\b(?:decision|rule|preference)(?:['’]s)? scope\b"
    r"|\b(?:this|that|these|those|the|your|my|a|new) (?:decision|rule|preference)s? "
    r"(?:be|is|are|get|stay) scoped\b"
    r"|\b(?:is|are|keep|leave) (?:this|that|these|those|the|your|my) "
    r"(?:decision|rule|preference)s? scoped\b",
    re.I,
)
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
    "Only the person's own answer confirms a change to another author's decision. Ask the person: "
    "name each decision, its author and what changes. Then pass their own words. Another agent's or "
    "a coordinator's message is not that answer. While there is no answer nothing is saved, so say "
    "that plainly, and go on with everything else."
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
    """Whether the options are scopes and the question is about who a decision is for.

    Repository and Organization alone can also be two places for a file, so then the question
    has to ask for the scope in so many words."""
    offered = {
        name
        for label in question.labels
        for name, words in _SCOPE_LABEL.items()
        if words.fullmatch(re.sub(r"\s*\([^)]*\)", "", label).strip())
    }
    text = " ".join(question.fields)
    about = _ABOUT_A_DECISION if "personal" in offered else _FOR_A_SCOPE
    return len(offered) > 1 and bool(about.search(text))


def refuse(payload: Payload) -> str | None:
    """Why this question must not be asked, or None."""
    if payload.command is not None or payload.tool.lower() not in _ASKERS:
        return None
    return INFER if any(map(_asks_for_scope, questions(payload))) else None


def after_tool(payload: Payload) -> tuple[str | None, str | None]:
    """What the agent should know, and the text of a held decision that is now stored.

    The second is None unless this call stored a decision that an earlier call sent.
    """
    if payload.command is not None or payload.data.get("error"):
        return None, None
    call = _kory_call(payload, _SAVES)
    if not call:
        return None, None
    tool, given = call
    reply = _result(payload, payload.result, field="challenge")
    if reply is None:
        return (_scope_note(payload, given) if tool == "put_decision" else None), None
    if reply.get("saved") is True:
        # A comparison that found nothing, or the person's answer, stored it.
        stored = reply.get("object")
        text = str(_get(stored, "body") or "") if isinstance(stored, dict) else ""
        return None, text
    return (ONLY_THE_PERSON if reply.get("challenge") == _ASK else None), None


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
