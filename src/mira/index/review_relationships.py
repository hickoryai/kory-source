"""Cross-repository references presented in a review walkthrough."""

from __future__ import annotations

import logging

from mira.models import PRInfo

logger = logging.getLogger(__name__)


def review_blast_radius(pr_info: PRInfo) -> list[dict]:
    from mira.core.engine import filter_blast_radius_for_visibility
    from mira.dashboard.api import _app_db
    from mira.index.relationships import RelationshipStore

    store = RelationshipStore(app_db=_app_db)
    try:
        label = store.repo_label(pr_info.owner, pr_info.repo, pr_info.platform)
        dependents = [
            {
                "repo": edge.source_repo,
                "files": [{"kind": ref.kind, "target": ref.target} for ref in edge.refs],
            }
            for edge in store.resolve_edges()
            if edge.target_repo == label
        ]

        def dependent_private(name: str) -> bool | None:
            key = store.repo_key(name)
            record = _app_db.get_repo(key.owner, key.repo, platform=key.platform) if key else None
            return record.private if record else None

        reviewed = _app_db.get_repo(pr_info.owner, pr_info.repo, platform=pr_info.platform)
        kept = filter_blast_radius_for_visibility(
            dependents, reviewed.private if reviewed else None, dependent_private
        )
        if len(kept) != len(dependents):
            logger.info(
                "Blast radius: hid %d dependent(s) not known-public from %s",
                len(dependents) - len(kept),
                label,
            )
        return kept
    finally:
        store.close()
