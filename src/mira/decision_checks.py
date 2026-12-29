"""The switch for the decision checks. They are on unless the operator turns them off.

Off: a conflict with a past decision, or behavior nobody asked for, is a note. Only a
protected rule or an explicit prohibition stops work (``screening``).
On: unrequested behavior and every real, large conflict hold the work until a person settles
them, and a text is compared with every relevant decision that fits one prompt. A check that did
not finish holds nothing. The installed hooks and ``decisions-summary.mjs`` read the same variable from their own environment.
"""

from __future__ import annotations

import os
import re

SWITCH = "KORY_SOURCE_DECISION_CHECKS"


def on() -> bool:
    """Whether the checks hold work. Any value but ``off`` leaves them on."""
    return os.environ.get(SWITCH, "").strip().lower() != "off"


def when_undecided() -> str:
    """What a reviewer tells the coding agent about a detail that no decision covers."""
    if on():
        return "ask its human instead of deciding"
    return (
        "take the safest reading, write it as an assumption in the pull request description and "
        "go on, without asking anyone"
    )


# A title whose whole point is that nobody decided this.
_DECISION = r"(?:decisions?|rulings?)"
_KIND = r"(?:recorded|live|past|earlier|existing|human|owner(?:['’]s)?|person(?:['’]s)?)"
_MISSING = re.compile(
    rf"^\W*(?:there\s+is\s+)?no\s+(?:{_KIND}\s+)*{_DECISION}\s+(?:that\s+)?"
    r"(?:covers?|settles?|approves?|asks?\s+for)\b"
    rf"|^\W*(?:there\s+is\s+)?(?:no|missing)\s+(?:{_KIND}\s+)+{_DECISION}"
    r"(?:\s+(?:for|on|about|whether)\b|\W*$)"
    rf"|\b(?:is|are)\s+not\s+covered\s+by\s+(?:an?|any)\s+(?:{_KIND}\s+)*{_DECISION}\W*$",
    re.I,
)


def names_a_missing_decision(title: str) -> bool:
    """A title that only mentions such a decision, as a defect may, does not count."""
    return bool(_MISSING.search(title))
