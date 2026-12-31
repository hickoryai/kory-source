/** Proposed tickets drawn into a node set. Pure: the given set is left as it is. */
import { itemsOf } from "./model"
import type { ProposedTicket, ZoomGraph, ZoomNode } from "./types"

/** The group a proposed ticket sits in where the place holds groups, not tickets. */
export const newWorkId = (place: string) => `g:${place}|new`

/** `id`, or one like it that `taken` does not hold: nothing read is ever written over. */
function unused(id: string, taken: ReadonlyMap<string, unknown>): string {
  while (taken.has(id)) id += "'"
  return id
}

export function withProposed(graph: ZoomGraph, proposed: ProposedTicket[]): ZoomGraph {
  if (!proposed.length) return graph
  const nodes = new Map(graph.nodes)
  const items = new Map(graph.items)
  /** Adds one item to a node and every node above it. */
  const hold = (from: ZoomNode, key: string) => {
    for (let n: ZoomNode | undefined = from; n; n = n.parent ? nodes.get(n.parent) : undefined)
      nodes.set(n.id, { ...n, items: [...n.items, key] })
  }
  // A proposal listed twice is one, and the entry that has its key is the newer word on it.
  const latest = new Map<string, ProposedTicket>()
  for (const p of proposed) if (!latest.get(p.id)?.ticket) latest.set(p.id, p)
  const keys = new Set<string>()
  latest.forEach((p) => {
    // One box for a filed ticket, however often the host lists it. Only a drawn one takes the key.
    if (p.ticket && keys.has(p.ticket)) return
    // Only a place of the given set, or its New Work group, which stands for it.
    const source = graph.nodes.get(p.place) ?? [...graph.nodes.values()].find((n) => unused(newWorkId(n.id), graph.nodes) === p.place)
    // Once a read holds the filed ticket, that box carries the chip, wherever it now sits.
    const under = source ? itemsOf(graph, source) : []
    const read = p.ticket ? (graph.items.get(p.ticket) ?? [...under, ...graph.items.values()].find((t) => t.name === p.ticket)) : undefined
    if (read) {
      keys.add(p.ticket!)
      items.set(read.key, { ...read, proposed: "filed", filedKey: p.ticket, proposalId: p.id })
      return
    }
    if (!source) return
    if (p.ticket) keys.add(p.ticket)
    let place = nodes.get(source.id)!
    const key = unused(`new:${p.id}`, graph.items)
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
      filedKey: p.ticket,
      proposalId: p.id,
      noPage: true,
    })
    if (place.children.length) {
      const id = unused(newWorkId(place.id), graph.nodes)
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
