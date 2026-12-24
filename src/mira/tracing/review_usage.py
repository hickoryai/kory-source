"""What one automatic review sent to and got from its models.

The runner opens a ``ReviewUsage`` for each attempt. The seat transport, the
model provider and the lookup tools add to it through ``current``. The store
keeps the sum of every attempt, and ``publish`` writes it once, when the review
ends:

* one ``review_usage`` JSON line on stdout, beside ``review_finished``;
* the ``kory_source.review.*`` metrics, when Datadog is on (``statsd``).

Both hold numbers, the reviewer role, the outcome and fixed words. They never
name a repository, a pull request, a person, a model or any text.

A token count is ``reported`` when the model's own numbers arrived for every
call. If any call came back without them, that call is counted as one token per
four characters and the review is marked ``estimated``.
"""

from __future__ import annotations

import json
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from typing import Any

from mira.tracing import statsd

USAGE_EVENT = "review_usage"
# A main review normally uses up to about this many input tokens. The alert on
# typical use reads the share of reviews over it, because the median of a
# distribution is not available in every Datadog organization.
HIGH_INPUT_TOKENS = 300_000

METRIC_REVIEWS = "kory_source.review.count"
METRIC_HIGH_INPUT = "kory_source.review.high_input"
METRIC_LOOKUP_BYTES = "kory_source.review.lookup_bytes"
_DISTRIBUTIONS = {
    "kory_source.review.input_tokens": "input_tokens",
    "kory_source.review.cached_tokens": "cached_tokens",
    "kory_source.review.output_tokens": "output_tokens",
    "kory_source.review.model_calls": "model_calls",
    "kory_source.review.sent_bytes": "sent_bytes",
    "kory_source.review.resends": "resends",
}
METRICS = frozenset({METRIC_REVIEWS, METRIC_HIGH_INPUT, METRIC_LOOKUP_BYTES, *_DISTRIBUTIONS})

# A model writes the tool name, so any other name is counted as ``other``.
LOOKUP_TOOLS = frozenset(
    {
        "explain_pr_decisions",
        "get_context",
        "get_decision_chain",
        "grep_repo",
        "read_file",
        "search_decisions",
    }
)
_COUNTS = (
    "input_tokens",
    "cached_tokens",
    "output_tokens",
    "model_calls",
    "estimated_calls",
    "sent_bytes",
    "resends",
)
_TOKEN_FIELDS = ("input_tokens", "cached_tokens", "output_tokens")


def token_fields(usage: Any) -> dict[str, int]:
    """The token counts in a model reply's ``usage``, or {} when it gives none."""
    if not isinstance(usage, dict):
        return {}
    found = {
        name: value
        for name in _TOKEN_FIELDS
        if isinstance(value := usage.get(name), int) and not isinstance(value, bool) and value >= 0
    }
    return found if "input_tokens" in found and "output_tokens" in found else {}


def _estimate(size: int) -> int:
    return max(1, size // 4) if size else 0


@dataclass
class ReviewUsage:
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    model_calls: int = 0
    estimated_calls: int = 0
    sent_bytes: int = 0
    resends: int = 0
    lookup_bytes: dict[str, int] = field(default_factory=dict)
    # Whether the decision check finished: checked, unchecked, or not_run.
    decisions: str = "not_run"

    def sent(self, prompt: str) -> None:
        """Count one model call when it is sent."""
        self.model_calls += 1
        self.sent_bytes += len(prompt.encode("utf-8", "surrogatepass"))

    def answered(self, prompt: str, text: str, usage: Any) -> None:
        """Count the tokens of one answered call."""
        tokens = token_fields(usage)
        if not tokens:
            self.estimated_calls += 1
            tokens = {
                "input_tokens": _estimate(len(prompt)),
                "output_tokens": _estimate(len(text)),
            }
        for name, value in tokens.items():
            setattr(self, name, getattr(self, name) + value)

    def lookup(self, tool: str, size: int) -> None:
        name = tool if tool in LOOKUP_TOOLS else "other"
        self.lookup_bytes[name] = self.lookup_bytes.get(name, 0) + size

    def add(self, later: ReviewUsage) -> None:
        """Add a later attempt of the same review."""
        for name in _COUNTS:
            setattr(self, name, getattr(self, name) + getattr(later, name))
        for tool, size in later.lookup_bytes.items():
            self.lookup(tool, size)
        if later.decisions != "not_run":
            self.decisions = later.decisions

    @property
    def tokens(self) -> str:
        return "estimated" if self.estimated_calls else "reported"

    def dumps(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def loads(cls, text: str) -> ReviewUsage:
        """The stored usage. An unreadable row counts as nothing used."""
        try:
            data = json.loads(text)
            return cls(**data) if isinstance(data, dict) else cls()
        except (ValueError, TypeError):
            return cls()


current: ContextVar[ReviewUsage | None] = ContextVar("mira_review_usage", default=None)


def note_lookup(tool: str, answer: str) -> None:
    usage = current.get()
    if usage is not None:
        usage.lookup(tool, len(answer.encode("utf-8", "surrogatepass")))


def note_resend() -> None:
    """A model was sent text it had already been sent in this review."""
    usage = current.get()
    if usage is not None:
        usage.resends += 1


def line(usage: ReviewUsage, *, role: str, outcome: str) -> dict[str, Any]:
    return {
        "event": USAGE_EVENT,
        "role": role,
        "outcome": outcome,
        "decisions": usage.decisions,
        "tokens": usage.tokens,
        **{name: getattr(usage, name) for name in _COUNTS if name != "estimated_calls"},
        "lookup_bytes": dict(sorted(usage.lookup_bytes.items())),
    }


def metrics(usage: ReviewUsage, *, role: str, outcome: str) -> list[statsd.Metric]:
    tags = {
        "role": role,
        "outcome": outcome,
        "decisions": usage.decisions,
        "tokens": usage.tokens,
    }
    found: list[statsd.Metric] = [(METRIC_REVIEWS, 1, "c", tags)]
    if usage.input_tokens > HIGH_INPUT_TOKENS:
        found.append((METRIC_HIGH_INPUT, 1, "c", tags))
    found += [(name, getattr(usage, key), "d", tags) for name, key in _DISTRIBUTIONS.items()]
    found += [
        (METRIC_LOOKUP_BYTES, size, "d", {**tags, "tool": tool})
        for tool, size in sorted(usage.lookup_bytes.items())
    ]
    return found


def publish(usage: ReviewUsage, *, role: str, outcome: str) -> dict[str, Any]:
    """Send the metrics of one ended review and return its log line."""
    statsd.send(metrics(usage, role=role, outcome=outcome))
    return line(usage, role=role, outcome=outcome)
