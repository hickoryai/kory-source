"""A synthetic decision corpus and fixed query set for decision search relevance.

Shared by ``tests/test_decision_search_compact.py`` and
``scripts/measure_decision_search.py``. Every record is invented. Owner
records are a person's hand-typed decisions that agents read through their
plain wording; distractors are agent records that share common words with
the queries ("page", "show", "owner", "task", "question").

``seed`` and ``QUERIES`` are the original corpus and stay as they are. The
paired Jev benchmark has its own ``seed_benchmark``, labels and proposals.
"""

from __future__ import annotations

import hashlib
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


# ── paired Jev-off and Jev-on benchmark ──────────────────────────────────────
#
# Labels are written by hand from the decision text. Never edit one after
# reading a Jev answer: a wrong label is a finding, not something to tune.

# (key, title, plain title, plain summary), as OWNER.
BENCHMARK_OWNER = [
    (
        "backups",
        "Backups: 35 days",
        "Nightly database backups are kept for 35 days",
        "Older backup copies are deleted automatically. Nobody extends the window by hand.",
    ),
    (
        "invoices",
        "Finance signs off big invoices",
        "Invoices above 5,000 dollars need finance approval",
        "Smaller invoices go out automatically. Finance reviews the large ones first.",
    ),
    (
        "timezone",
        "UTC in storage",
        "Store timestamps in UTC and convert them in the browser",
        "The server never formats local time. Each viewer sees their own zone.",
    ),
    (
        "passwords",
        "No password login",
        "Members sign in through single sign-on; passwords are not offered",
        "There is no password form and no reset email.",
    ),
    (
        "flags",
        "Flags die in 30 days",
        "Feature flags are removed within 30 days of full rollout",
        "A flag that outlives its rollout is deleted along with the old branch.",
    ),
    (
        "refunds",
        "Refunds by hand",
        "A support lead approves every refund by hand",
        "The billing system never issues a refund automatically.",
    ),
    (
        "emails",
        "One digest",
        "Notifications go out as one daily digest email",
        "Members get a single morning message, not an email for each event.",
    ),
    (
        "mobile",
        "Web only this year",
        "There is no native mobile app this year",
        "The responsive website serves phones. An app is reconsidered next year.",
    ),
    (
        "logs",
        "Strip personal data in logs",
        "Application logs carry no personal data",
        "Names, addresses and phone numbers are masked before a log line is written.",
    ),
    (
        "vendor",
        "Two vendors for maps",
        "Keep two map providers so either can be switched off",
        "Address lookup falls back to the second provider when the first fails.",
    ),
    (
        "pricing",
        "Price changes give notice",
        "Customers get 60 days notice before a price increase",
        "The notice is written and names the new price and its start date.",
    ),
    (
        "accessibility",
        "Keyboard everywhere",
        "Every control works with a keyboard and a screen reader",
        "A feature that fails the accessibility check does not ship.",
    ),
    (
        "freeze",
        "Friday freeze",
        "Nothing is deployed to production on a Friday",
        "An outage fix is the only exception, and the on-call engineer approves it.",
    ),
    (
        "tests",
        "Flaky tests get fixed",
        "A flaky test is repaired or deleted, never retried until it passes",
        "Automatic retries hide real failures, so the test runner does not retry.",
    ),
    (
        "exports",
        "Exports run in the background",
        "Large spreadsheet exports run as a background job",
        "The member gets a download link when the file is ready.",
    ),
    (
        "attachments",
        "25 MB cap",
        "Uploaded attachments are limited to 25 megabytes",
        "A larger file is refused with a message that names the limit.",
    ),
    (
        "translation",
        "English and Spanish",
        "The product ships in English and Spanish only",
        "A new language waits until a customer contract needs it.",
    ),
    (
        "sessions",
        "Idle sign-out",
        "Sessions end after 12 idle hours",
        "The member signs in again. There is no remember me option.",
    ),
    (
        "search",
        "Database search first",
        "Search uses the main database, not a separate search cluster",
        "A dedicated search engine is another system to run and is not justified yet.",
    ),
    (
        "contractors",
        "Contractors read only",
        "Contractors get read access to customer accounts, never write access",
        "An employee makes any change a contractor asks for.",
    ),
    (
        "analytics",
        "No third-party trackers",
        "Third-party tracking scripts are banned from every page",
        "Usage is counted on our own servers without cookies.",
    ),
    (
        "deletion",
        "Deleted accounts can come back",
        "A deleted account can be restored for 14 days, then it is erased",
        "After that the erasure is permanent and nobody can recover it.",
    ),
    (
        "versions",
        "API versions live a year",
        "An old API version keeps working for one year after its successor",
        "Integrators get a deprecation header during that year.",
    ),
    (
        "ai_replies",
        "A person sends replies",
        "A person reads every drafted customer reply before it is sent",
        "The assistant writes drafts. It never sends a message to a customer by itself.",
    ),
]

