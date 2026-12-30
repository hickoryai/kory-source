"""Resolve repository references against current and historical identities."""

from __future__ import annotations

import os
from collections import defaultdict
from collections.abc import Iterable
from urllib.parse import urlsplit

from mira.core.repository_control import RepositoryKey


class RepositoryIdentities:
    def __init__(self, keys: Iterable[RepositoryKey]) -> None:
        self.by_slug: dict[str, set[RepositoryKey]] = defaultdict(set)
        self.by_name: dict[str, set[RepositoryKey]] = defaultdict(set)
        for key in keys:
            self.by_slug[key.slug].add(key)
            self.by_name[key.repo].add(key)
        self._hosts = {"github.com": "github", "gitlab.com": "gitlab"}
        for platform, config in (
            ("github", "MIRA_GITHUB_WEB_URL"),
            ("github", "MIRA_GITHUB_API_URL"),
            ("gitlab", "MIRA_GITLAB_API_URL"),
            ("forgejo", "MIRA_FORGEJO_API_URL"),
            ("forgejo", "MIRA_FORGEJO_BASE_URL"),
        ):
            host = urlsplit(os.getenv(config, "")).hostname
            if host:
                self._hosts[host] = platform

    def platform_for_host(self, host: str | None) -> str:
        return self._hosts.get(host.lower(), "") if host else ""

    def candidates(self, reference: str, *, external: bool = False) -> set[RepositoryKey]:
        ref = reference.strip().lower()
        qualifier, colon, slug = ref.partition(":")
        if qualifier in {"github", "gitlab", "forgejo"} and colon:
            return {key for key in self.by_slug.get(slug, ()) if key.platform == qualifier}
        if not external:
            return set(self.by_slug.get(ref, ()))

        # Provider URLs and module imports keep their host even when the
        # selected repository no longer appears in the visible graph.
        ref = ref.removeprefix("git::").removeprefix("git+")
        if ref.startswith("git@"):
            host, _, path = ref[4:].partition(":")
        else:
            try:
                url = urlsplit(ref if "://" in ref else f"//{ref}")
            except ValueError:
                return set()
            host, path = url.hostname, url.path
        if platform := self.platform_for_host(host):
            path = path.strip("/").split("/-/", 1)[0].split("//", 1)[0].removesuffix(".git")
            while "/" in path:
                matches = {key for key in self.by_slug.get(path, ()) if key.platform == platform}
                if matches:
                    return matches
                path = path.rsplit("/", 1)[0]
            return set()

        slug = ref.split("@", 1)[0] if not ref.startswith("@") else ref[1:]
        slug = slug.removesuffix(".git")
        if slug in self.by_slug:
            return set(self.by_slug[slug])
        short = slug.rsplit("/", 1)[-1].split(":", 1)[0]
        return set(self.by_name.get(short, ()))
