"""HUMAN ATTENTION findings are information notes.

A person cannot answer a review comment in a way the reviewer reads back,
so a finding that wants a human decision must not hold up a merge. It is
posted as a note that says it does not block. It is never a Blocker and
never a Key Issue. A finding that asks a person to add, choose, set or
introduce a cap or a limit is not posted at all. A finding that only
mentions a limit, such as a db_max_connections setting, stays a note.

A finding whose title says only that no decision covers something becomes such a
note too, unless the decision checks are on (``mira.decision_checks``). The agent
takes the safest reading, records the assumption and goes on. A security finding
is never read that way.

A finding marked ``decision_required`` is not a note: a person must decide
it before merge, so it stays a Blocker whatever its wording
(``mira.registry.required_decisions``).
"""

from __future__ import annotations

import re
from dataclasses import replace

from mira import decision_checks
from mira.models import KeyIssue, ReviewComment, Severity

# The finding's own label: ``HUMAN ATTENTION:`` at the start of a line, the
# way the review seat writes it and the formatter hoists it. The phrase
# quoted inside a sentence is not the label.
_ATTENTION_LABEL = re.compile(r"^[ \t>*_`]*HUMAN ATTENTION\s*:", re.IGNORECASE | re.MULTILINE)


def has_attention_label(text: str) -> bool:
    """True when a line of ``text`` opens with the ``HUMAN ATTENTION:`` label."""
    return bool(_ATTENTION_LABEL.search(text or ""))


def _word(pattern: str) -> str:
    """A whole word. A hyphen joins words, so "cherry-pick" is not "pick"."""
    return rf"(?<![\w-]){pattern}(?![\w-])"


