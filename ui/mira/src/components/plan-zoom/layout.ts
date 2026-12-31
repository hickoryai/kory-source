/** Where everything on one level sits. Pure: text is measured by the caller. */
import { ageBand, countStates, decisionsOf, filed, healthOf, itemId, itemKeyOf, itemsOf, many, olderCount, olderWords, orderItems, STATE_MARK, STATE_ORDER, type Health } from "./model"
import type { BandKey, ZoomBand, ZoomGraph, ZoomItem, ZoomNode, ZoomState } from "./types"

export type Measure = (text: string, size: number, weight?: number) => number
export type Point = [number, number]

export interface Bands {
  hd: number
  why: number
  what: number
  where: number
  how: number
}
export interface Panel {
  id: string
  node: ZoomNode
  x: number
  y: number
  w: number
  h: number
  B: Bands
  items: ZoomItem[]
  health: Health
  bands: Record<"why" | "where" | "how", ZoomBand & { y: number; h: number }>
}
export interface Box {
  item: ZoomItem
  x: number
  y: number
  w: number
  h: number
  /** Age color step for loose items, else -1. */
  age: number
  panel: string
}
export interface Chip {
  id: string
  label: string
  x: number
  y: number
  w: number
  h: number
  size: number
  panel: string
  band: BandKey
  /** The state counts, drawn as a bar when the words do not fit. */
  bar?: Record<ZoomState, number>
  /** A "+N" chip: every chip of the band. */
  all?: { id: string; label: string }[]
}
export interface Link {
  a: Point
  b: Point
  dash: boolean
  weight: number
  id?: string
  soft?: boolean
}
/** What says "New" or "Filed KEY": on a card's own top line, else in room kept under a panel's boxes. */
export interface Tag {
  key: string
  lines: string[]
  x: number
  y: number
  w: number
  h: number
}
export interface Pose {
  focus: string
  width: number
  height: number
  gutter: number
  panels: Panel[]
  boxes: Box[]
  chips: Chip[]
  tags: Tag[]
  rows: (Bands & { y: number })[]
  anchors: Map<string, Point[]>
  by: Map<string, Panel>
}

export const clamp = (v: number, a: number, b: number) => Math.max(a, Math.min(b, v))

function fit(n: number, w: number, h: number, cap: number) {
  if (!n || w <= 1 || h <= 1) return { s: 0, cols: 1 }
  let cols = Math.max(1, Math.floor(w / Math.min(cap, Math.sqrt((w * h) / n))))
  while (Math.ceil(n / cols) * (w / cols) > h && cols < 20000) cols++
  return { s: Math.min(cap, w / cols), cols }
}

/** A side band shorter than this draws no chips. */
const CHIP_BAND = 12
/** A panel this tall still shows its title, its bands with their chips and a row of boxes. */
export const SHORTEST_PANEL = 64

function bandHeights(h: number, phone: boolean): Bands {
  const hd = clamp(h * 0.15, phone ? 12 : 9, 24)
  const side = clamp(h * 0.14, h >= SHORTEST_PANEL ? CHIP_BAND : 5, h > 300 ? 54 : 30)
  // Too short for every band: keep the title and the boxes, never draw past the panel.
  if (hd + side * 3 + 4 > h) return { hd: Math.min(hd, h), why: 0, what: Math.max(0, h - hd), where: 0, how: 0 }
  return { hd, why: side, what: h - hd - side * 3, where: side, how: side }
}

