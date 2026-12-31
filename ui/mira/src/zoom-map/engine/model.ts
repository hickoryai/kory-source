/** Counts, health and paths. Pure, with no knowledge of which page mounts the engine. */
import { localDay } from "@/lib/date-window"

import type { ZoomGraph, ZoomItem, ZoomNode, ZoomState } from "./types"

export const STATE_ORDER: ZoomState[] = ["progress", "review", "todo", "done", "canceled"]

export const STATE_MARK: Record<ZoomState, { mark: string; word: string }> = {
  progress: { mark: "●", word: "in progress" },
  review: { mark: "◯", word: "in review" },
  todo: { mark: "■", word: "not started" },
  done: { mark: "✓", word: "done" },
  canceled: { mark: "✕", word: "canceled" },
}

export const AGE_BANDS: [number, string][] = [
  [7, "7 days or less"],
  [30, "8 to 30 days"],
  [90, "31 to 90 days"],
  [Infinity, "over 90 days"],
]
export const ageBand = (age: number) => AGE_BANDS.findIndex(([most]) => age <= most)

export const isFinished = (s: ZoomState) => s === "done" || s === "canceled"

export const many = (n: number, word: string, words = `${word}s`) =>
  `${n.toLocaleString("en-US")} ${n === 1 ? word : words}`

/** The items that are tickets: a proposed one is not until it is filed. */
export const filed = (items: ZoomItem[]) => items.filter((t) => t.proposed !== "new")

export function countStates(items: ZoomItem[]): Record<ZoomState, number> {
  const out: Record<ZoomState, number> = { progress: 0, review: 0, todo: 0, done: 0, canceled: 0 }
  for (const t of filed(items)) out[t.state]++
  return out
}

/** Each decision once, with the items it is tied to. */
export function decisionsOf(items: ZoomItem[]): Map<string, ZoomItem[]> {
  const out = new Map<string, ZoomItem[]>()
  for (const t of items)
    for (const id of t.decisionIds) {
      const tied = out.get(id)
      if (tied) tied.push(t)
      else out.set(id, [t])
    }
  return out
}

export type Health = "moving" | "stalled" | "wait" | "done" | "empty" | "late"
export const HEALTH: Record<Health, { mark: string; word: string; tone: string }> = {
  moving: { mark: "●", word: "Moving", tone: "doing" },
  stalled: { mark: "▲", word: "Stalled", tone: "stall" },
  wait: { mark: "■", word: "Not Started", tone: "todo" },
  done: { mark: "✓", word: "All Done", tone: "done" },
  empty: { mark: "○", word: "No Work", tone: "mute" },
  late: { mark: "◆", word: "Past Date", tone: "late" },
}

/** A quiet group with older work to open. */
export const olderCount = (node: ZoomNode) => (node.quiet ? (node.leftOut ?? 0) : 0)
export const olderWords = (n: number) => `${n.toLocaleString("en-US")} finished earlier`

const STALL_SECONDS = 7 * 86400

export function healthOf(node: ZoomNode, held: ZoomItem[], asOf: number): Health {
  const items = filed(held)
  if (!items.length) return node.leftOut ? "done" : "empty"
  if (items.every((t) => isFinished(t.state))) return "done"
  if (node.due && node.due < localDay(new Date(asOf * 1000))) return "late"
  if (!items.some((t) => t.state === "progress" || t.state === "review")) return "wait"
  let last = 0
  for (const t of items) if (!isFinished(t.state) && t.moved && t.moved > last) last = t.moved
  return asOf - last > STALL_SECONDS ? "stalled" : "moving"
}

export const itemsOf = (graph: ZoomGraph, node: ZoomNode): ZoomItem[] =>
  node.items.flatMap((k) => graph.items.get(k) ?? [])

const natural = new Intl.Collator("en-US", { numeric: true })

/** Loose items newest first; others by state, then the newest key. */
export function orderItems(items: ZoomItem[], loose: boolean): ZoomItem[] {
  return [...items].sort((a, b) =>
    loose
      ? (a.age ?? Infinity) - (b.age ?? Infinity) || natural.compare(b.name, a.name)
      : STATE_ORDER.indexOf(a.state) - STATE_ORDER.indexOf(b.state) || natural.compare(b.name, a.name),
  )
}

export const itemId = (key: string) => `t:${key}`
export const itemKeyOf = (id: string) => (id.startsWith("t:") ? id.slice(2) : null)

/**
 * The item an id means now: `t:KEY` of a ticket just filed names its added box until a read holds
 * the ticket, and `t:new:ID` of that proposal then names the ticket.
 */
export function heldId(graph: ZoomGraph, id: string): string {
  const key = itemKeyOf(id)
  if (key === null || graph.items.has(key)) return id
  const found = [...graph.items.values()].find((t) => (t.proposed === "filed" && (t.filedKey === key || t.name === key)) || (t.proposalId !== undefined && `new:${t.proposalId}` === key))
  return found ? itemId(found.key) : id
}

/** Root first. */
export function pathTo(graph: ZoomGraph, id: string): string[] {
  const out: string[] = []
  for (let n = graph.nodes.get(id); n; n = n.parent ? graph.nodes.get(n.parent) : undefined) out.unshift(n.id)
  return out.length ? out : [graph.root]
}

/** The way to one item, under the deepest node of `within` that holds it. */
export function itemPath(graph: ZoomGraph, key: string, within: string[]): string[] {
  let id = graph.root
  for (let i = within.length - 1; i >= 0; i--) {
    if (graph.nodes.get(within[i]!)?.items.includes(key)) {
      id = within[i]!
      break
    }
  }
  for (;;) {
    const next = graph.nodes.get(id)!.children.find((c) => graph.nodes.get(c)!.items.includes(key))
    if (!next) break
    id = next
  }
  return [...pathTo(graph, id), itemId(key)]
}
