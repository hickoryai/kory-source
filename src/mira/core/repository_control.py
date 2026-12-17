"""Identity and state for administrative repository controls."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

PLATFORM_PREFERENCE = {"github": 0, "gitlab": 1, "forgejo": 2}


@dataclass(frozen=True, order=True)
class RepositoryKey:
    platform: str
    owner: str
    repo: str

    def __post_init__(self) -> None:
        for field in ("platform", "owner", "repo"):
            object.__setattr__(self, field, getattr(self, field).lower())

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def qualified(self) -> str:
        return f"{self.platform}:{self.slug}"

    @property
    def storage_owner(self) -> str:
        return self.owner if self.platform == "github" else f"_{self.platform}/{self.owner}"

    @classmethod
    def from_storage(cls, owner: str, repo: str) -> RepositoryKey:
        platform, sep, actual_owner = owner.partition("/")
        if platform.startswith("_") and sep:
            return cls(platform.removeprefix("_"), actual_owner, repo)
        return cls("github", owner, repo)


@dataclass(frozen=True)
class RepositoryControl:
    enabled: bool = True
    generation: int = 0
    changed_at: float = 0


class ControlReader(Protocol):
    def repository_control(self, key: RepositoryKey) -> RepositoryControl: ...


def repository_work_allowed(
    key: RepositoryKey, *, started_at: float | None = None, controls: ControlReader | None = None
) -> bool:
    """A disable followed by a re-enable also invalidates older work."""
    if controls is None:
        from mira.dashboard.api import _app_db

        controls = _app_db
    state = controls.repository_control(key)
    return state.enabled and (started_at is None or started_at >= state.changed_at)
