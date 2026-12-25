"""Bounded traversal of a decision's whole relationship history.

``Registry.chain`` follows the first ``supersedes`` edge each way and is kept
for the legacy view. This walks every decision relationship in both
directions:

- each node is expanded once and each edge (or symmetric pair) is emitted once,
  so a mixed graph with cycles terminates and is not called invalid;
- ``supersedes`` / ``corrects`` give the ancestry order (oldest first), a
  topological order over ancestry edges only; every other type is a cross-link;
- forks, multiple predecessors and unresolved conflicts are all returned, with
  no first-edge winner;
- limits are reported (``truncated``) instead of silently shortening the walk;
- invisible endpoints (another corpus, no access) are omitted and counted only
  as ``hidden_links`` so the caller knows the history is incomplete without
  learning what was hidden. A link to somebody else's Personal decision is left
  out without a count, because the count would say that the decision exists.
"""

from __future__ import annotations

from typing import Any

from mira.registry import access as _access
from mira.registry.access import AccessContext
from mira.registry.authority import pair_key, topological_history
from mira.registry.model import ANCESTRY_TYPES, SYMMETRIC_TYPES

DECISION_RELATIONS = (
    "supersedes",
    "corrects",
    "conflicts_with",
    "compatible_with",
    "constrains",
    "derived_from",
    "relates",
)
NODE_FIELDS = (
    "id",
    "kind",
    "title",
    "status",
    "realization",
    "repo",
    "source_url",
    "source_system",
    "authority_tier",
    "author",
    "author_kind",
    "decided_by",
    "created_at",
)


def _links_of(registry: Any, ids: list[str]) -> dict[str, list[dict]]:
    """``Registry.relationships`` of many ids, each list in the same order."""
    from mira.registry.service import _IN_BATCH, _REL_COLS

    out: dict[str, list[dict]] = {i: [] for i in ids}
    for start in range(0, len(ids), _IN_BATCH):
        batch = ids[start : start + _IN_BATCH]
        wanted = set(batch)
        marks = ", ".join("?" for _ in batch)
        for row in registry.db.execute(
            f"SELECT {', '.join(_REL_COLS)} FROM registry_relationships "
            f"WHERE (source_id IN ({marks}) OR target_id IN ({marks})) ORDER BY created_at, id",
            [*batch, *batch],
        ):
            rel = dict(zip(_REL_COLS, row, strict=True))
            for end in {rel["source_id"], rel["target_id"]} & wanted:
                out[end].append(rel)
    return out


def walk(
    registry: Any,
    start: list[str],
    access: AccessContext | None,
    *,
    max_nodes: int = 200,
    max_depth: int = 8,
    types: tuple[str, ...] = DECISION_RELATIONS,
) -> dict:
    nodes: dict[str, dict] = {}
    edges: dict[str, dict] = {}
    depth: dict[str, int] = {}
    hidden = 0
    truncated: list[str] = []
    # Every record read so far, or None for one that is absent or not visible.
    seen: dict[str, dict | None] = {}
    private: set[str] = set()

    def read(ids: list[str]) -> None:
        new = [i for i in dict.fromkeys(ids) if i not in seen]
        found = registry._get_many(new) if new else {}
        for i in new:
            obj = found.get(i)
            seen[i] = obj if obj is not None and _access.visible(obj, access) else None
            if obj is not None and not _access.personal_visible(obj, access):
                private.add(i)

    read(start)
    for oid in start:
        obj = seen[oid]
        if obj is None:
            continue
        nodes[oid] = {k: obj.get(k) for k in NODE_FIELDS}
        depth[oid] = 0
    # One level at a time, in the order the nodes were found, so a level's links
    # and the records they lead to are each read in one batch.
    level = list(nodes)
    while level:
        if depth[level[0]] >= max_depth:
            truncated += [f"depth limit {max_depth} at {node}" for node in level]
            break
        links = [
            (node, rel, rel["target_id"] if rel["source_id"] == node else rel["source_id"])
            for node, rels in _links_of(registry, level).items()
            for rel in rels
            if rel["type"] in types
        ]
        read([other for _, _, other in links])
        level = []
        for node, rel, other in links:
            other_obj = seen[other]
            if other_obj is None:
                hidden += other not in private
                continue
            key = pair_key(rel["source_id"], rel["target_id"], rel["type"]) or rel["id"]
            if key not in edges:
                edges[key] = {
                    "id": rel["id"],
                    "type": rel["type"],
                    "source_id": rel["source_id"],
                    "target_id": rel["target_id"],
                    "status": rel["status"],
                    "relation": rel.get("relation") or "",
                    "new_clause": rel.get("new_clause") or "",
                    "existing_clause": rel.get("existing_clause") or "",
                    "ancestry": rel["type"] in ANCESTRY_TYPES,
                    "symmetric": rel["type"] in SYMMETRIC_TYPES,
                }
            if other not in nodes:
                if len(nodes) >= max_nodes:
                    truncated.append(f"node limit {max_nodes}")
                    continue
                nodes[other] = {k: other_obj.get(k) for k in NODE_FIELDS}
                depth[other] = depth[node] + 1
                level.append(other)
    ancestry = [
        (e["source_id"], e["target_id"])
        for e in edges.values()
        if e["ancestry"] and e["status"] not in ("rejected", "withdrawn", "kept_existing")
    ]
    order = topological_history(sorted(nodes, key=lambda n: nodes[n]["created_at"] or 0), ancestry)
    replaced = {older for _, older in ancestry}
    return {
        "start": [s for s in start if s in nodes],
        "nodes": nodes,
        "edges": list(edges.values()),
        "history_order": order,
        # Current heads: no operative supersedes/corrects edge points at them.
        "heads": [n for n in order if n not in replaced],
        "hidden_links": hidden,
        "truncated": sorted(set(truncated)),
        "complete": not truncated and hidden == 0,
    }
