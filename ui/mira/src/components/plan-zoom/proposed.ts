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
      nodes.set(n.id, { ...n, items: [...n.items, key] })
  }
  const seen = new Set<string>()
  const keys = new Set<string>()
  proposed.forEach((p) => {
    // Only a place of the given set, or its New Work group, which stands for it.
    const source = graph.nodes.get(p.place) ?? [...graph.nodes.values()].find((n) => newWorkId(n.id) === p.place)
    // One box for a proposal, and one for a filed ticket, however often the host lists it.
    if (!source || seen.has(p.id) || (p.ticket && keys.has(p.ticket))) return
    seen.add(p.id)
    if (p.ticket) keys.add(p.ticket)
    // Once a read holds the filed ticket, that box carries the chip: nothing is drawn twice.
    const read = p.ticket ? [...itemsOf(graph, source), ...graph.items.values()].find((t) => t.name === p.ticket) : undefined
    if (read) {
      items.set(read.key, { ...read, proposed: "filed" })
      return
    }
    let place = nodes.get(source.id)!
    const key = `new:${p.id}`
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
