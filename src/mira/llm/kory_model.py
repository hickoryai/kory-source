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
        if (
            name != family
            or family == actual_name
            or re.search(r"\d", family.split("[")[0])
            or not re.search(r"\d", actual_name.split("[")[0])
            or requested_scope not in {actual_scope, actual_scope.split("@")[0]}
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
