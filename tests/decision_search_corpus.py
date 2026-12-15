"""A synthetic decision corpus and fixed query set for decision search relevance.

Shared by ``tests/test_decision_search_compact.py`` and
``scripts/measure_decision_search.py``. Every record is invented. Owner
records are a person's hand-typed decisions that agents read through their
plain wording; distractors are agent records that share common words with
the queries ("page", "show", "owner", "task", "question").
"""

from __future__ import annotations

import random

# (key, title, plain title, plain summary)
OWNER = [
    (
        "imports",
        "Run history imports; I authorized them",
        "History imports are authorized; agents never ask about them",
        "Agents run history imports without asking. The owner authorized imports once.",
    ),
    (
        "titles",
        "Name decisions by title with a link",
        "Name a decision by its title linked to its decision page, not by its id",
        "Text for people shows each decision's title as a link to its Kory Source page.",
    ),
    (
        "investigate",
        "Consult decisions before every question",
        "Agents consult decisions before a question; a hook enforces it",
        "The investigate hook blocks an agent's question until it searched the decisions.",
    ),
    (
        "release",
        "Publish only after every audit passes",
        "Release only after every audit passes for that exact image",
        "A failed check or audit finding withdraws the release; nothing is published.",
    ),
    (
        "merge",
        "Upstream merges use a merge commit",
        "Merge upstream with a merge commit; never rebase or force-push main",
        "Refreshes merge the upstream main with a merge commit, not a squash or rebase.",
    ),
    (
        "gate",
        "Review gate fails only on blockers",
        "The review gate exits 1 only on blocker findings",
        "Unresolved contradictions print as notes; exit code 2 stays for infrastructure.",
    ),
    (
        "placeholders",
        "Docs never name an organization",
        "Docs use placeholder addresses such as registry.example.com",
        "Examples are generic so the public image names no organization.",
    ),
    (
        "expiry",
        "Imported proposals do not expire",
        "Imported history proposals never expire; live proposals keep the 14-day expiry",
        "Imported history is exempt from expiry. There is no new setting.",
    ),
]

QUERIES = [
    ("imports authorized owner never ask", "imports"),
    ("show decision titles linked to Kory Source decision page instead of ids", "titles"),
    (
        "enforce decisions used hook blocks agent consult investigate before question",
        "investigate",
    ),
    ("release only after audits pass", "release"),
    ("merge upstream with a merge commit never rebase", "merge"),
    ("review gate exit code blockers only", "gate"),
    ("docs use placeholder addresses", "placeholders"),
    ("history imports never expire", "expiry"),
]

# Agent records built to collide with the queries on common words.
DISTRACTORS = [
    ("Sales board shows open deals by owner", "The board lists each owner's open deals."),
    ("Member mark appears beside member names", "Show the member mark and id on the roster."),
    ("Task queue retries failed tasks", "A failed task is retried before the agent asks."),
    ("Page footer links to help", "The footer shows links to the help page."),
    ("Before a question, read the ticket", "Agents read the ticket before a question."),
    ("Show ids in the audit table", "The audit table shows record ids and pass counts."),
    ("Commit messages name the ticket", "Each commit message names its ticket and code."),
    ("Exit the wizard on escape", "Escape exits the setup wizard without saving."),
    ("Docs site uses a dark theme", "The documentation site uses a dark theme."),
    ("History page groups by week", "The history page groups entries by week."),
    ("Upstream labels sync nightly", "Labels sync from upstream every night."),
    ("Review comments link to lines", "Each review comment links to its code lines."),
]

# Wordy agent records about something else that still contain most query words,
# often inside other words ("tasks", "important", "resource"). Counting matched
# words ranks them above the owner's short plain wording.
ADVERSARIAL = [
    (
        "Sales board owner view",
        "The sales board shows each owner's deals. Important: unauthorized users never "
        "see the tasks panel; owners can ask for access and imports of deal lists.",
    ),
    (
        "Member mark beside names",
        "The member mark shows beside member titles; it links to the profile page instead "
        "of raw ids, and decisions about the resource list come from the source sheet. "
        "Kory badge colors follow the page theme.",
    ),
    (
        "Agent hook for sales reminders",
        "Enforce reminders: the hook blocks a used agent slot, consults the decisions "
        "calendar and investigates before each question from a customer.",
    ),
    (
        "Image audits page",
        "Only show the release page after audits; pass counts appear in the image table.",
    ),
    (
        "Commit message lint",
        "Never merge a commit whose message lacks a ticket; upstream lint rebases nothing.",
    ),
]

_FILLER_WORDS = [
    "agent",
    "page",
    "owner",
    "show",
    "title",
    "link",
    "source",
    "decision",
    "question",
    "hook",
    "task",
    "audit",
    "release",
    "merge",
    "review",
    "history",
    "import",
    "code",
    "ticket",
    "board",
    "member",
    "team",
    "report",
    "status",
    "build",
    "deploy",
    "cache",
    "queue",
    "table",
    "chart",
    "theme",
    "label",
    "sync",
    "window",
    "panel",
    "field",
    "record",
]


def filler(count: int, seed: int = 7) -> list[tuple[str, str]]:
    """Agent records made of common words, so word rarity behaves like a real corpus."""
    rng = random.Random(seed)
    out = []
    for index in range(count):
        title = " ".join(rng.sample(_FILLER_WORDS, 4)).capitalize() + f" {index}"
        summary = " ".join(rng.sample(_FILLER_WORDS, 9)).capitalize() + "."
        out.append((title, summary))
    return out


PERSON = "owner@example.com"


def seed(reg, *, fillers: int = 300) -> dict[str, str]:
    """Write the corpus; return owner key -> decision id."""
    from mira.registry import Actor

    human = Actor("human", PERSON)
    agent = Actor("agent", "example-agent", model="example-model")
    ids: dict[str, str] = {}
    with reg.db.transaction():
        for key, title, plain_title, plain_summary in OWNER:
            row = reg._blank("decision", human)
            row.update(
                title=title,
                summary=plain_summary,
                body=f"{plain_summary} {title}.",
                plain_title=plain_title,
                plain_summary=plain_summary,
                wording_source="hand_typed",
                typed_by=PERSON,
                author_kind="human",
                authority_tier="explicit_human",
                decided_by="Example Owner",
                ticket="ENG-1",
            )
            reg._write(row, insert=True)
            ids[key] = row["id"]
        for title, summary in [*DISTRACTORS, *ADVERSARIAL, *filler(fillers)]:
            row = reg._blank("decision", agent)
            row.update(
                title=title,
                summary=summary,
                body=f"{summary} " * 6,
                plain_title=title,
                plain_summary=summary,
                wording_source="bot_steering",
                author_kind="agent",
                authority_tier="agent_authored",
                ticket="ENG-2",
            )
            reg._write(row, insert=True)
    return ids
