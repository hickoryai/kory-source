// Where the Graph's boxes and lines go. Nothing here decides a state or a path.

import type { Milestone } from "@/lib/api/roadmap"
import type { GraphData, GraphNode } from "@/lib/api/roadmap-views"

export const BOX_HEIGHT = 56
const GAP_Y = 12
export const TOP = 56
export const EDGE = 18
/** A narrower box cannot hold its words, so the drawing scrolls sideways instead. */
const MIN_BOX = 150

interface Column {
  key: string
  milestone?: Milestone
  head?: string
  note?: string
  nodes: GraphNode[]
}

interface Layout {
  columns: Column[]
  places: Map<string, { x: number; y: number; column: number }>
  width: number
  box: number
  step: number
  height: number
}

/** How many needs lie below a box, counted inside `inside` only. */
function depthOf(key: string, needs: Map<string, string[]>, inside: Set<string>, memo: Map<string, number>, seen = new Set<string>()): number {
  const known = memo.get(key)
  if (known !== undefined) return known
  seen.add(key)
  const below = (needs.get(key) ?? [])
    .filter((n) => inside.has(n) && !seen.has(n))
    .map((n) => 1 + depthOf(n, needs, inside, memo, seen))
  seen.delete(key)
  const depth = Math.max(0, ...below)
  memo.set(key, depth)
  return depth
}

const ORDINALS = ["", "Second", "Third", "Fourth", "Fifth"]

/** Columns and places for every box. `chosen` is one milestone's key, or "" for all. */
export function layout(data: GraphData, chosen: string, path: string[], inner: number): Layout {
  const deliverables = data.nodes.filter((n) => n.kind === "deliverable")
  const needs = new Map<string, string[]>()
  for (const edge of data.edges) needs.set(edge.to, [...(needs.get(edge.to) ?? []), edge.from])
  const ordered = (nodes: GraphNode[]) => {
    const inside = new Set(nodes.map((n) => n.key))
    const memo = new Map<string, number>()
    return [...nodes].sort(
      (a, b) => depthOf(a.key, needs, inside, memo) - depthOf(b.key, needs, inside, memo) || a.date.localeCompare(b.date),
    )
  }
  let columns: Column[] = []
  if (!chosen) {
    columns = data.milestones.map((m) => ({
      key: m.key,
      milestone: m,
      nodes: ordered(deliverables.filter((n) => !n.outside && n.milestone === m.key)),
    }))
    const placed = new Set(columns.flatMap((c) => c.nodes.map((n) => n.key)))
    // What ours need, however far back. An outside item that only needs ours is not shown.
    const needed = new Set<string>()
    const pending = data.nodes.filter((n) => !n.outside).map((n) => n.key)
    for (let key = pending.pop(); key !== undefined; key = pending.pop())
      for (const source of needs.get(key) ?? [])
        if (!needed.has(source)) {
          needed.add(source)
          pending.push(source)
        }
    const left = data.nodes.filter((n) => !placed.has(n.key) && (n.kind === "deliverable" || needed.has(n.key)))
    const rest = left.filter((n) => !n.outside)
    if (rest.length) columns.push({ key: "rest", head: "No milestone", note: "no single date", nodes: ordered(rest) })
    const away = left.filter((n) => n.outside && needed.has(n.key))
    if (away.length) columns.unshift({ key: "away", head: "Needed first", note: "from other roadmaps", nodes: ordered(away) })
    columns = columns.filter((c) => c.nodes.length)
  } else {
    const own = deliverables.filter((n) => !n.outside && n.milestone === chosen)
    const inside = new Set(own.map((n) => n.key))
    // Only what these need, not what needs them, and every step of the deciding path.
    const first = new Set([...own.flatMap((n) => needs.get(n.key) ?? []), ...path].filter((k) => !inside.has(k)))
    const outside = data.nodes.filter((n) => first.has(n.key))
    if (outside.length)
      columns.push({ key: "first", head: "Needed first", note: "from other milestones", nodes: ordered(outside) })
    const memo = new Map<string, number>()
    const deepest = Math.max(0, ...own.map((n) => depthOf(n.key, needs, inside, memo)))
    for (let level = 0; level <= deepest; level++) {
      const nodes = own
        .filter((n) => depthOf(n.key, needs, inside, memo) === level)
        .sort((a, b) => a.date.localeCompare(b.date))
      if (!nodes.length) continue
      columns.push({
        key: `level${level}`,
        milestone: level ? undefined : data.milestones.find((m) => m.key === chosen),
        head: ORDINALS[level] ?? "Then",
        note: "needs results from the left",
        nodes,
      })
    }
  }
  const count = Math.max(1, columns.length)
  const gap = inner > 1200 ? 46 : 30
  const box = Math.max(MIN_BOX, Math.min(280, (inner - (count - 1) * gap - EDGE) / count))
  const step = count > 1 ? Math.max(box + gap, (inner - EDGE - box) / (count - 1)) : 0
  const width = Math.max(inner, EDGE + step * (count - 1) + box + 4)
  const places: Layout["places"] = new Map()
  const rows = new Map<string, number>()
  let most = 0
  columns.forEach((column, ci) => {
    // Inside one milestone a box sits level with what it needs, the deciding path first.
    const level = (node: GraphNode) => {
      const below = (needs.get(node.key) ?? []).filter((k) => rows.has(k))
      if (!below.length) return 99
      const weight = (k: string) => (path.includes(k) && path.includes(node.key) ? 3 : 1)
      return below.reduce((s, k) => s + rows.get(k)! * weight(k), 0) / below.reduce((s, k) => s + weight(k), 0)
    }
    const nodes = chosen && ci ? [...column.nodes].sort((a, b) => level(a) - level(b)) : column.nodes
    let at = -1
    for (const node of nodes) {
      const near = chosen && ci ? level(node) : 99
      at = near === 99 ? at + 1 : Math.max(at + 1, Math.round(near))
      rows.set(node.key, at)
      places.set(node.key, { x: EDGE + ci * step, y: TOP + at * (BOX_HEIGHT + GAP_Y), column: ci })
      most = Math.max(most, at + 1)
    }
  })
  return { columns, places, width, box, step, height: TOP + most * (BOX_HEIGHT + GAP_Y) + 4 }
}

