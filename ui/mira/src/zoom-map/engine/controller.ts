/** Zoom state, motion and input. Holds no React; the component listens for changes. */
import { Painter, readPalette } from "./draw"
import { bundles, chipTarget, clamp, holder, makePose, panelTop, stageHeight, related, SLOT_GAP, type Box, type Chip, type Panel, type Point, type Pose, type SlotRoom, type Tag } from "./layout"
import { heldId, itemId, itemKeyOf, itemPath, pathTo } from "./model"
import type { ZoomGraph } from "./types"

export interface Selection {
  id: string
  at?: Point
  hit?: Hit
}
export interface Hit {
  id: string
  at: Point
  chip?: Chip
  box?: Box
  panel?: Panel
}
export interface SheetRequest {
  /** A band's full chip list, a group's pull requests or its decisions. */
  kind: "chips" | "pulls" | "decisions" | "linked"
  id: string
  chips?: { id: string; label: string }[]
  band?: string
}
export interface ZoomView {
  /** Root first, down to the level shown. */
  path: string[]
  settled: boolean
  selected: Selection | null
  height: number
  /** The stage's own width, which picks the layout. */
  width: number
  /** The node id or `t:KEY` pointed out; empty when nothing is. */
  marking: string
  /** Outlines of the marked place, on the stage. */
  marked: Rect[]
  /** Chips of the proposed and just filed tickets drawn. */
  tags: Tag[]
  /** Where the host's slot goes, when its place is drawn. */
  slot: (Rect & { place: string }) | null
}
export interface Rect {
  x: number
  y: number
  w: number
  h: number
}

/** A slot under a narrow panel is still this wide. */
const SLOT_WIDTH = 280
/** A marked box smaller than this is outlined at this size. */
const SMALLEST_MARK = 10

/** What one input, the wheel or a touch pinch, has gathered toward a step under reduced motion. */
interface Gesture {
  stepped: number
  took: boolean
  at: Point
}
const gesture = (): Gesture => ({ stepped: 0, took: false, at: [0, 0] })

export const inSlot = (target: EventTarget | null) => target instanceof Element && target.closest("[data-zoom-slot]") !== null

const lerp = (a: number, b: number, u: number) => a + (b - a) * u
const reducedMotion = () => typeof matchMedia === "function" && matchMedia("(prefers-reduced-motion: reduce)").matches
/** Without a measured width (a hidden tab, a test) the canvas lays out at this. */
const FALLBACK_WIDTH = 960
/** A stage narrower than this takes the phone layout, wherever it is drawn. */
export const PHONE_STAGE = 660
/** A phone stage turns wide only this far past it, so a scrollbar that comes and goes cannot flip it. */
const SCROLLBAR = 20
const STEP_KEYS = ["ArrowRight", "ArrowLeft", "ArrowDown", "ArrowUp", "PageDown", "PageUp", "Home", "End"]
const PAGE_ROWS = 10
/** Pixels in one line and one page of a wheel that does not count in pixels. */
const WHEEL_LINE = 40
const WHEEL_PAGE = 800
/** The longest canvas side every browser still draws. It also keeps the area within iOS Safari's limit. */
const MAX_BITMAP = 4096

const boxHit = (P: Pose, b: Box): Hit => ({ id: itemId(b.item.key), at: [b.x + b.w / 2, b.y + b.h / 2], box: b, panel: P.by.get(b.panel) })

/** The hit `by` rows below `from` that is nearest across. Past either end, the first or last hit. */
function inRow(hits: Hit[], from: Hit, by: number): number {
  const rows = [...new Set(hits.map((h) => h.at[1]))].sort((a, b) => a - b)
  const y = rows[rows.indexOf(from.at[1]) + by]
  if (y === undefined) return by < 0 ? 0 : hits.length - 1
  const off = (h: Hit) => Math.abs(h.at[0] - from.at[0])
  return hits.indexOf(hits.filter((h) => h.at[1] === y).reduce((a, b) => (off(b) < off(a) ? b : a)))
}

export class ZoomController {
  private graph: ZoomGraph
  private path: string[]
  private depth = 0
  private selected: Selection | null = null
  private hover: Selection | null = null
  private poses = new Map<string, Pose>()
  private painter: Painter
  private W = 0
  private H = 0
  private phone = false
  private frame = 0
  private anim: { from: number; to: number; t0: number; ms: number } | null = null
  private points = new Map<number, Point>()
  private down: { p: Point; id: number; moved: boolean } | null = null
  private pinch: { d: number; dir: number } | null = null
  private wheelTimer: ReturnType<typeof setTimeout> | undefined
  /** Where zooming out past the root goes, such as another page. */
  beyond: (() => void) | undefined
  /** How far the gesture under way has pulled out past the root. */
  private past = 0
  /** A wheel gesture under way, and whether it began at the root. */
  private burst: { rooted: boolean; timer: ReturnType<typeof setTimeout> } | null = null
  private pinchRooted = false
  private wheeled = gesture()
  private pinched = gesture()
  /** A tap on a quiet group's count of older work. */
  onOlder: (id: string) => void = () => {}
  /** The stage is taller than the window asks, to fit a level with many groups. */
  private grown = false
  private stageTop = 0
  private dead = false
  /** A node id, or `t:KEY`, the host wants pointed out. */
  private marking = ""
  private slot: SlotRoom | null = null
  /** The stage's height with the slot's room. */
  private full = 0