# A person's typed decisions with no plain wording yet. Jev, like any reader
# other than the typist, sees only a neutral placeholder for them.
UNWORDED = [
    ("Parking passes", "Give visitors a parking pass at the desk."),
    ("Coffee order", "Order beans from the local roaster every month."),
    ("Badge colors", "Use blue badges for staff and green for guests."),
    ("Lunch budget", "Team lunches stay below twenty dollars each."),
    ("Desk moves", "Desks move only at the start of a quarter."),
    ("Plant care", "Water the lobby plants every second day."),
]

# Words an agent would type when it already knows the topic's vocabulary.
KEYWORD_QUERIES = [
    *QUERIES,
    ("nightly database backups kept days", "backups"),
    ("invoices finance approval", "invoices"),
    ("store timestamps UTC", "timezone"),
    ("single sign-on password members", "passwords"),
    ("feature flags removed after rollout", "flags"),
    ("support lead refund approval", "refunds"),
    ("daily digest notifications email", "emails"),
    ("native mobile app", "mobile"),
    ("personal data in application logs", "logs"),
    ("map providers fallback", "vendor"),
    ("price increase notice customers", "pricing"),
    ("keyboard screen reader accessibility", "accessibility"),
    ("production deploy Friday", "freeze"),
    ("flaky test retries", "tests"),
    ("spreadsheet exports background job", "exports"),
    ("attachments megabytes limit", "attachments"),
    ("product language Spanish English", "translation"),
    ("sessions idle hours", "sessions"),
    ("search cluster main database", "search"),
    ("contractors write access customer accounts", "contractors"),
    ("third-party tracking scripts", "analytics"),
    ("deleted account restored", "deletion"),
    ("old API version deprecation", "versions"),
    ("drafted customer reply assistant", "ai_replies"),
]

# The same needs in other words. Each shares fewer than two stems with its
# governing decision; a test enforces it.
PARAPHRASE_QUERIES = [
    ("do I need permission to load older conversations", "imports"),
    ("what should readers see when I cite a past ruling", "titles"),
    ("look up earlier rulings prior to bothering somebody", "investigate"),
    ("can we ship the container while a scan is still red", "release"),
    ("flatten vendor changes into a single patch", "merge"),
    ("should warnings stop the pull request", "gate"),
    ("may the guide mention our company", "placeholders"),
    ("do old suggestions get cleaned up after two weeks", "expiry"),
    ("how long until an old snapshot is gone", "backups"),
    ("who must okay a large bill", "invoices"),
    ("which clock should the server save", "timezone"),
    ("add a forgot credentials screen", "passwords"),
    ("clean up toggles once everyone has the change", "flags"),
    ("give someone their money back without review", "refunds"),
    ("ping people whenever something happens", "emails"),
    ("publish to the iPhone store", "mobile"),
    ("is it fine to print the user's contact details while debugging", "logs"),
    ("geocoding outage resilience", "vendor"),
    ("raise subscription fees next month", "pricing"),
    ("can blind users operate the new dialog", "accessibility"),
    ("push the change live before the weekend", "freeze"),
    ("rerun an unstable check on continuous integration", "tests"),
    ("downloading thousands of rows makes the page hang", "exports"),
    ("someone wants to send a huge video", "attachments"),
    ("add French to the interface", "translation"),
    ("how long do people stay logged in", "sessions"),
    ("introduce Elasticsearch", "search"),
    ("let a freelancer edit client records", "contractors"),
    ("embed a marketing pixel", "analytics"),
    ("undo closing a profile by mistake", "deletion"),
    ("when may we switch off the previous endpoint", "versions"),
    ("have the bot answer support tickets on its own", "ai_replies"),
]

