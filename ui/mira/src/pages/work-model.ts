/** The planning graph as the Work view zooms it: state, epic, ticket. */
import type { ZoomBand, ZoomGraph, ZoomState } from "@/components/plan-zoom/types"
import type { PlanGraph } from "@/lib/api/plan-graph"

import { jobNodeId, planParts, ROOT, UNPLACED } from "./processes-model"

const LEVELS = [
  { key: "view", label: "View" },
  { key: "state", label: "State" },
  { key: "group", label: "Group" },
  { key: "epic", label: "Epic" },
  { key: "ticket", label: "Ticket" },
]

// Canceled tickets are finished, so they sit with Done and keep their own mark.
const GROUPS: { state: ZoomState; title: string; holds: ZoomState[] }[] = [
  { state: "progress", title: "In Progress", holds: ["progress"] },
  { state: "review", title: "In Review", holds: ["review"] },
  { state: "todo", title: "Not Started", holds: ["todo"] },
  { state: "done", title: "Done", holds: ["done", "canceled"] },
]

export const stateNodeId = (state: ZoomState) => `s:${state}`

export function workGraph(data: PlanGraph): ZoomGraph {
  const { items, nodes, jobNames, unplaced, old, oldUnplaced, add, epicGroups, roadmapMarks } = planParts(data)
  // With no map there is no place to lack, so every ticket sits in its state.
  const mapped = data.maps.length > 0
  const loose = new Set(mapped ? unplaced : [])
  const older = data.left_out.total + old.length
  const olderLoose = mapped ? data.left_out.no_job + oldUnplaced : 0

  /** Where: the jobs these tickets sit on. */
  const where = (keys: string[]): ZoomBand => {
    const n = new Map<string, number>()
    for (const k of keys)
      for (const link of items.get(k)!.links) if (link.startsWith("j:")) n.set(link, (n.get(link) ?? 0) + 1)
    if (!n.size) return { empty: "No job linked" }
    return {
      chips: [...n]
        .sort((a, b) => b[1] - a[1])
        .map(([id, count]) => ({ id, label: `${jobNames.get(id.slice(jobNodeId("").length)) ?? id} · ${count}` })),
    }
  }

  const groups = GROUPS.map(({ state, title, holds }) => {
    const id = stateNodeId(state)
    const keys = [...items.values()].filter((t) => holds.includes(t.state) && !loose.has(t.key)).map((t) => t.key)
    const leftOut = state === "done" ? older - olderLoose : 0
    add({
      id,
      level: "state",
      title,
      parent: ROOT,
      items: keys,
      where: where(keys),
      leftOut,
      emptyNote: leftOut ? "Only older finished tickets" : "No ticket here",
    })
    nodes.get(id)!.children = epicGroups(id, keys, where, false)
    return id
  })

  if (mapped) {
    const noPlace = { empty: "No job matches these" }
    add({
      id: UNPLACED,
      level: "group",
      title: "No Place Yet",
      parent: ROOT,
      items: [...loose],
      where: noPlace,
      loose: true,
      leftOut: olderLoose,
      emptyNote: olderLoose ? "Only older finished tickets" : "Every ticket has a job",
    })
    nodes.get(UNPLACED)!.children = epicGroups(UNPLACED, [...loose], () => noPlace, true)
    groups.push(UNPLACED)
  }

  add({
    id: ROOT,
    level: "view",
    title: "Work",
    parent: null,
    children: groups,
    columns: GROUPS.length,
    items: [...items.keys()],
    where: {},
    leftOut: older,
  })

  return { root: ROOT, nodes, items, levels: LEVELS, asOf: data.as_of, marks: roadmapMarks() }
}