  private canvas: HTMLCanvasElement
  private stage: HTMLElement
  private onView: (v: ZoomView) => void
  private onSheet: (s: SheetRequest) => void

  constructor(canvas: HTMLCanvasElement, stage: HTMLElement, graph: ZoomGraph, onView: (v: ZoomView) => void, onSheet: (s: SheetRequest) => void) {
    this.canvas = canvas
    this.stage = stage
    this.graph = graph
    this.onView = onView
    this.onSheet = onSheet
    this.path = [graph.root]
    this.painter = new Painter(canvas.getContext("2d"))
    this.painter.palette = readPalette(stage)
  }

  destroy() {
    this.dead = true
    cancelAnimationFrame(this.frame)
    clearTimeout(this.wheelTimer)
    clearTimeout(this.burst?.timer)
  }

  /** A fresh node set keeps the place as far as it still exists. */
  setGraph(graph: ZoomGraph) {
    if (graph === this.graph) return
    this.graph = graph
    const keep = this.path.slice(0, this.level + 1)
    // The ancestry is read again: a ticket or group can have moved, or one above it gone.
    const open = itemKeyOf(keep[keep.length - 1]!)
    const held = [...keep].reverse().find((id) => graph.nodes.has(id))
    this.path = open !== null && graph.items.has(open) ? itemPath(graph, open, keep) : held ? pathTo(graph, held) : [graph.root]
    this.depth = this.path.length - 1
    this.anim = null
    const picked = this.selected
    this.selected = this.hover = null
    // What a gesture gathered on the old node set does not carry into the new one. A wheel
    // gesture keeps its marks, and the timers that end it.
    this.wheeled.stepped = this.pinched.stepped = 0
    this.past = 0
    // A touch pinch ends here, with its step and its fingers: one still down joins no later pinch.
    if (this.pinch) {
      this.pinch = null
      this.pinched.took = false
      this.points.clear()
    }
    this.poses.clear()
    this.resize()
    // The pick stays where the new set still draws it.
    this.selected = picked
    this.selected = this.repick()
    this.emit()
  }

  /** Points out a place or `t:KEY`; an empty string points out nothing. */
  mark(id: string) {
    if (id === this.marking) return
    this.marking = id
    this.emit()
  }

  /** Keeps `height` free under `place` for a host's content. */
  makeRoom(slot: SlotRoom | null) {
    if (slot?.place === this.slot?.place && slot?.height === this.slot?.height) return
    this.slot = slot
    this.poses.clear()
    this.resize()
    this.selected = this.repick()
    this.emit()
  }

  /** The ids from the root to the place on screen. */
  get place(): string[] {
    return this.path.slice(0, this.level + 1)
  }

  restyle() {
    // The fonts can be ready after the canvas has gone.
    if (this.dead) return
    this.painter.palette = readPalette(this.stage)
    this.painter.forgetWidths()
    this.poses.clear()
    // New text widths can move a picked chip, so read it from the new layout.
    this.selected = this.repick()
    this.hover = null
    this.emit()
  }

  resize() {
    // A hidden stage has no width and no place: it keeps the ones it had.
    const wide = Math.floor(this.stage.clientWidth)
    const W = wide || this.W || FALLBACK_WIDTH
    this.phone = W < PHONE_STAGE + (this.phone ? SCROLLBAR : 0)
    const focus = this.graph.nodes.get(this.path[this.canvasLevel]!)!
    const cards = focus.children.length || 1
    // Where the stage sits in the unscrolled page, so scrolling does not change its size.
    if (wide) {
      this.stageTop = this.stage.getBoundingClientRect().top
      for (let el = this.stage.parentElement; el; el = el.parentElement) this.stageTop += el.scrollTop
    }
    const base = this.phone
      ? Math.round(clamp(Math.ceil(cards / 3) * 92 + 170, 460, 1100))
      : Math.round(clamp(window.innerHeight - this.stageTop - 130, 520, 900))
    const H = stageHeight(this.graph, focus.id, W, base, this.phone)
    this.grown = H > base
    const resized = W !== this.W || H !== this.H
    if (resized) this.poses.clear()
    this.W = W
    this.H = H
    // An open ticket's page covers the slot, so it takes none of its room.
    const full = this.atItem && this.depth === this.level ? H : this.pose(this.canvasLevel).height
    if (resized || full !== this.full) {
      this.full = full
      // A very tall stage draws at a lower density rather than not at all.
      const dpr = Math.min(2, window.devicePixelRatio || 1, MAX_BITMAP / W, MAX_BITMAP / full)
      this.canvas.width = Math.floor(W * dpr)
      this.canvas.height = Math.floor(full * dpr)
      this.canvas.style.width = `${W}px`
      this.canvas.style.height = `${full}px`
      this.painter.g?.setTransform(dpr, 0, 0, dpr, 0, 0)
      this.selected = this.repick()
      this.hover = null
    }
    this.emit()
  }