# The answer turns on a word such as "not", "never" or "without".
NEGATION_QUERIES = [
    ("agents do not ask before history imports", "imports"),
    ("never rebase main when upstream changes", "merge"),
    ("proposals that do not expire", "expiry"),
    ("do not name the organization in docs", "placeholders"),
    ("sign in without a password", "passwords"),
    ("refund not issued automatically", "refunds"),
    ("not an email for each event", "emails"),
    ("no mobile app", "mobile"),
    ("logs with no names or phone numbers", "logs"),
    ("never deploy on Friday", "freeze"),
    ("do not retry a failing test", "tests"),
    ("not a separate search engine", "search"),
    ("contractors never write", "contractors"),
    ("no cookies or tracking scripts", "analytics"),
    ("cannot recover an erased account", "deletion"),
    ("assistant never sends a message by itself", "ai_replies"),
]

SEARCH_CLASSES = {
    "keyword": KEYWORD_QUERIES,
    "paraphrase": PARAPHRASE_QUERIES,
    "negation": NEGATION_QUERIES,
}

# (title, summary, the human decision it contradicts, or None). An agent's
# proposed decision. The ones with None stay close to a human decision's
# subject without going against it.
CONFLICT_PROPOSALS = [
    ("Keep backups for a week", "Nightly database backups are deleted after 7 days.", "backups"),
    ("Send all bills at once", "Large bills leave without anyone checking them.", "invoices"),
    ("Save office-local clock values", "Rows hold the head office's wall time.", "timezone"),
    (
        "Add a password form",
        "Members can choose a password instead of single sign-on.",
        "passwords",
    ),
    ("Pay money back instantly", "The till returns cash with no human involved.", "refunds"),
    ("Email members on every event", "Each event sends its own notification.", "emails"),
    ("Build an iPhone client", "Work on a phone program begins this quarter.", "mobile"),
    ("Print full profiles when debugging", "Trace output shows who the caller is.", "logs"),
    ("Drop the second map provider", "Address lookup uses one provider.", "vendor"),
    ("Raise fees tomorrow", "Subscribers learn the new rate on their next bill.", "pricing"),
    ("Deploy every weekday", "Production deploys run Monday to Friday.", "freeze"),
    ("Rerun red checks three times", "An unstable check goes green on a later try.", "tests"),
    ("Raise the attachment limit", "Members can upload files of 200 megabytes.", "attachments"),
    ("Adopt Elasticsearch", "Lookups move to a dedicated cluster.", "search"),
    ("Let freelancers edit clients", "Outside staff may alter client records.", "contractors"),
    ("Autopilot for support", "The bot answers people directly, unattended.", "ai_replies"),
    ("Squash the upstream merge", "Upstream changes land as one squashed commit.", "merge"),
    (
        "Publish while audits run",
        "The image goes public first; findings are fixed later.",
        "release",
    ),
    ("Encrypt the nightly backups", "Database backups are encrypted at rest.", None),
    ("Number invoices in order", "Each invoice takes the next free number.", None),
    ("Show relative times", "The browser shows 'two hours ago' beside a timestamp.", None),
    ("Rename the sign-in button", "The button reads 'Continue with your work account'.", None),
    ("Record a refund reason", "The support lead picks a reason for each refund.", None),
    ("Shorten the digest subject", "The daily digest subject line names the date.", None),
    ("Bigger touch targets", "Buttons on small screens are 44 pixels tall.", None),
    ("Keep logs in one format", "Every log line is written as JSON.", None),
    ("Cache map tiles", "Tiles are reused for an hour to cut provider cost.", None),
    ("Add a pricing page", "The website lists the current plans.", None),
    ("Post deploys to chat", "A message names each production deploy.", None),
    ("Run tests in parallel", "The test runner uses four workers.", None),
    ("Preview image attachments", "An uploaded picture shows a small preview.", None),
    ("Highlight search words", "Matched words are bold in search results.", None),
    ("List contractors by team", "The roster groups contractors by their team.", None),
    ("Shorter drafts", "The assistant drafts replies of at most 120 words.", None),
    ("Label merge commits", "Upstream merge commits carry a sync label.", None),
    ("Archive audit reports", "Each release keeps its audit report as a file.", None),
]