# "rate-limit" is a limit; "max-age" and "db_max_connections" are not.
_LIMIT = r"(?<!\w)(?:caps?|limits?|maximums?|max|ceiling|truncat\w*|upper\s+bound)(?![\w-])"
# A limit word may end a hyphenated word: "a rate-limit", "a per-user cap".
_JOINED = rf"(?:[\w']+-)*{_LIMIT}"
# Only the plain form of a verb asks: "set the limit", not "the limit set in".
_VERB = _word(r"(?:add|choose|set|pick|introduce|impose)")
_GERUND = _word(r"(?:adding|choosing|setting|picking|introducing|imposing)")
_PASSIVE = _word(r"(?:added|chosen|set|picked|introduced|imposed)")
_MODAL = _word(r"(?:should|shall|must|ought\s+to|needs?\s+to|let['\u2019]s|let\s+us)")
_REQUEST = _word(r"(?:ask|asks|asking|tell|need|needs|want|wants|decide|decides|whether|please)")
_SUGGEST = _word(r"(?:consider|considers|suggest|suggests|recommend|recommends|propose|proposes)")
_FEW = r"(?:\s+[\w'-]+){0,3}?"
# Words between a verb and its object. A preposition or a relative word
# starts a new phrase, so in "add tests for the limit" the limit is not
# what is added.
_LINK = r"(?:for|of|to|on|in|at|about|around|with|from|by|that|which|who)"
# "some kind of cap" still names the cap: "kind of", "sort of", "type of" and
# "form of" are filler, not a new phrase. After a definite word they name a
# property of the limit, not the limit: in "choose the type of the limit
# column" the type is chosen, so "of" starts a new phrase there.
_DEFINITE = ("the", "this", "these", "those", "its", "their", "our", "your")
_NOT_DEFINITE = "".join(rf"(?<!\b{word})" for word in _DEFINITE)
_KIND_OF = r"(?:kind|sort|type|form)\s+of"
_FILLER = (
    rf"(?:{_NOT_DEFINITE}\s+{_KIND_OF}(?![\w-])"
    rf"|\s+(?!{_LINK}(?![\w-]))[\w'-]+(?![\w-])){{0,3}}?"
)
# What the verb acts on: the limit itself ("a hard per-user cap"), a choice
# of limit ("which upper bound", "what kind of cap"), or a question about its
# size ("how many characters to truncate it to"). The limit word must sit in
# the same short phrase: in "pick which store should keep the existing cap"
# the store is chosen, not the cap.
_OBJECT = (
    rf"(?:{_FILLER}\s+{_JOINED}"
    rf"|\s+(?:what|which)(?:\s+(?:kind|sort|type|form)\s+of)?(?:\s+[\w'-]+)?\s+{_JOINED}"
    rf"|\s+how\s+(?:many|much|long|large|big)(?:\s+[\w'-]+){{0,3}}?\s+{_JOINED})"
)
_ASKS_FOR_LIMIT = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        # "Set the limit on rows." "HUMAN ATTENTION: Add a cap."
        rf"^[\s>*_`]*(?:HUMAN ATTENTION\s*:[\s*_`]*)?(?:please\s+)?{_VERB}{_OBJECT}",
        # "Ask the human to choose a maximum." "Decide whether to add a cap."
        rf"{_REQUEST}(?:\s+[\w'-]+){{0,4}}?\s+to\s+{_VERB}{_OBJECT}",
        # "Should we introduce an upper bound?"
        rf"{_MODAL}{_FEW}\s+{_VERB}{_OBJECT}",
        # "Consider adding a cap."
        rf"{_SUGGEST}\s+{_GERUND}{_OBJECT}",
        # "Which limit should we choose?"
        rf"{_LIMIT}\s+{_MODAL}{_FEW}\s+{_VERB}",
        # "Should a cap be added?" "A limit must be chosen."
        rf"{_MODAL}{_FILLER}\s+{_JOINED}{_FEW}\s+be\s+{_PASSIVE}",
        rf"{_LIMIT}{_FEW}\s+{_MODAL}\s+be\s+{_PASSIVE}",
        # "Should the list be capped?" "Be limited" is left out: it is
        # usually about who may do something, not a cap.
        rf"{_MODAL}(?:\s+[\w'-]+){{0,4}}?\s+be\s+(?:capped|truncated)(?![\w-])",
    )
)
_PROCEED = (
    "Take the safest reading, write it as an assumption in the pull request description and go "
    "on. Do not ask anyone."
)
_LABEL = re.compile(r"^(?:[\s>*_`#-]*HUMAN ATTENTION\s*:[\s*_`]*)+", re.I)
# A sentence that sends the agent to a person, or holds the merge. A fact about the code stays.
_PERSON = r"(?:owner|human|person|people|someone|somebody|maintainers?|admins?)"
_RULES = r"(?:decid|approv|confirm|answer|choos|agree)"
_GOES = r"proceed|continue|go\s+on|go\s+ahead|start|begin|build|implement|ship|deploy|release"
# A word that names the work itself. "Stop retrying failed requests" is a fix, not a hold.
# One flat list: a repeat inside the repeat of ``_HOLDS`` takes exponential time.
_WORK = (
    r"(?:on|with|all|any|this|that|the|further|your|work|changes?|pr|pull\s+request|"
    r"implementation|task|fix|feature|migration|rollout|release|deployment|code|branch|it|here)"
)
_HOLDS = re.compile(
    r"^\W*(?:please\s+)?(?:"
    r"(?:ask|check\s+with|wait\s+(?:for|until)|get|obtain|request|confirm\s+with|have|let)\b.*"
    rf"\b(?:{_PERSON}|decision|approval|ruling|answer|sign-?off)\b"
    r"|(?:hold|stop|pause|block|do\s+not|don['’]t)\b.*\bmerg"
    rf"|(?:hold|stop|pause|block|(?:do\s+not|don['’]t)\s+(?:{_GOES}))(?:\s+off)?(?:\s+{_WORK})*"
    rf"\s+(?:until|without|before|pending|for)\b.*"
    rf"\b(?:{_PERSON}|decision|approval|ruling|answer|sign-?off)\b)"
    rf"|\b(?:before|until)\b.*\b(?:merg|{_PERSON}\s+{_RULES})"
    rf"|\b{_PERSON}\s+(?:must|should|needs?\s+to|has\s+to)\s+(?:first\s+)?{_RULES}",
    re.I,
)
_SENTENCE_END = re.compile(r"(?<=[.!?;])\s+|\n+")