  /** A pick outlives a new layout: the same group, or the same panel's copy of a chip or ticket, read again. */
  private repick(): Selection | null {
    if (!this.selected) return null
    const P = this.pose(this.canvasLevel)
    const { hit } = this.selected
    // A proposal is known by the host's id, whatever key its box or ticket has now.
    const proposal = hit?.box?.item.proposalId
    const now = proposal === undefined ? undefined : [...this.graph.items.values()].find((t) => t.proposalId === proposal)
    // A removed proposal's box takes its pick with it: another may now hold its key.
    if (proposal !== undefined && !now && hit?.box?.item.noPage) return null
    const id = now ? itemId(now.key) : heldId(this.graph, this.selected.id)
    const again = (next: Hit): Selection => ({ id: next.id, at: next.at, hit: next })
    if (hit?.chip) {
      const old = hit.chip
      const drawn = P.chips.find((q) => q.id === id && q.panel === old.panel)
      // A chip that no longer fits is folded into its band's "+N" chip, where its anchor now is.
      const more = drawn ? undefined : P.chips.find((q) => q.panel === old.panel && q.band === old.band && q.all?.some((o) => o.id === id))
      const chip = drawn ?? (more && { ...old, x: more.x, y: more.y, w: more.w, h: more.h, size: more.size })
      return chip ? again({ id, at: [chip.x + chip.w / 2, chip.y + chip.h / 2], chip }) : null
    }
    const key = itemKeyOf(id)
    if (key === null) {
      const panel = P.by.get(id)
      return panel ? again({ id, at: panelTop(panel), panel }) : null
    }
    const copies = P.boxes.filter((b) => b.item.key === key)
    // A ticket can have moved to another group, and a proposal's real one can sit elsewhere.
    const box = copies.find((b) => b.panel === hit?.box?.panel) ?? copies[0]
    return box ? again(boxHit(P, box)) : null
  }

  private get level() {
    return Math.round(this.depth)
  }

  /** The level whose groups are on the canvas: an open item covers its group. */
  private get canvasLevel() {
    return itemKeyOf(this.path[this.level]!) === null ? this.level : this.level - 1
  }

  private pose(i: number): Pose {
    const focus = this.path[i]!
    let P = this.poses.get(focus)
    if (!P) {
      P = makePose(this.graph, focus, this.W, this.H, this.phone, this.painter.measure, this.slot ?? undefined)
      this.poses.set(focus, P)
      if (this.poses.size > 30) this.poses.delete(this.poses.keys().next().value!)
    }
    return P
  }

  private emit() {
    const settled = !this.anim && this.depth === this.level
    this.onView({ path: this.place, settled, selected: this.selected, marking: this.marking, height: this.full || this.H, width: this.W, ...this.overlays(settled) })
    this.ask()
  }

  /** What the host's marks look like on the level at rest. An item's page covers them all. */
  private overlays(settled: boolean): Pick<ZoomView, "marked" | "tags" | "slot"> {
    const none = { marked: [], tags: [], slot: null }
    if (!settled || !this.W || this.atItem) return none
    const P = this.pose(this.level)
    const rect = ({ x, y, w, h }: Rect): Rect => ({ x, y, w, h })
    const tags = P.tags
    const whole: Rect = { x: 0, y: 0, w: this.W, h: this.full }
    const panelOf = (place: string) => {
      const id = holder(this.graph, place, (n) => n !== P.focus && P.by.has(n))
      return id ? P.by.get(id)! : null
    }
    let marked: Rect[] = []
    const key = itemKeyOf(heldId(this.graph, this.marking))
    if (key !== null)
      marked = P.boxes
        .filter((b) => b.item.key === key)
        .map((b) => ({ x: b.x, y: b.y, w: Math.max(SMALLEST_MARK, b.w), h: Math.max(SMALLEST_MARK, b.h) }))
    else if (this.marking === P.focus) marked = [whole]
    else {
      const p = panelOf(this.marking)
      if (p) marked = [rect(p)]
    }
    let slot: ZoomView["slot"] = null
    if (this.slot) {
      const p = panelOf(this.slot.place)
      if (p || this.slot.place === P.focus) {
        const w = Math.min(this.W, Math.max(SLOT_WIDTH, p?.w ?? this.W - P.gutter))
        const x = clamp(p?.x ?? P.gutter, 0, this.W - w)
        // Under the whole row of its panel; under the drawing for the open place.
        const y = (p ? p.y + p.h : this.full - this.slot.height - SLOT_GAP * 2) + SLOT_GAP
        slot = { x, y, w, h: this.slot.height, place: this.slot.place }
      }
    }
    return { marked, tags, slot }
  }

