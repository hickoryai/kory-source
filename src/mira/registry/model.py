"""Registry vocabulary, the actor making a call, and the confidence function."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

# What a record is follows from the table it lives in (``mira.registry.tables``):
# decisions, work, concepts, verification evidence and mirrored documents. A
# decision is one thing; there are no rule, constraint or requirement subtypes.
KINDS = ("work", "decision", "concept", "verification_evidence", "document")
# Kinds only an importer or the evidence tool writes; ``put_object`` refuses them.
# A ``document`` mirrors a Linear document and Linear stays authoritative for it.
IMPORT_ONLY_KINDS = ("verification_evidence", "document")
# Records that make a claim about how code should behave. They carry session and
# branch, run the conflict check, and follow the realization tracker.
CLAIM_KINDS = ("decision",)
# Subtypes from before decisions had their own table. Accepted on input and
# recorded as decisions, so callers still sending them keep working.
LEGACY_CLAIM_KINDS = ("rule", "constraint", "requirement")

# A record is what happened, with its provenance: who said it (``author_kind``
# and ``authority_tier``) and where (the source quote). Nothing is proposed and
# nothing waits for approval. Superseded and retired records stay stored for
# chains and history, never as live decisions.
STATUSES = ("recorded", "superseded", "retired")
# Who a decision is for: everybody, the people who work in one repository, or one
# person (``access.personal_sql``).
SCOPES = ("org", "repo", "personal")
LIVE_STATUSES = ("recorded",)
# Status names from before records replaced proposals. Accepted on input for
# one release so hooks and agents still sending them keep working; never output.
LEGACY_STATUSES = {"proposed": "recorded", "approved": "recorded", "rejected": "retired"}
REALIZATIONS = (
    "stated",
    "in_progress",
    "submitted",
    "merged",
    "merged_with_conflict",
    "abandoned",
)
DELIVERY_STATES = ("planned", "active", "shipped", "canceled", "archived")
BASES = ("statement", "repository_analysis", "review_learning", "migration", "merged_pr")
EVIDENCE_RESULTS = ("pass", "fail", "inconclusive")

RELATIONSHIP_TYPES = (
    "supersedes",
    "corrects",
    "compatible_with",
    "constrains",
    "derived_from",
    "conflicts_with",
    "belongs_to",
    "parent_of",
    "blocks",
    "relates",
    "records",
    "verifies",
)
# Work links: (relationship, required source kind, allowed target kinds).
WORK_LINKS = {
    "records": ("work", ("decision",)),
    "parent_of": ("work", ("work",)),
    "blocks": ("work", ("work",)),
    "relates": ("work", KINDS),
}

# Link types from before decisions had their own table, and what they are now.
LEGACY_LINK_TYPES = {"addresses": "records"}

CONFLICT_RELATIONS = ("narrows", "widens", "reverses")

# Directed ancestry: newer or correcting revision -> older or corrected
# revision. Their UNION must stay acyclic. Every other relationship is a
# cross-link that may form a cycle and is traversed with visited sets.
ANCESTRY_TYPES = ("supersedes", "corrects")
# Semantic links with no direction of authority: either endpoint retrieves them,
# and A->B plus B->A is one pair with two evidence records.
SYMMETRIC_TYPES = ("compatible_with", "conflicts_with")
# Relationship states that are audit records only, outside the operative DAG.
INACTIVE_REL_STATUSES = ("rejected", "withdrawn", "kept_existing")

_STATUS_WEIGHT = {"recorded": 0.40, "superseded": 0.20, "retired": 0.05}
# Who said it, on top of a live record's base weight.
_AUTHORITY_WEIGHT = {"explicit_human": 0.45, "human_directed_agent": 0.15}
_REALIZATION_WEIGHT = {
    "merged": 0.12,
    "merged_with_conflict": 0.12,
    "submitted": 0.06,
    "in_progress": 0.03,
    "stated": 0.0,
    "abandoned": -0.10,
}


class RegistryError(ValueError):
    """A request the registry refuses. The message is safe to show the caller."""


class Forbidden(RegistryError):
    """The actor may not perform this action."""


class NotFound(RegistryError):
    """No object with that id."""


class EditConflict(RegistryError):
    """The text changed since the editor loaded it. ``current`` is the text there now."""

    def __init__(self, message: str, current: dict) -> None:
        super().__init__(message)
        self.current = current


class SourceWriteFailed(RegistryError):
    """The source system (Linear) refused or did not answer a write; nothing was stored."""


@dataclass(frozen=True)
class OriginalTicketSession:
    """Trusted execution evidence identifying the original session for a claim."""

    assignment_id: str
    claim_id: str
    session_id: str
    registration_principal: str


@dataclass(frozen=True)
class TicketDispatchBinding:
    """Workstation identity supplied by the authenticated gateway adapter."""

    workstation_id: str
    connection_id: str
    original_session: OriginalTicketSession | None = None


@dataclass(frozen=True)
class GitHubCaller:
    """The caller's GitHub account, as the gateway signed it."""

    account_id: int = 0  # 0: no account is connected
    login: str = ""
    # The caller has no other grant: refuse every call without GitHub write access.
    required: bool = False
    # Set only by ``github_access.admit``: the repository the account can write
    # to, and when that grant ends.
    write_repository: tuple[str, str] | None = None
    write_until: float = 0.0


@dataclass(frozen=True)
class Actor:
    """Who is calling. Comes from the JWT or the dashboard session, never the body."""

    kind: str  # 'human' | 'agent'
    sub: str
    model: str = ""
    # Optional facts the token's issuer verified about an agent call: the person
    # whose agent it is, the client it ran in (such as a CLI or an IDE), and its
    # session. Empty when the issuer did not say; nothing fills them in later.
    owner: str = ""
    client: str = ""
    session: str = ""
    # Only the trusted gateway adapter may populate this. Ordinary JWTs,
    # including signed session claims, confer no ticket dispatch authority.
    ticket_dispatch: TicketDispatchBinding | None = None
    # Set only by the gateway token verifiers for scoped agent messaging.
    verified_workstation: bool = False
    # Set only from the gateway's RS256 token.
    github: GitHubCaller | None = None

    @property
    def is_human(self) -> bool:
        return self.kind == "human"


def reaches(start: str, goal: str, successors: Callable[[str], Iterable[str]]) -> bool:
    """Whether ``goal`` is ``start`` or follows it. A dependency link that would
    make its target reach its source closes a cycle."""
    seen, stack = set(), [start]
    while stack:
        node = stack.pop()
        if node == goal:
            return True
        if node in seen:
            continue
        seen.add(node)
        stack.extend(successors(node))
    return False


def normalize_status(status: str) -> str:
    """A status a caller sent, with a pre-records name mapped to today's."""
    return LEGACY_STATUSES.get(status, status)


def compute_confidence(
    *,
    status: str,
    author_kind: str,
    realization: str,
    authority_tier: str = "",
) -> float:
    """``clamp(status + who said it + realization, 0.01, 0.99)``.

    A person's live record (a human author at the explicit_human tier, >= 0.85)
    outranks any other live record (<= 0.67).
    """
    score = _STATUS_WEIGHT.get(status, 0.0)
    # Only a person's record (a human author at the explicit_human tier) gets the
    # person weight; any other pairing scores on its tier, never as a person.
    if authority_tier != "explicit_human" or author_kind == "human":
        score += _AUTHORITY_WEIGHT.get(authority_tier, 0.0)
    score += _REALIZATION_WEIGHT.get(realization, 0.0)
    return round(min(0.99, max(0.01, score)), 4)
