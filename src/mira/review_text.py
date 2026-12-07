"""Drop check-status sentences from text a review is about to post.

A review runs before other checks and does not weigh them. The guard removes
sentences that report CI, status checks, test runs, or checklist items about
them. A sentence that also describes a defect in a CI config file stays, so a
finding about the workflow the diff changes is not lost.

The word CI does not match inside a path. ``ci.yml`` stays, because a dot,
slash, or hyphen beside the token is not a word boundary.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

# A following or preceding dot, slash, or hyphen is a path, not the word CI.
_CI = r"(?<![\w./-])CI(?![\w./-])"

_RULE_PATH = (
    Path(__file__).resolve().parent
    / "llm"
    / "prompts"
    / "templates"
    / "independent_of_checks.jinja2"
)


def independent_of_checks_rule() -> str:
    """The instruction every posted-review prompt includes."""
    return _RULE_PATH.read_text(encoding="utf-8").strip()


# Words that may sit between the noun and the result. At most three.
_CHECK_FILLER = (
    r"(?:is|are|was|were|stays|remains|goes|went|turns|left|shows?"
    r"|still|currently|now|not|yet|have|has|been)"
)

_CHECK_STATUS = re.compile(
    "|".join(
        (
            rf"{_CI}.{{0,80}}?\b(?:unchecked|not(?: yet)? checked)\b",
            rf"\b(?:unchecked|not(?: yet)? checked)\b.{{0,40}}?{_CI}",
            rf"{_CI}.{{0,40}}?\b(?:stays|remains|is|goes|went|turns|left)\b"
            rf".{{0,30}}?\b(?:red|green|pending|yellow|failing|failed)\b",
            rf"\b(?:fail(?:s|ed|ing)?|pass(?:es|ed|ing)?)\b.{{0,30}}?\bin\s+{_CI}",
            rf"{_CI}\s+on this pull request\b",
            r"\btests?\s+(?:haven'?t|have not|has not)\s+(?:been\s+)?run\b",
            r"\btest runs?\s+(?:is|are|stays|remains)\s+"
            r"(?:red|green|pending|failing|failed)\b",
            (
                r"\bstatus checks?\s+(?:"
                + _CHECK_FILLER
                + r"\s+){0,3}"
                + r"(?:pending|failing|failed|passing|passed|red|green|unchecked)\b"
            ),
            r"\b(?:pending|failing|failed|passing|passed|red|green|unchecked)\s+status checks?\b",
            (
                r"\brequired checks?\s+(?:"
                + _CHECK_FILLER
                + r"\s+){0,3}"
                + r"(?:pending|failing|failed|passing|passed|red|green|unchecked|missing|blocked)\b"
            ),
        )
    ),
    re.IGNORECASE,
)

# Words that mean the sentence describes the file, not only a check result.
_FILE_DEFECT = re.compile(
    r"`[^`]+`|\b(?:workflow|jobs?|steps?|runners?|actions?|ya?ml|images?|"
    r"permissions?|checkout|runs-on|timeouts?|triggers?)\b",
    re.IGNORECASE,
)

_FENCE = re.compile(r"```.*?```", re.DOTALL)
_SPLIT = re.compile(r"((?<=[.!?])\s+|\n+)")

_CI_CONFIG_NAMES = frozenset(
    {
        ".gitlab-ci.yml",
        "azure-pipelines.yml",
        "buildkite.yml",
        "bitbucket-pipelines.yml",
        "Jenkinsfile",
    }
)


def _normalize_path(path: str) -> str:
    normalized = (path or "").replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.lstrip("/")


def is_ci_config_path(path: str) -> bool:
    """True when ``path`` is a CI or workflow config file."""
    normalized = _normalize_path(path)
    name = normalized.rsplit("/", 1)[-1]
    if name in _CI_CONFIG_NAMES:
        return True
    markers = (
        ".github/workflows/",
        ".github/actions/",
        ".circleci/",
        ".buildkite/",
    )
    return any(
        normalized.startswith(marker) or f"/{marker}" in f"/{normalized}" for marker in markers
    )


def any_ci_config(paths: Iterable[str]) -> bool:
    return any(is_ci_config_path(path) for path in paths)


def _mask_fences(text: str) -> tuple[str, list[str]]:
    fences: list[str] = []

    def _hold(match: re.Match[str]) -> str:
        fences.append(match.group(0))
        return f"\x00FENCE{len(fences) - 1}\x00"

    return _FENCE.sub(_hold, text), fences


def _unmask(text: str, fences: list[str]) -> str:
    def _restore(match: re.Match[str]) -> str:
        return fences[int(match.group(1))]

    return re.sub(r"\x00FENCE(\d+)\x00", _restore, text)


def _is_check_status(sentence: str) -> bool:
    return _CHECK_STATUS.search(sentence) is not None


def _is_file_defect(sentence: str) -> bool:
    return _FILE_DEFECT.search(sentence) is not None


def _tidy(text: str) -> str:
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def strip_check_status(text: str | None, *, keep_file_defects: bool = False) -> str:
    """Remove check-status sentences. Leave the rest of ``text`` unchanged.

    When ``keep_file_defects`` is true, a sentence that reports check status
    and also describes a file defect is kept. Callers set that only for a CI
    config path. Confidence numbers are not this function's job.
    """
    if not text:
        return "" if text is None else text
    protected, fences = _mask_fences(text)
    parts = _SPLIT.split(protected)
    kept: list[str] = []
    dropped = False
    index = 0
    while index < len(parts):
        chunk = parts[index]
        separator = parts[index + 1] if index + 1 < len(parts) else ""
        status = _is_check_status(chunk)
        if status and not (keep_file_defects and _is_file_defect(chunk)):
            dropped = True
            index += 2
            continue
        kept.append(chunk)
        if separator:
            kept.append(separator)
        index += 2
    if not dropped:
        return text
    return _tidy(_unmask("".join(kept), fences))