  private ask() {
    if (!this.frame) this.frame = requestAnimationFrame(this.tick)
  }

  private tick = (now: number) => {
    this.frame = 0
    if (this.anim) {
      const u = clamp((now - this.anim.t0) / this.anim.ms, 0, 1)
      this.depth = lerp(this.anim.from, this.anim.to, 1 - (1 - u) ** 3)
      if (u === 1) {
        this.depth = this.anim.to
        this.anim = null
        this.arrived()
      } else this.ask()
    }
    this.draw()
  }

  private go(to: number, ms = 420) {
    this.hover = null
    // Nowhere to move to, such as the crumb of the page on show: arrive at once.
    if (reducedMotion() || (!this.anim && to === this.depth)) {
      this.anim = null
      this.depth = to
      this.arrived()
      return
    }
    this.anim = { from: this.depth, to, t0: performance.now(), ms: ms * clamp(Math.abs(to - this.depth), 0.4, 1.4) }
    this.emit()
  }

  private arrived() {
    if (this.depth === this.level) this.path.length = this.level + 1
    const focus = this.path[this.canvasLevel]!
    if (this.phone || this.grown || this.slot || stageHeight(this.graph, focus, this.W, this.H, this.phone) > this.H) this.resize()
    else this.emit()
  }

  /** A button, key or link takes over: a wheel that has not settled yet is dropped. */
  private halt() {
    clearTimeout(this.wheelTimer)
    this.wheeled = gesture()
    this.pinched = gesture()
  }

  /** Ends a move under way, so the next one starts from where it was going. */
  private land() {
    if (!this.anim) return
    this.depth = this.anim.to
    this.anim = null
    this.arrived()
  }

  private push(id: string) {
    this.path.length = this.level + 1
    this.path.push(id)
    this.keepOnly(id)
    this.go(this.level + 1)
  }

  /** Zooming onto the picked item's own page keeps the pick; any other move drops it. */
  private keepOnly(target: string) {
    if (itemKeyOf(target) === null || this.selected?.id !== target) this.selected = null
  }

  jump(path: string[], keep = false) {
    this.halt()
    this.anim = null
    this.path = [...path]
    this.depth = path.length - 1
    this.hover = null
    if (!keep) this.selected = null
    this.arrived()
    if (!reducedMotion()) {
      this.canvas.classList.remove("pz-leap")
      void this.canvas.offsetWidth
      this.canvas.classList.add("pz-leap")
    }
  }

  /** Back to a level of the trail. */
  zoomTo(level: number) {
    this.halt()
    this.selected = null
    this.go(level)
  }

  out() {
    this.halt()
    this.stepOut()
  }

  /** One level out. A gesture comes here direct, so it leaves the other gesture as it is. */
  private stepOut() {
    this.land()
    if (this.level === 0) return this.beyond?.()
    // Leaving an item's page keeps its pick, so the keys go on from there.
    if (!this.atItem) this.selected = null
    this.go(this.level - 1)
  }

  private get atItem() {
    return itemKeyOf(this.path[this.level]!) !== null
  }

  private hitBox(P: Pose, x: number, y: number, slack = 0): Box | null {
    let best: Box | null = null
    let d = slack + 1
    for (const b of P.boxes) {
      if (x >= b.x && x < b.x + b.w && y >= b.y && y < b.y + b.h) return b
      if (slack) {
        const v = Math.hypot(Math.max(b.x - x, 0, x - b.x - b.w), Math.max(b.y - y, 0, y - b.y - b.h))
        if (v < d) {
          d = v
          best = b
        }
      }
    }
    return best
  }

  private panelAt(P: Pose, x: number, y: number) {
    return P.panels.find((q) => x >= q.x && x <= q.x + q.w && y >= q.y && y <= q.y + q.h)
  }

