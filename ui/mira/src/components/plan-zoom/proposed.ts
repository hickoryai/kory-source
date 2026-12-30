/** Proposed tickets drawn into a node set. Pure: the given set is left as it is. */
import { itemsOf } from "./model"
import type { ProposedTicket, ZoomGraph, ZoomNode } from "./types"

/** The group a proposed ticket sits in where the place holds groups, not tickets. */
export const newWorkId = (place: string) => `g:${place}|new`

export function withProposed(graph: ZoomGraph, proposed: ProposedTicket[]): ZoomGraph {
  if (!proposed.length) return graph
  const nodes = new Map(graph.nodes)
  const items = new Map(graph.items)
  /** Adds one item to a node and every node above it. */
  const hold = (from: ZoomNode, key: string) => {
    for (let n: ZoomNode | undefined = from; n; n = n.parent ? nodes.get(n.parent) : undefined)
      nodes.set(n.id, { ...n, items: [...n.items, key], quiet: false })
  }
  proposed.forEach((p, i) => {
    let place = nodes.get(p.place)
    if (!place) return
    // Once a read holds the filed ticket, that box carries the chip: nothing is drawn twice.
    const read = p.ticket ? [...itemsOf(graph, graph.nodes.get(p.place)!), ...graph.items.values()].find((t) => t.name === p.ticket) : undefined
    if (read) {
      items.set(read.key, { ...read, proposed: "filed" })
      return
    }
    const key = `new:${i}`
    items.set(key, {
      key,
      name: p.ticket ?? "New",
      title: p.title,
      state: "todo",
      age: null,
      moved: null,
      decisionIds: [],
      links: [],
      proposed: p.ticket ? "filed" : "new",
      noPage: true,
    })
    if (place.children.length) {
      const id = newWorkId(place.id)
      if (!nodes.has(id)) {
        nodes.set(place.id, { ...place, children: [...place.children, id] })
        const level = graph.levels.some((l) => l.key === "group") ? "group" : place.level
        nodes.set(id, { id, level, title: "New Work", parent: place.id, children: [], items: [], why: place.why, where: place.where, loose: place.loose })
      }
      place = nodes.get(id)!
    }
    hold(place, key)
  })
  return { ...graph, nodes, items }
}