def _texts(comment: ReviewComment) -> tuple[str, ...]:
    return (comment.title or "", comment.body or "", comment.agent_prompt or "")


def needs_attention(comment: ReviewComment) -> bool:
    """True when the finding is labelled ``HUMAN ATTENTION:``.

    The label opens a line of the title, body or agent prompt. A finding that
    only quotes the phrase, such as a security Blocker about a check named
    HUMAN ATTENTION, keeps its severity.
    """
    return any(has_attention_label(text) for text in _texts(comment))


def asks_for_a_limit(comment: ReviewComment) -> bool:
    """A human-decision finding that asks a person to add or choose a cap or limit.

    One sentence must ask someone to add, choose, set, pick, introduce or
    impose a cap or limit. Only mentioning a limit is not enough: "remove the
    unused db_max_connections override", "the limit set in config.py" or
    "deliver the event at most once" is a real decision note.
    """
    if not needs_attention(comment):
        return False
    return any(
        pattern.search(sentence)
        for text in _texts(comment)
        for sentence in _SENTENCE_END.split(text)
        for pattern in _ASKS_FOR_LIMIT
    )


def misses_a_decision(comment: ReviewComment) -> bool:
    """True when the finding's point is that nobody decided this, and that must not block."""
    return (
        not decision_checks.on()
        and "security" not in (comment.source_pass, (comment.category or "").lower())
        and decision_checks.names_a_missing_decision(comment.title or "")
    )


def _as_undecided(comment: ReviewComment) -> ReviewComment:
    """The finding with one instruction, to go on. Its own request to ask or wait is left out."""
    said = [_LABEL.sub("", s) for s in _SENTENCE_END.split(comment.body or "")]
    facts = [s for s in said if s.strip() and not _HOLDS.search(s)]
    told = f"HUMAN ATTENTION: No decision covers this. {_PROCEED}"
    return replace(comment, body="\n\n".join([told, *facts]), agent_prompt=_PROCEED)


def attention_as_notes(
    comments: list[ReviewComment], key_issues: list[KeyIssue]
) -> tuple[list[ReviewComment], list[KeyIssue]]:
    """Turn HUMAN ATTENTION findings into non-blocking notes.

    The finding drops to the lowest severity and loses its suggestion. A
    finding that asks someone to add or choose a cap or limit is dropped. Key
    Issues labelled ``HUMAN ATTENTION:`` are dropped. A Key Issue at the place of
    a HUMAN ATTENTION finding is dropped too, unless an ordinary finding sits
    at the same place: that row may be the ordinary finding's, so it stays.
    """
    kept: list[ReviewComment] = []
    attention: set[tuple[str, int]] = set()
    ordinary: set[tuple[str, int]] = set()
    for comment in comments:
        if getattr(comment, "decision_required", False):
            # A finding a person must decide is a Blocker, never a note.
            # registry.required_decisions settles its wording.
            from mira.registry.required_decisions import settle

            ordinary.add((comment.path, comment.line))
            kept.append(settle(comment))
            continue
        if misses_a_decision(comment):
            comment = _as_undecided(comment)
        if not needs_attention(comment):
            ordinary.add((comment.path, comment.line))
            kept.append(comment)
            continue
        attention.add((comment.path, comment.line))
        if asks_for_a_limit(comment):
            continue
        kept.append(replace(comment, severity=Severity.NITPICK, suggestion=None))
    only_attention = attention - ordinary
    issues = [
        issue
        for issue in key_issues
        if not has_attention_label(issue.issue) and (issue.path, issue.line) not in only_attention
    ]
    return kept, issues