function howBand(items: ZoomItem[], node: ZoomNode): ZoomBand & { bar?: Record<ZoomState, number> } {
  const id = node.id
  const older = olderCount(node)
  // First, so a narrow band still shows it.
  const earlier = older ? [{ id: `#older:${id}`, label: `${olderWords(older)} ›` }] : []
  if (!filed(items).length) return older ? { chips: earlier } : { empty: "No tickets" }
  const n = countStates(items)
  const prs = items.filter((t) => t.prUrl).length
  const decisions = decisionsOf(items).size
  const chips = [...earlier, { id: `#states:${id}`, label: STATE_ORDER.filter((s) => n[s]).map((s) => `${STATE_MARK[s].mark} ${n[s]}`).join("  ") }]
  if (prs) chips.push({ id: `#pulls:${id}`, label: many(prs, "pull request") })
  if (decisions) chips.push({ id: `#decisions:${id}`, label: many(decisions, "decision") })
  return { chips, bar: n }
}

function anchor(P: Pose, id: string, x: number, y: number) {
  const at = P.anchors.get(id)
  if (at) at.push([x, y])
  else P.anchors.set(id, [[x, y]])
}

function cells(P: Pose, p: Panel, band: "why" | "where" | "how", y: number, h: number, measure: Measure, bar?: Record<ZoomState, number>) {
  const v = p.bands[band]
  v.y = y
  v.h = h
  if (!v.chips) return
  const { x, w } = p
  const size = clamp(h * 0.5, 9, 12)
  // Never taller than its band, so the drawing and the tap target stay inside it.
  const ch = Math.min(size + 6, h)
  if (h < CHIP_BAND || w < 56) return
  const lines = Math.max(1, Math.floor((h - 2) / (ch + 2)))
  const chips = v.chips
  const rowTop = (line: number) => y + (lines === 1 ? (h - ch) / 2 : 1 + line * (ch + 2))
  // Lays the chips out in order, holding back `spare` px of the last line for the "+N" chip.
  const place = (spare: number) => {
    const out: Chip[] = []
    let cx = x + 5
    let line = 0
    for (const chip of chips) {
      const cw = Math.min(measure(chip.label, size) + 10, w - 10)
      const held = () => (line === lines - 1 && out.length < chips.length - 1 ? spare : 0)
      if (cx + Math.min(cw, 60) > x + w - 5 - held()) {
        if (line === lines - 1) break
        line++
        cx = x + 5
      }
      const room = Math.min(cw, x + w - 5 - held() - cx)
      if (room < Math.min(36, cw)) break
      out.push({ ...chip, x: cx, y: rowTop(line), w: room, h: ch, size, panel: p.id, band, bar: chip.id.startsWith("#states:") ? bar : undefined })
      cx += room + 4
    }
    return out
  }
  // Only chips that overflow give up room for "+N".
  let placed = place(0)
  if (placed.length < chips.length) placed = place(34)
  for (const one of placed) {
    P.chips.push(one)
    anchor(P, one.id, one.x + one.w / 2, one.y + one.h / 2)
  }
  const shown = placed.length
  if (shown < v.chips.length) {
    const one: Chip = { id: `more:${p.id}:${band}`, label: `+${v.chips.length - shown}`, x: x + w - 34, y: rowTop(lines - 1), w: 30, h: ch, size, panel: p.id, band, all: v.chips }
    P.chips.push(one)
    anchor(P, one.id, one.x + 15, one.y + ch / 2)
    for (const c of v.chips.slice(shown)) anchor(P, c.id, one.x + 15, one.y + ch / 2)
  }
}

function arrange(p: Panel, x: number, y: number, w: number, h: number, leaf: boolean, phone: boolean): Box[] {
  const list = orderItems(p.items, Boolean(p.node.loose))
  const n = list.length
  if (!n) return []
  const cardCols = Math.max(1, Math.min(Math.floor(w / (phone ? 150 : 190)), Math.ceil(Math.sqrt((n * w) / h / 2.2))))
  let cc = cardCols
  while (leaf && Math.ceil(n / cc) * 46 > h && w / (cc + 1) >= 110) cc++
  let bw: number
  let bh: number
  let cols: number
  if (leaf && Math.ceil(n / cc) * 46 <= h) {
    cols = cc
    bw = w / cols
    bh = Math.min(92, h / Math.ceil(n / cols))
  } else {
    const f = fit(n, w, h, leaf ? 40 : 15)
    cols = f.cols
    bw = bh = f.s
  }
  return list.map((item, i) => ({ item, x: x + (i % cols) * bw, y: y + Math.floor(i / cols) * bh, w: bw, h: bh, age: p.node.loose && item.age !== null ? ageBand(Math.max(0, item.age)) : -1, panel: p.id }))
}