interface Line {
  from: string
  to: string
  result: string
  d: string
  deciding: boolean
  /** It would run behind other boxes, so it shows only when one of its ends is pointed at. */
  far: boolean
}

export function lines(data: GraphData, made: Layout, path: string[]): Line[] {
  const { places, box } = made
  const hits = (x1: number, y1: number, x2: number, y2: number, from: number, to: number) => {
    const k = 60
    for (let i = 1; i < 40; i++) {
      const u = i / 40
      const v = 1 - u
      const x = v * v * v * x1 + 3 * v * v * u * (x1 + k) + 3 * v * u * u * (x2 - k) + u * u * u * x2
      const y = (v * v * v + 3 * v * v * u) * y1 + (3 * v * u * u + u * u * u) * y2
      for (const p of places.values())
        if (p.column > from && p.column < to && x > p.x && x < p.x + box && y > p.y - 2 && y < p.y + BOX_HEIGHT + 2) return true
    }
    return false
  }
  return data.edges
    .filter((e) => places.has(e.from) && places.has(e.to))
    .map((e) => {
      const a = places.get(e.from)!
      const b = places.get(e.to)!
      const y1 = a.y + BOX_HEIGHT / 2
      const y2 = b.y + BOX_HEIGHT / 2
      const deciding = path.indexOf(e.from) >= 0 && path[path.indexOf(e.from) + 1] === e.to
      let d: string
      if (b.column > a.column) {
        const x1 = a.x + box
        const x2 = b.x - 4
        const k = Math.min(60, (x2 - x1) / 2 + 8)
        d = `M${x1} ${y1}C${x1 + k} ${y1} ${x2 - k} ${y2} ${x2} ${y2}`
      } else {
        const x2 = b.x - 4
        const k = b.x - 16 - Math.min(8, Math.abs(y2 - y1) / 60)
        d = `M${a.x} ${y1}C${k} ${y1} ${k} ${y2} ${x2} ${y2}`
      }
      const far =
        !deciding &&
        (b.column < a.column || (b.column - a.column > 1 && hits(a.x + box, y1, b.x - 4, y2, a.column, b.column)))
      return { from: e.from, to: e.to, result: e.result, d, deciding, far }
    })
}