  /** What zooming in from here would open: what holds the picked thing, else what is under the pointer. */
  private wayIn(x?: number, y?: number): string | null {
    const focus = this.path[this.level]!
    const node = this.graph.nodes.get(focus)
    if (!node) return null
    const P = this.pose(this.level)
    if (x === undefined && this.selected) {
      // A chip or ticket can be drawn in several panels: the pick names which, wherever a new layout put it.
      const own = this.selected.hit?.chip?.panel ?? this.selected.hit?.box?.panel
      if (node.children.length && own && P.by.has(own)) return own
      const at = P.anchors.get(this.selected.id)?.[0]
      if (at) [x, y] = at
    }
    if (!node.children.length) {
      const b = this.hitBox(P, x ?? this.W / 2, y ?? this.H / 2, this.W)
      return b && !b.item.noPage ? itemId(b.item.key) : null
    }
    if (x === undefined) return P.panels[0]?.id ?? null
    return this.panelAt(P, x, y!)?.id ?? null
  }

  into(x?: number, y?: number) {
    this.halt()
    this.stepIn(x, y)
  }

  private stepIn(x?: number, y?: number) {
    this.land()
    const id = this.wayIn(x, y)
    if (id) this.push(id)
  }

  private hit(x: number, y: number, touch: boolean): Hit | null {
    if (!this.graph.nodes.has(this.path[this.level]!)) return null
    const P = this.pose(this.level)
    const chip = P.chips.find((q) => x >= q.x && x <= q.x + q.w && y >= q.y && y <= q.y + q.h)
    // The state tally only informs: it opens nothing, and nor does the panel under it.
    if (chip?.id.startsWith("#states:")) return null
    if (chip) return { id: chip.id, at: [chip.x + chip.w / 2, chip.y + chip.h / 2], chip }
    const box = this.hitBox(P, x, y)
    const panel = this.panelAt(P, x, y)
    // At the last group level the box is all there is to aim at, however small.
    const leaf = !this.graph.nodes.get(this.path[this.level]!)!.children.length
    if (box && (leaf || box.w >= (touch ? 22 : 3))) return { id: itemId(box.item.key), at: [box.x + box.w / 2, box.y + box.h / 2], box, panel }
    return panel ? { id: panel.id, at: panelTop(panel), panel } : null
  }

  open(h: Hit | undefined) {
    if (!h) return
    if (h.chip?.all) return this.onSheet({ kind: "chips", id: h.chip.panel, chips: h.chip.all, band: h.chip.band })
    if (h.id.startsWith("#older:")) return this.onOlder(chipTarget(h.id))
    if (h.id.startsWith("#decisions:")) return this.onSheet({ kind: "decisions", id: chipTarget(h.id) })
    if (h.id.startsWith("#pulls:")) return this.onSheet({ kind: "pulls", id: chipTarget(h.id) })
    const focus = this.graph.nodes.get(this.path[this.level]!)
    if (!focus) return
    const id = chipTarget(h.id)
    const key = itemKeyOf(id)
    if (key !== null) {
      // A box too small to aim at opens its group instead.
      if (h.box && h.box.w < 8 && focus.children.length && h.panel) return this.push(h.panel.id)
      const item = this.graph.items.get(key)
      if (!item || item.noPage) return
      const under = this.path.slice(0, this.level + 1)
      if (h.panel && h.panel.id !== focus.id) under.push(h.panel.id)
      return this.jump(itemPath(this.graph, key, under), true)
    }
    if (focus.children.includes(id)) return this.push(id)
    // The open group itself: its title or blank space points at no one ticket.
    if (id === focus.id) return
    if (this.graph.nodes.has(id)) return this.jump(pathTo(this.graph, id), true)
    this.onSheet({ kind: "linked", id, chips: h.chip ? [h.chip] : undefined })
  }

  /** Travel to a node or an item from outside the canvas. */
  /** Whether `travel` can reach `to` in the node set as it is now. */
  holds(to: string): boolean {
    const id = heldId(this.graph, to)
    const key = itemKeyOf(id)
    if (key === null) return this.graph.nodes.has(id)
    const item = this.graph.items.get(key)
    return item !== undefined && !item.noPage
  }

  travel(to: string) {
    const id = heldId(this.graph, to)
    const key = itemKeyOf(id)
    if (key === null) return this.jump(pathTo(this.graph, id))
    const item = this.graph.items.get(key)
    if (item && !item.noPage) this.jump(itemPath(this.graph, key, this.place))
  }

  openSelected() {
    this.open(this.selected?.hit)
  }

  clear() {
    this.selected = null
    this.emit()
  }