/** A card this large writes its own words, and its top line is free for the label of a proposed box. */
export const written = (b: Box) => b.w - 6 >= 58 && b.h - 6 >= 20

const TAG_LINE = 14
/** Width given to each character of a label: more than the font takes, so a line always fits. */
const TAG_CHAR = 7
/** Height the boxes keep above a panel's label. */
const BOX_ROOM = 24
const tagText = (items: ZoomItem[]) => {
  const news = items.filter((t) => t.proposed === "new").length
  const keys = items.filter((t) => t.proposed === "filed").map((t) => t.filedKey ?? t.name)
  return [news ? (news > 1 ? `${news} New` : "New") : "", keys.length ? `Filed ${keys.join(", ")}` : ""].filter(Boolean).join(" · ")
}

const graphemes = (text: string) => Array.from(new Intl.Segmenter().segment(text), (s) => s.segment)

/**
 * `text` on lines of `w`. A word wider than a line breaks: nothing is left out. It counts
 * characters and measures no text, so a stage is sized for exactly the lines that are drawn.
 */
function lines(text: string, w: number): string[] {
  const most = Math.max(1, Math.floor(w / TAG_CHAR))
  const out: string[] = []
  let line: string[] = []
  for (const word of text.split(" ").map(graphemes)) {
    if (line.length && line.length + 1 + word.length <= most) {
      line.push(" ", ...word)
      continue
    }
    if (line.length) out.push(line.join(""))
    let from = 0
    for (; word.length - from > most; from += most) out.push(word.slice(from, from + most).join(""))
    line = word.slice(from)
  }
  return [...out, line.join("")]
}

/** The height a label of these lines takes. */
const tagHeight = (said: string[]) => said.length * TAG_LINE + 2

function boxes(P: Pose, p: Panel, x: number, y: number, w: number, h: number, leaf: boolean, phone: boolean, measure: Measure) {
  /** A card says its own label where all of it fits on the top line. */
  const says = (b: Box) => written(b) && measure(tagText([b.item]), 10.5, 600) + 10 <= b.w - 14
  const apart = new Set<ZoomItem>()
  let list = arrange(p, x, y, w, h, leaf, phone)
  // Room for the labels shrinks the boxes, which can leave more of them unable to say their own.
  for (;;) {
    const more = list.filter((b) => b.item.proposed && !apart.has(b.item) && !says(b))
    if (!more.length) break
    for (const b of more) apart.add(b.item)
    list = arrange(p, x, y, w, Math.max(1, h - tagHeight(lines(tagText([...apart]), w - 10)) - 2), leaf, phone)
  }
  if (apart.size) {
    // The labels get room of their own under the boxes, so they cover nothing.
    const said = lines(tagText(list.filter((b) => apart.has(b.item)).map((b) => b.item)), w - 10)
    const tall = tagHeight(said)
    const wide = Math.min(w, Math.max(...said.map((s) => graphemes(s).length * TAG_CHAR)) + 10)
    P.tags.push({ key: p.id, lines: said, x, y: y + h - tall, w: wide, h: tall })
  }
  for (const b of list) {
    if (b.item.proposed && !apart.has(b.item)) {
      const text = tagText([b.item])
      P.tags.push({ key: `${p.id}|${b.item.key}`, lines: [text], x: b.x + 7, y: b.y + 5, w: Math.ceil(measure(text, 10.5, 600)) + 10, h: TAG_LINE + 2 })
    }
    P.boxes.push(b)
    anchor(P, itemId(b.item.key), b.x + b.w / 2, b.y + b.h / 2)
  }
}

