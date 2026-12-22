"""Evidence for stable selectors resolved by a trusted Kory seat."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any

_SELECTOR = re.compile(r"[\w.-]+(?:@[\w.-]+)?/[\w.:[\]+-]{1,160}", re.ASCII)
_STABLE_NAME = re.compile(
    r"(?:sonnet|opus|haiku|fable|sol|astra|terra|luna|grok(?:-fast|-mini|-heavy)?"
    r"|gemini(?:-pro|-flash|-flash-lite)?)(?:\[[\w-]+\])?"
)
_SOURCE = "router_candidate_config"

_CLAUDE_FAMILY = re.compile(r"(?:sonnet|opus|haiku|fable)")
_CLAUDE_MODEL = re.compile(r"claude-(?:\d+[.-])*([a-z]+)(?=[.:@-]|$)")


def _contradicts_claude_family(scope: str, family: str, name: str) -> bool:
    # A requester cannot use the seat response to claim a different Claude
    # tier. The official Claude ID supplies this extra consistency check.
    # The router's declared family is still required for positive evidence.
    stem = family.split("[")[0]
    if scope.split("@")[0] != "claude" or not _CLAUDE_FAMILY.fullmatch(stem):
        return False
    match = _CLAUDE_MODEL.match(name)
    return match is None or match[1] != stem


def stable_selector(requested: str) -> bool:
    return bool(_SELECTOR.fullmatch(requested) and _STABLE_NAME.fullmatch(requested.split("/")[1]))


@dataclass(frozen=True)
class ModelResolution:
    source: str
    selector: str
    candidate: str
    family: str

    def fields(self) -> dict[str, Any]:
        return {"requested_model": self.selector, "model_resolution": asdict(self)}

    @classmethod
    def read(cls, value: object) -> ModelResolution | None:
        if not isinstance(value, dict) or value.keys() != {
            "source",
            "selector",
            "candidate",
            "family",
        }:
            return None
        source, selector, candidate, family = (
            value["source"],
            value["selector"],
            value["candidate"],
            value["family"],
        )
        if source != _SOURCE or not all(
            isinstance(item, str) and 0 < len(item) <= 200 for item in (selector, candidate, family)
        ):
            return None
        if not _SELECTOR.fullmatch(selector) or not _SELECTOR.fullmatch(candidate):
            return None
        requested_scope, name = selector.split("/")
        actual_scope, actual_name = candidate.split("/")
        actual_stem, _, actual_variant = actual_name.partition("[")
        if (
            name != family
            or family == actual_name
            or re.search(r"\d", family.split("[")[0])
            or not re.search(r"\d", actual_stem)
            or (actual_variant and actual_variant != family.partition("[")[2])
            or requested_scope not in {actual_scope, actual_scope.split("@")[0]}
            or _contradicts_claude_family(actual_scope, family, actual_stem)
        ):
            return None
        return cls(source, selector, candidate, family)


def verified_resolution(requested: str, payload: dict[str, Any]) -> ModelResolution | None:
    resolution = ModelResolution.read(payload.get("model_resolution"))
    if (
        resolution is not None
        and resolution.selector == requested == payload.get("requested_model")
        and resolution.candidate == payload.get("actual_model")
    ):
        return resolution
    return None


def resolution_fields(payload: dict[str, Any]) -> dict[str, Any]:
    requested = payload.get("requested_model")
    if isinstance(requested, str):
        resolution = verified_resolution(requested, payload)
        if resolution is not None:
            return resolution.fields()
    return {}


def _picker(response: Any) -> dict[str, Any]:
    if isinstance(response, dict):
        for option in response.get("configOptions") or []:
            if isinstance(option, dict) and option.get("id") == "router.candidate":
                return option
    return {}


def picker_resolution(requested: str, created: dict, selected: Any) -> ModelResolution | None:
    """Check the ACP config selection against the router's concrete catalog row."""
    selection = _picker(selected)
    candidate = selection.get("currentValue")
    if not isinstance(candidate, str) or candidate == requested:
        return None
    options = selection.get("options") or _picker(created).get("options") or []
    rows = []
    for entry in options:
        if not isinstance(entry, dict):
            continue
        for option in entry.get("options") or [entry]:
            if isinstance(option, dict) and option.get("value") == candidate:
                rows.append(option)
    if len(rows) != 1:
        return None
    meta = rows[0].get("_meta") or rows[0].get("meta")
    if not isinstance(meta, dict):
        return None
    router = meta.get("router_acp") or meta.get("kory")
    if (
        not isinstance(router, dict)
        or router.get("auto_eligible") is False
        or router.get("missing") is True
    ):
        return None
    return ModelResolution.read(
        {
            "source": _SOURCE,
            "selector": requested,
            "candidate": candidate,
            "family": router.get("family"),
        }
    )