  /** The keys walk the groups, or the items at the last level. */
  private step(key: string) {
    const P = this.pose(this.canvasLevel)
    const leaf = !this.graph.nodes.get(P.focus)!.children.length
    const hits: Hit[] = leaf
      ? P.boxes.map((b) => boxHit(P, b))
      : P.panels.map((p) => ({ id: p.id, at: panelTop(p), panel: p }))
    if (!hits.length) return
    const i = hits.findIndex((h) => h.id === this.selected?.id)
    const down = (by: number) => () => inRow(hits, hits[i]!, by)
    const to: Record<string, () => number> = {
      ArrowRight: () => i + 1,
      ArrowLeft: () => i - 1,
      ArrowDown: down(1),
      ArrowUp: down(-1),
      PageDown: down(PAGE_ROWS),
      PageUp: down(-PAGE_ROWS),
      Home: () => 0,
      End: () => hits.length - 1,
    }
    const next = i < 0 && key !== "End" ? 0 : clamp(to[key]!(), 0, hits.length - 1)
    const hit = hits[next]!
    this.selected = { id: hit.id, at: hit.at, hit }
    this.emit()
    this.reveal(hit.box ?? hit.panel!)
  }

  /** The stage can be taller than the window: bring a pick into view. */
  private reveal(at: { x: number; y: number; h: number }) {
    const mark = document.createElement("span")
    Object.assign(mark.style, { position: "absolute", left: `${at.x}px`, top: `${at.y}px`, width: "1px", height: `${Math.min(at.h, 200)}px` })
    this.stage.append(mark)
    mark.scrollIntoView?.({ block: "nearest", inline: "nearest" })
    mark.remove()
  }

  /** Returns true when the key was used. */
  key(key: string, onCanvas: boolean): boolean {
    const zoom = key === "Escape" || key === "-" || key === "+" || key === "="
    // A key left to the page, such as Tab, leaves a move under way alone.
    if (!zoom && !(onCanvas && (key === "Enter" || STEP_KEYS.includes(key)))) return false
    this.land()
    const open = itemKeyOf(this.path[this.level]!) !== null
    if (key === "Escape") {
      if (this.selected && !open) this.clear()
      else this.out()
    } else if (key === "-") this.out()
    else if (key === "+" || key === "=") this.into()
    else if (!onCanvas || open) return false
    else if (key === "Enter") {
      if (this.selected) this.openSelected()
      else this.into()
    } else this.step(key)
    return true
  }

  /** Zoom by part of a level. False when there is nowhere to go. */
  private scrub(delta: number, x: number, y: number, by: Gesture): boolean {
    if (reducedMotion()) {
      // No motion between levels: gather the gesture and step one whole level.
      // One step a gesture: the rest of it is used up, and keeps it from settling.
      if (by.took) return true
      if (delta > 0 ? this.wayIn(x, y) === null : this.level === 0) return false
      by.stepped += delta
      by.at = [x, y]
      if (Math.abs(by.stepped) >= 0.5) {
        if (by.stepped > 0) this.stepIn(x, y)
        else this.stepOut()
        by.stepped = 0
        by.took = true
      }
      return true
    }
    let L = Math.floor(this.depth + 1e-6)
    if (this.depth - L < 0.001) {
      if (delta < 0 && L > 0) this.depth = L - 1 + 0.999
      else if (delta > 0) {
        const id = this.wayIn(x, y)
        if (!id) return false
        this.path.length = L + 1
        this.path.push(id)
      } else return false
      L = Math.floor(this.depth + 1e-6)
    }
    // Only a gesture that moves takes over from a move under way.
    this.anim = null
    this.depth = clamp(this.depth + delta, L, L + 1)
    this.hover = null
    // A pick belongs to the level it was made on. An item's page and its group share it.
    this.keepOnly(this.path[L + 1]!)
    this.emit()
    return true
  }

  private settle(dir: number, by: Gesture) {
    const { stepped, took, at } = by
    by.stepped = 0
    by.took = false
    if (reducedMotion()) {
      // A short gesture, such as one notch, still moves one level, as it does with motion.
      if (took || Math.abs(stepped) <= 0.12) return
      if (stepped > 0) this.stepIn(...at)
      // The other input may have reached the root since: only a button or key leaves from there.
      else if (this.level > 0) this.stepOut()
      return
    }
    const L = Math.floor(this.depth + 1e-6)
    const f = this.depth - L
    if (f < 0.001) {
      this.depth = L
      return this.arrived()
    }
    this.go(dir > 0 ? (f > 0.12 ? L + 1 : L) : f < 0.88 ? L : L + 1, 260)
  }

  private get atRoot() {
    return this.depth === 0 && !this.anim
  }

  /** A pinch that began at the root and keeps going leaves it. */
  private pull(delta: number) {
    this.past -= delta
    if (this.past < 0.5) return
    this.past = 0
    this.beyond!()
  }