const TALLEST_LOOSE = 380
const TALLEST_STAGE = 6000
const NARROWEST_COLUMN = 140

/** Which panels one level shows and how they are arranged. */
function grid(graph: ZoomGraph, focus: string, W: number, H: number, phone: boolean) {
  const node = graph.nodes.get(focus)!
  const gutter = phone ? 30 : 48
  const gap = phone ? 4 : 8
  const list = node.children.length ? node.children : [focus]
  const isLoose = (id: string) => list.length > 1 && focus === graph.root && Boolean(graph.nodes.get(id)!.loose)
  const loose = list.filter(isLoose)
  const main = list.filter((id) => !isLoose(id))
  // Its share of the stage, but no more on a stage grown to fit many groups, unless its labels need it.
  let looseH = loose.length ? Math.min(Math.round(H * (phone ? 0.34 : 0.32)), TALLEST_LOOSE) : 0
  const needed = Math.max(0, ...loose.map((id) => tagRoom(graph, id, W - gutter)))
  while (needed && looseH < TALLEST_STAGE && bandHeights(looseH, phone).what < needed) looseH += 20
  const gh = H - looseH - (looseH ? gap : 0)
  const gw = W - gutter
  const n = main.length
  const auto = clamp(Math.round(Math.sqrt(((n * gw) / gh) * (phone ? 1 : 0.8))), 1, n)
  // A fixed number of columns halves where each would be too narrow to read its title.
  const fixed = node.columns ?? 0
  const narrow = phone || fixed * NARROWEST_COLUMN + Math.max(0, fixed - 1) * gap > gw
  const cols = node.columns ? Math.min(node.columns, narrow ? 2 : node.columns) : n === 1 ? 1 : phone ? Math.min(3, n) : auto
  const rows = Math.ceil(n / cols)
  const rh = (gh - gap * (rows - 1)) / rows
  return { node, gutter, gap, loose, main, looseH, gh, gw, n, cols, rows, rh }
}


/** The height a panel's What band needs, `width` wide, to hold its proposals' labels under its boxes. */
function tagRoom(graph: ZoomGraph, id: string, width: number): number {
  const said = tagText(itemsOf(graph, graph.nodes.get(id)!).filter((t) => t.proposed))
  // The boxes are inset by 3 a side and 2 above and below, and the label's text by 5.
  return said ? tagHeight(lines(said, width - 16)) + 6 + BOX_ROOM : 0
}

/** `base`, or taller when a level has so many groups that their panels would be crushed, or labels would not fit. */
export function stageHeight(graph: ZoomGraph, focus: string, W: number, base: number, phone: boolean): number {
  const proposals = [...graph.items.values()].some((t) => t.proposed)
  let H = base
  while (H < TALLEST_STAGE) {
    const g = grid(graph, focus, W, H, phone)
    const width = (g.gw - g.gap * (g.cols - 1)) / g.cols
    const needed = proposals ? g.main.map((id) => tagRoom(graph, id, width)) : []
    const what = bandHeights(g.rh, phone).what
    if (g.rh >= SHORTEST_PANEL && needed.every((n) => what >= n)) break
    H += 40
  }
  return H
}

/** Room kept under one place for a host's content. */
export interface SlotRoom {
  place: string
  height: number
}

/** The panel that is this place or holds it, among those `has` knows. */
export function holder(graph: ZoomGraph, place: string, has: (id: string) => boolean): string | null {
  for (let n = graph.nodes.get(place); n; n = n.parent ? graph.nodes.get(n.parent) : undefined) if (has(n.id)) return n.id
  return null
}

/** The space above and below a slot. */
export const SLOT_GAP = 6