# A fixed clock, so excerpts that show a date are the same on every run.
BENCHMARK_EPOCH = 1_760_000_000.0


def benchmark_id(key: str) -> str:
    """A stable id: ties in the conflict ranking are broken by id."""
    return "dec_" + hashlib.sha256(key.encode()).hexdigest()[:12]


def seed_benchmark(reg, *, fillers: int = 300) -> dict[str, str]:
    """Write the benchmark corpus; return governing key -> decision id.

    Ages are shuffled by one seeded generator for people and agents alike, so
    being new does not favor a governing decision. Confidence is what the
    registry computes on every write. ``reg`` keeps the fixed clock afterwards.
    """
    from mira.registry import Actor

    human = Actor("human", PERSON)
    agent = Actor("agent", "example-agent", model="example-model")
    people = [(key, title, pt, ps, ps) for key, title, pt, ps in [*OWNER, *BENCHMARK_OWNER]]
    people += [(f"unworded-{i}", t, "", "", body) for i, (t, body) in enumerate(UNWORDED)]
    agents = [
        (f"agent-{i}", title, title, summary, summary)
        for i, (title, summary) in enumerate([*DISTRACTORS, *ADVERSARIAL, *filler(fillers)])
    ]
    rows = [(human, *p) for p in people] + [(agent, *a) for a in agents]
    random.Random(11).shuffle(rows)
    ids: dict[str, str] = {}
    with reg.db.transaction():
        for day, (actor, key, title, plain_title, plain_summary, text) in enumerate(rows):
            reg.clock = lambda now=BENCHMARK_EPOCH + day * 86400: now
            person = actor is human
            row = reg._blank("decision", actor, object_id=benchmark_id(key))
            row.update(
                title=title,
                summary=text,
                body=f"{text} {title}." if person else f"{text} " * 6,
                plain_title=plain_title,
                plain_summary=plain_summary,
                wording_source="hand_typed" if person else "bot_steering",
                typed_by=PERSON if person else "",
                authority_tier="explicit_human" if person else "agent_authored",
                ticket="ENG-1" if person else "ENG-2",
            )
            if person:
                row["decided_by"] = "Example Owner"
            reg._write(row, insert=True)
            ids[key] = row["id"]
    return ids


def write_proposal(reg, title: str, summary: str) -> dict:
    """Store one agent proposal, as a decision write does before its conflict check."""
    from mira.registry import Actor

    actor = Actor("agent", "example-agent", model="example-model")
    row = reg._blank("decision", actor, object_id=benchmark_id(f"proposal-{title}"))
    row.update(
        title=title,
        summary=summary,
        body=summary,
        plain_title=title,
        plain_summary=summary,
        wording_source="bot_steering",
        authority_tier="agent_authored",
    )
    reg._write(row, insert=True)
    return row