  private spot(e: { clientX: number; clientY: number }): Point {
    const r = this.canvas.getBoundingClientRect()
    return [e.clientX - r.left, e.clientY - r.top]
  }

  private endBurst() {
    clearTimeout(this.burst?.timer)
    this.burst = null
  }

  /** Counts a wheel pinch into its gesture. True when it pulls out past the root. */
  private pinchedOut(d: number): boolean {
    clearTimeout(this.burst?.timer)
    const rooted = this.burst ? this.burst.rooted : this.atRoot
    if (!this.burst) this.past = 0
    this.burst = { rooted, timer: setTimeout(() => (this.burst = null), 200) }
    return d < 0 && rooted && this.atRoot
  }

  wheel = (e: WheelEvent) => {
    // The host's slot keeps its own scrolling.
    if (inSlot(e.target)) return
    const unit = e.deltaMode === 1 ? WHEEL_LINE : e.deltaMode === 2 ? WHEEL_PAGE : 1
    const d = -clamp(e.deltaY * unit, -160, 160) * (e.ctrlKey ? 0.012 : 0.0032)
    // On an item's page a plain wheel scrolls; only a pinch (ctrl) zooms.
    // Part way through a zoom is not yet on the page.
    const onPage = this.atItem && this.depth === this.level
    // A stage taller than the window scrolls the same way, to reach what is below.
    const tall = this.depth === this.level && this.full > window.innerHeight
    // A plain wheel ends a pinch, so two short pinches never add up to leaving.
    if (!e.ctrlKey) this.endBurst()
    if (!d || ((onPage || tall) && !e.ctrlKey)) return
    // Only a pinch leaves the page; a plain wheel at the root still scrolls.
    if (e.ctrlKey && this.pinchedOut(d) && this.beyond) {
      e.preventDefault()
      return this.pull(d)
    }
    const [x, y] = this.spot(e)
    // Keep the page still while the canvas can zoom; otherwise it scrolls.
    if (!this.scrub(d, x, y, this.wheeled)) return
    e.preventDefault()
    clearTimeout(this.wheelTimer)
    this.wheelTimer = setTimeout(() => this.settle(Math.sign(d), this.wheeled), 130)
  }

  pointerDown(e: PointerEvent) {
    // Only the primary mouse button picks or opens.
    if (e.pointerType === "mouse" && e.button > 0) return
    this.points.set(e.pointerId, this.spot(e))
    if (this.points.size === 1) this.down = { p: this.spot(e), id: e.pointerId, moved: false }
    else if (this.points.size === 2) {
      const [a, b] = [...this.points.values()]
      this.pinch = { d: Math.hypot(a![0] - b![0], a![1] - b![1]), dir: 0 }
      this.down = null
      this.past = 0
      this.pinchRooted = this.atRoot
    }
  }

  pointerMove(e: PointerEvent) {
    const p = this.spot(e)
    if (!this.points.has(e.pointerId)) {
      if (e.pointerType !== "mouse" || this.anim || this.depth !== this.level) return
      const h = this.hit(...p, false)
      const was = this.hover?.id
      this.hover = h ? { id: h.id, at: h.at } : null
      this.canvas.style.cursor = h ? "pointer" : "default"
      if (h?.id !== was || h?.box) this.ask()
      return
    }
    this.points.set(e.pointerId, p)
    if (this.pinch && this.points.size >= 2) {
      const [a, b] = [...this.points.values()]
      const d = Math.hypot(a![0] - b![0], a![1] - b![1])
      const k = Math.log(d / this.pinch.d)
      if (Math.abs(k) > 0.004) {
        this.pinch.dir = Math.sign(k)
        if (this.beyond && k < 0 && this.pinchRooted && this.atRoot) this.pull(k * 1.2)
        else this.scrub(k * 1.2, (a![0] + b![0]) / 2, (a![1] + b![1]) / 2, this.pinched)
        this.pinch.d = d
      }
      return
    }
    if (this.down && Math.hypot(p[0] - this.down.p[0], p[1] - this.down.p[1]) > 9) this.down.moved = true
  }

  pointerUp(e: PointerEvent) {
    this.points.delete(e.pointerId)
    if (this.pinch) {
      if (this.points.size < 2) {
        const dir = this.pinch.dir
        this.pinch = null
        this.settle(dir, this.pinched)
      }
      return
    }
    const d = this.down
    if (!d || e.pointerId !== d.id) return
    this.down = null
    // An item's page handles its own taps.
    if (d.moved || e.type !== "pointerup" || this.anim || this.atItem) return
    const touch = e.pointerType !== "mouse"
    const h = this.hit(...d.p, touch)
    if (!h) return this.clear()
    const again = this.selected?.id === h.id
    this.selected = { id: h.id, at: h.at, hit: h }
    this.emit()
    // A first tap shows what connects; the second opens.
    if (!touch || again) this.open(h)
  }