export function makePose(graph: ZoomGraph, focus: string, W: number, H: number, phone: boolean, measure: Measure, slot?: SlotRoom): Pose {
  const { node, gutter, gap, loose, main, looseH, gh, gw, n, cols, rows, rh } = grid(graph, focus, W, H, phone)
  const P: Pose = { focus, width: W, height: H, gutter, panels: [], boxes: [], chips: [], tags: [], rows: [], anchors: new Map(), by: new Map() }
  const leaf = !node.children.length

  const panel = (id: string, x: number, y: number, w: number, h: number) => {
    const child = graph.nodes.get(id)!
    const B = bandHeights(h, phone)
    const items = itemsOf(graph, child)
    const how = howBand(items, child)
    const p: Panel = {
      id, node: child, x, y, w, h, B, items,
      health: healthOf(child, items, graph.asOf),
      bands: { why: { ...child.why, y: 0, h: 0 }, where: { ...child.where, y: 0, h: 0 }, how: { ...how, y: 0, h: 0 } },
    }
    P.panels.push(p)
    P.by.set(id, p)
    anchor(P, id, x + w / 2, y + B.hd / 2)
    let cy = y + B.hd
    cells(P, p, "why", cy, B.why, measure)
    cy += B.why
    boxes(P, p, x + 3, cy + 2, w - 6, B.what - 4, leaf, phone, measure)
    cy += B.what
    cells(P, p, "where", cy, B.where, measure)
    cy += B.where
    cells(P, p, "how", cy, B.how, measure, how.bar)
  }

  // Everything below the slot's panel moves down to leave it room: it covers nothing.
  const under = slot && holder(graph, slot.place, (id) => id !== focus && (main.includes(id) || loose.includes(id)))
  const room = slot && (under || slot.place === focus) ? slot.height + SLOT_GAP * 2 : 0
  const slotRow = under && main.includes(under) ? Math.floor(main.indexOf(under) / cols) : rows
  for (let r = 0; r < rows; r++) {
    const inRow = main.slice(r * cols, (r + 1) * cols)
    const cw = (gw - gap * (cols - 1)) / cols
    const y = r * (rh + gap) + (r > slotRow ? room : 0)
    inRow.forEach((id, c) => panel(id, gutter + c * (cw + gap), y, n === 1 ? gw : cw, rh))
    P.rows.push({ y, ...bandHeights(rh, phone) })
  }
  for (const id of loose) {
    const y = gh + gap + (slotRow < rows ? room : 0)
    panel(id, gutter, y, gw, looseH)
    P.rows.push({ y, ...bandHeights(looseH, phone) })
  }
  P.height = H + room
  return P
}

export const panelTop = (p: Panel): Point => [p.x + p.w / 2, p.y + p.B.hd / 2]

export interface Related {
  boxes: Set<Box>
  chips: Set<string>
  panels: Set<string>
  links: Link[]
}

