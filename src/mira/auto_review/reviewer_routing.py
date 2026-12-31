"""Best-effort reviewer variety for automatic review passes."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any

from mira.auto_review.config import GROK_OPINION_PASS, skill_line

_COMPANIES = {
    "claude": ("claude", "opus", "sonnet", "haiku", "fable", "anthropic.com"),
    "codex": ("codex", "gpt", "sol", "astra", "terra", "luna", "openai.com"),
    "grok": ("grok", "x.ai"),
}
_COMPANY_TOKENS = {
    company: re.compile(
        r"(?<!\w)(?:" + "|".join(map(re.escape, tokens)) + r")(?!\w)", re.IGNORECASE
    )
    for company, tokens in _COMPANIES.items()
}
_PREFERRED_COMPANY = {"grok": "grok", "opus": "claude", "sol": "codex"}
_TOOL_NAME = re.compile(
    r"(?:claude(?: (?:opus|sonnet|haiku|fable))?|opus|sonnet|haiku|fable|"
    r"codex|gpt|sol|astra|terra|luna|grok)"
    r"(?:[ -]\d+(?:[.-]\d+)*)?(?:\[bot\])?",
    re.IGNORECASE,
)
_COAUTHOR = re.compile(r"^Co-authored-by:\s*(.*?)\s*<([^<>]+)>$", re.IGNORECASE)
_KORY_CODE = re.compile(r"Kory Code\s*\(([^()]*)\)", re.IGNORECASE)
_BOT_DOMAIN = {"anthropic.com": "claude", "openai.com": "codex", "x.ai": "grok"}
_LEGACY_MODEL = re.compile(
    r"(?:^|\n)---\nModel: ((?:Grok|Opus|Sol) \d+(?:\.\d+)*)"
    r"(?:[ \t]*\nCode families: [^\n]+\nRequested preference: [^\n]+\nFallback: [^\n]+)?\s*\Z",
    re.IGNORECASE,
)


_ROUTER_LINE = re.compile(r"\A\s*\[router:([^\]\n]*)\]")


def prompt_models(prompt: str, model: str) -> tuple[str, ...]:
    """A review call's model choices, in order. Empty when the router picks freely.

    A named model is the only choice. Otherwise they are the ``prefer=`` list of
    the router line that starts the prompt, which is what the router follows.
    """
    from mira.llm.kory import UNPINNED_MODELS

    if model not in UNPINNED_MODELS:
        return (model,)
    line = _ROUTER_LINE.match(prompt)
    for directive in line[1].split(",") if line else ():
        key, _, value = directive.strip().partition("=")
        if key == "prefer":
            return tuple(name for name in value.split("|") if name)
    return ()


def line_excludes(line: str, model: str) -> bool:
    """Whether a router line rules out the company that served ``model``.

    A model of unknown company is ruled out by any exclusion, because nothing
    shows that it is allowed.
    """
    match = _ROUTER_LINE.match(line)
    for directive in match[1].split(",") if match else ():
        key, _, value = directive.strip().partition("=")
        if key == "exclude" and value:
            company = served_company(model)
            return not company or f"{company}*" in value.split("|")
    return False


def router_line_cut(head: str) -> bool:
    """Whether the start of a prompt ends inside its router line."""
    head = head.lstrip()
    return (head.startswith("[router:") or "[router:".startswith(head)) and not re.search(
        r"[\]\n]", head
    )


def companies(text: str) -> set[str]:
    return {company for company, pattern in _COMPANY_TOKENS.items() if pattern.search(text)}


def served_company(model: str) -> str:
    if "/" in model:
        agent, model = model.rsplit("/", 1)
        if found := companies(agent.split("@", 1)[0]):
            return next(iter(found)) if len(found) == 1 else ""
    found = companies(model)
    return next(iter(found)) if len(found) == 1 else ""


def legacy_company(body: str) -> str:
    match = _LEGACY_MODEL.search(body)
    return served_company(match[1]) if match else ""


def commit_companies(commits: list[dict[str, Any]]) -> set[str]:
    found: set[str] = set()
    for entry in commits:
        actor = entry.get("author") or {}
        login = actor.get("login") or ""
        if actor.get("type") == "Bot" or login.lower().endswith("[bot]"):
            found.update(companies(login))
        message = (entry.get("commit") or {}).get("message") or ""
        for line in message.rstrip().split("\n\n")[-1].splitlines():
            trailer = _COAUTHOR.fullmatch(line)
            if not trailer:
                continue
            name, email = trailer.groups()
            if kory := _KORY_CODE.fullmatch(name):
                for model in re.split(r"&|\band\b|,", kory[1], flags=re.IGNORECASE):
                    found.update(companies(model))
            elif _TOOL_NAME.fullmatch(name):
                found.update(companies(name))
            elif name.lower().endswith("[bot]"):
                found.update(companies(name))
                if company := _BOT_DOMAIN.get(email.rsplit("@", 1)[-1].lower()):
                    found.add(company)
    return found


@dataclass(frozen=True)
class ReviewerRouting:
    detected_companies: tuple[str, ...]
    preference: tuple[str, ...]
    exclude: tuple[str, ...] = ()
    history_unavailable: bool = False

    def gate_recovery_line(self, rejected_models: tuple[str, ...]) -> str | None:
        companies = tuple(map(served_company, rejected_models))
        rejected = tuple(dict.fromkeys(company for company in companies if company))
        preference = tuple(
            model for model in self.preference if _PREFERRED_COMPANY[model] not in rejected
        )[companies.count("") :]
        if not preference:
            return None
        exclude = self.exclude + tuple(f"{company}*" for company in rejected)
        return skill_line("gate", prefer=preference, exclude=exclude)

    def audit(self, actual_models: list[str]) -> dict[str, Any]:
        model = actual_models[0] if actual_models else ""
        company = served_company(model)
        preferred = tuple(_PREFERRED_COMPANY[item] for item in self.preference)
        reason = "none"
        if self.history_unavailable:
            reason = "commit_history_unavailable"
        elif model and company != preferred[0]:
            reason = "preferred_unavailable" if company in preferred else "served_other_family"
        return {
            **asdict(self),
            "served_model": model,
            "served_company": company,
            "fallback": reason,
        }


def review_routing(
    role: str,
    pass_id: str,
    detected: set[str],
    previous: str,
    *,
    history_unavailable: bool = False,
    alternate: bool = False,
) -> ReviewerRouting:
    """The models a review may use, in order. ``alternate`` swaps the two gate models."""
    avoided = detected | {previous}
    exclude: tuple[str, ...] = ()
    if role == "gate":
        # Keep both gate models ahead of Grok even when variety steers the first pick.
        sol_first = previous == "claude" or ("claude" in detected and "codex" not in detected)
        if alternate:
            sol_first = not sol_first
        order = ("sol", "opus", "grok") if sol_first else ("opus", "sol", "grok")
    elif pass_id == GROK_OPINION_PASS:
        order = ("grok",)
    else:
        order = ("grok", "opus", "sol")
        distinct = tuple(model for model in order if _PREFERRED_COMPANY[model] not in avoided)
        if distinct:
            exclude = tuple(
                f"{_PREFERRED_COMPANY[model]}*" for model in order if model not in distinct
            )
            order = distinct
    return ReviewerRouting(tuple(sorted(detected)), order, exclude, history_unavailable)