  pointerLeave(e: PointerEvent) {
    if (e.pointerType !== "mouse") return
    // The mouse is not captured, so a release outside the stage is never seen.
    this.points.delete(e.pointerId)
    if (this.down?.id === e.pointerId) this.down = null
    if (!this.hover) return
    this.hover = null
    this.ask()
  }

  private draw() {
    const g = this.painter.g
    if (!g) return
    const { painter, W, H, phone } = this
    g.clearRect(0, 0, W, Math.max(H, this.full))
    const i = Math.floor(this.depth + 1e-6)
    const f = this.depth - i
    const atItem = itemKeyOf(this.path[i]!) !== null
    const A = this.pose(atItem ? i - 1 : i)
    const still = (x: number, y: number): [number, number] => [x, y]
    if (f < 0.001 || atItem) {
      const sel = this.hover ?? this.selected
      const rel = related(this.graph, A, sel)
      const dim = rel.links.length > 0 || rel.boxes.size > 0
      painter.panels(A, dim ? 0.45 : 1, still, W, H)
      painter.labels(A, 1, phone)
      painter.boxes(A.boxes, dim ? 0.28 : 1)
      painter.chips(A.chips, dim ? 0.4 : 1)
      if (dim) {
        painter.boxes([...rel.boxes], 1)
        painter.chips(A.chips.filter((c) => rel.chips.has(c.id) || rel.panels.has(c.panel)), 1)
        painter.links(rel.links, 1)
      } else painter.links(bundles(this.graph, A, phone ? 6 : 10), 1)
      return
    }
    const next = this.path[i + 1]!
    const e = f * f * (3 - 2 * f)
    const nextKey = itemKeyOf(next)
    if (nextKey !== null) {
      painter.panels(A, 1, still, W, H)
      painter.labels(A, 1, phone)
      painter.boxes(A.boxes, 1 - e * 0.7)
      painter.chips(A.chips, 1)
      const b = A.boxes.find((q) => q.item.key === nextKey)
      if (b) {
        g.fillStyle = painter.palette.raise
        g.strokeStyle = painter.palette.ink
        painter.rect(lerp(b.x, 0, e), lerp(b.y, 0, e), lerp(b.w, W, e), lerp(b.h, H, e), 8)
        g.fill()
        g.stroke()
      }
      return
    }
    const B = this.pose(i + 1)
    const R = A.by.get(next) ?? A.panels[0]!
    const F = { x: A.gutter, y: 0, w: W - A.gutter, h: H }
    const out = (x: number, y: number): [number, number] => [lerp(x, F.x + ((x - R.x) * F.w) / R.w, e), lerp(y, F.y + ((y - R.y) * F.h) / R.h, e)]
    const into = (x: number, y: number): [number, number] => [lerp(R.x + ((x - F.x) * R.w) / F.w, x, e), lerp(R.y + ((y - F.y) * R.h) / F.h, y, e)]
    painter.panels(A, 1 - e, out, W, H)
    painter.panels(B, e, into, W, H)
    painter.labels(A, Math.max(0, 1 - e * 2), phone)
    painter.labels(B, Math.max(0, e * 2 - 1), phone)
    const there = new Map(B.boxes.map((b) => [b.item.key, b]))
    const moving: Box[] = []
    const leaving: Box[] = []
    const coming: Box[] = []
    const met = new Set<string>()
    const through = (b: Box, m: typeof out): Box => {
      const [x, y] = m(b.x, b.y)
      const [x2, y2] = m(b.x + b.w, b.y + b.h)
      return { ...b, x, y, w: x2 - x, h: y2 - y }
    }
    for (const a of A.boxes) {
      // A ticket can sit in several groups: only the one being opened moves.
      const b = a.panel === R.id ? there.get(a.item.key) : undefined
      if (b && !met.has(a.item.key)) {
        met.add(a.item.key)
        moving.push({ ...b, x: lerp(a.x, b.x, e), y: lerp(a.y, b.y, e), w: lerp(a.w, b.w, e), h: lerp(a.h, b.h, e) })
      } else leaving.push(through(a, out))
    }
    for (const b of B.boxes) if (!met.has(b.item.key)) coming.push(through(b, into))
    const seen = (b: Box) => b.x < W && b.y < H && b.x + b.w > 0 && b.y + b.h > 0
    painter.boxes(leaving.filter(seen), 1 - e)
    painter.boxes(coming.filter(seen), e)
    painter.boxes(moving.filter(seen), 1)
    if (e > 0.7) painter.chips(B.chips, (e - 0.7) / 0.3)
    if (e < 0.3) painter.chips(A.chips, 1 - e / 0.3)
  }
}