/** The node behind one of the engine's own chips (`#pulls:ID`), else the id itself. */
export const chipTarget = (id: string) => id.replace(/^#[a-z]+:/, "")

/** The items a picked thing stands for. */
export function itemsFor(graph: ZoomGraph, id: string): ZoomItem[] {
  const node = graph.nodes.get(chipTarget(id))
  if (node) return itemsOf(graph, node)
  return [...graph.items.values()].filter((t) => t.links.includes(id))
}

/** What a picked thing is part of (solid) and links across to (dashed). */
export function related(graph: ZoomGraph, P: Pose, sel: { id: string; at?: Point } | null): Related {
  const out: Related = { boxes: new Set(), chips: new Set(), panels: new Set(), links: [] }
  if (!sel) return out
  const at = (id: string) => P.anchors.get(id) ?? []
  const dist = (a: Point, b: Point) => Math.hypot(a[0] - b[0], a[1] - b[1])
  const own = at(sel.id)
  const origin = sel.at && own.some((p) => dist(p, sel.at!) < 3) ? sel.at : own[0]
  if (!origin) return out
  const link = (id: string, dash: boolean, weight = 1) => {
    let to: Point | undefined
    for (const p of at(id)) if (!to || dist(origin, p) < dist(origin, to)) to = p
    if (to && dist(to, origin) > 4) out.links.push({ a: origin, b: to, dash, weight, id })
  }
  const up: Link = { a: origin, b: [P.width / 2, 0], dash: false, weight: 1.4 }
  const key = itemKeyOf(sel.id)
  if (key !== null) {
    const item = graph.items.get(key)
    if (!item) return out
    for (const b of P.boxes) if (b.item.key === key || b.item.parent === key || item.parent === b.item.key) out.boxes.add(b)
    const same = P.boxes.filter((b) => b.item.key === key)
    const mine = same.find((b) => dist([b.x + b.w / 2, b.y + b.h / 2], origin) < 3) ?? same[0]
    const p = mine && P.by.get(mine.panel)
    if (p) {
      out.panels.add(p.id)
      out.links.push({ a: origin, b: panelTop(p), dash: false, weight: 1.4 })
      if (P.panels.length === 1) out.links.push({ ...up, a: panelTop(p) })
    }
    for (const b of [...out.boxes].slice(0, 40))
      if (b.item.key !== key) out.links.push({ a: origin, b: [b.x + b.w / 2, b.y + b.h / 2], dash: false, weight: 0.8 })
    for (const id of item.links) link(id, true)
    if (item.decisionIds.length && mine) link(`#decisions:${mine.panel}`, true)
  } else {
    const set = new Set(itemsFor(graph, sel.id).map((t) => t.key))
    for (const b of P.boxes) if (set.has(b.item.key)) out.boxes.add(b)
    const isPanel = P.by.has(sel.id)
    if (isPanel) out.panels.add(sel.id)
    const byPanel = new Map<string, number>()
    for (const b of out.boxes) byPanel.set(b.panel, (byPanel.get(b.panel) ?? 0) + 1)
    for (const [id, n] of byPanel) {
      if (id === sel.id) continue
      out.panels.add(id)
      out.links.push({ a: origin, b: panelTop(P.by.get(id)!), dash: true, weight: 1 + Math.log10(n) })
    }
    if (isPanel) {
      out.links.push(up)
      for (const c of P.chips) if (c.panel === sel.id && !c.all && c.band !== "how") link(c.id, true, 0.8)
    } else {
      for (const to of at(sel.id)) if (to !== origin && out.links.length < 60) out.links.push({ a: origin, b: to, dash: true, weight: 0.8 })
    }
  }
  out.chips.add(sel.id)
  for (const l of out.links) if (l.id) out.chips.add(l.id)
  return out
}

/** With nothing picked, the root ties groups of different clusters that share items. */
export function bundles(graph: ZoomGraph, P: Pose, most: number): Link[] {
  if (P.focus !== graph.root) return []
  const holding = new Map<string, Panel[]>()
  for (const p of P.panels) {
    if (!p.node.cluster) continue
    for (const t of p.items) holding.set(t.key, [...(holding.get(t.key) ?? []), p])
  }
  const pairs = new Map<string, { a: Panel; b: Panel; n: number }>()
  for (const panels of holding.values())
    for (const a of panels)
      for (const b of panels) {
        if (a.id >= b.id || a.node.cluster === b.node.cluster) continue
        const k = `${a.id}~${b.id}`
        const pair = pairs.get(k) ?? { a, b, n: 0 }
        pair.n++
        pairs.set(k, pair)
      }
  const mid = (p: Panel): Point => [p.x + p.w / 2, p.y + p.h / 2]
  return [...pairs.values()]
    .sort((x, y) => y.n - x.n)
    .slice(0, most)
    .map(({ a, b, n }) => ({ a: mid(a), b: mid(b), dash: true, weight: 0.8 + Math.log10(n) * 1.1, soft: true }))
}
