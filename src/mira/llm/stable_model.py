"""Resolve Source's portable model selector against the current endpoint catalog."""

from __future__ import annotations

import re
from dataclasses import dataclass

from mira.config import DEFAULT_LLM_MODEL, LLMConfig
from mira.exceptions import LLMError, NonRetriableLLMError

_SONNET_VERSION = re.compile(r"anthropic/claude-sonnet-(\d+(?:[.-]\d+)*)")
_OPENROUTER_REQUIRED = {"tools", "tool_choice", "response_format", "max_tokens"}


@dataclass(frozen=True)
class ResolvedModel:
    id: str
    accepts_temperature: bool = True
    max_output_tokens: int | None = None


def unsupported_default(config: LLMConfig, model: str) -> None:
    if model == DEFAULT_LLM_MODEL:
        raise NonRetriableLLMError(
            "model_resolution_failed",
            model=model,
            detail=f"Configure a model supported by the {config.provider} backend.",
        )


async def resolve_model(config: LLMConfig, requested: str) -> ResolvedModel:
    """Use the endpoint's wire ID and capabilities for the portable default."""
    if requested != DEFAULT_LLM_MODEL:
        return ResolvedModel(requested)

    from mira.dashboard.model_catalog import active_backend, fetch_catalog

    backend = active_backend(config)
    catalog = await fetch_catalog(config)
    if catalog is None and backend in {"openrouter", "openai-compatible"}:
        raise LLMError(
            "model_resolution_failed",
            model=requested,
            detail=f"The {backend} model catalog is unavailable.",
        )

    if backend == "openrouter":
        matches = []
        for entry in catalog or []:
            model = entry["value"]
            version = _SONNET_VERSION.fullmatch(model)
            supported = set(entry.get("supported_parameters", []))
            if version and supported >= _OPENROUTER_REQUIRED:
                number = tuple(map(int, re.split(r"[.-]", version[1])))
                cap = entry.get("max_output_tokens")
                resolved = ResolvedModel(
                    model, "temperature" in supported, cap if type(cap) is int and cap > 0 else None
                )
                matches.append((number, resolved))
        if matches:
            return max(matches, key=lambda match: (match[0], match[1].id))[1]
    elif backend == "openai-compatible":
        # Only the endpoint can say whether it serves this name. It may list
        # the bare ID used by the portable prefix-stripping profile.
        models = {row["value"] for row in catalog or []}
        for name in (requested, "claude-sonnet"):
            if name in models:
                return ResolvedModel(name)

    raise NonRetriableLLMError(
        "model_resolution_failed",
        model=requested,
        detail=f"No compatible model in the {backend} catalog. Configure an explicit model ID.",
    )
