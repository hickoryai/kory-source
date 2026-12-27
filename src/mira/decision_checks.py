"""The switch for the decision checks. They are off unless the operator turns them on.

Off: a conflict with a past decision, or behavior nobody asked for, is a note. Only a
protected rule or an explicit prohibition stops work (``screening``).
On: every one of them holds the work until a person settles it, a text is compared with
every decision, and a check that did not finish is no pass. The installed hooks and
``decisions-summary.mjs`` read the same variable from their own environment.
"""

from __future__ import annotations

import os

SWITCH = "KORY_SOURCE_DECISION_CHECKS"


def on() -> bool:
    """Whether the checks hold work. Any value but ``on`` leaves them off."""
    return os.environ.get(SWITCH, "").strip().lower() == "on"
