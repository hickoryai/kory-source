/**
 * The zoom canvas and everything around it, for any prepared node set.
 * A host gives it a width and nothing else: the layout follows that width, and
 * the side list is drawn inside the engine.
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from "react"

import { Button } from "@/components/ui/button"
import { Sheet, SheetContent, SheetHeader, SheetTitle } from "@/components/ui/sheet"
import type { PlanGraph } from "../data"
import { cn } from "@/lib/utils"

import { inSlot, ZoomController, type SheetRequest, type ZoomView } from "./controller"
import { DecisionRows, MoreRows, SHEET_ROWS } from "./decision-rows"
import { chipTarget, itemsFor } from "./layout"
import { Legend } from "./legend"
import { withProposed } from "./proposed"
import { TravelContext } from "./travel"
import { useVisibleSlice } from "./visible-slice"
import { countStates, decisionsOf, filed, HEALTH, healthOf, heldId, itemKeyOf, itemsOf, many, olderCount, olderWords, STATE_MARK, STATE_ORDER } from "./model"
import { BANDS, type ProposedTicket, type ZoomGraph, type ZoomItem, type ZoomNode } from "./types"
import "./plan-zoom.css"

export interface PlanZoomProps {
  graph: ZoomGraph
  /** What the canvas maps, for screen readers. */
  label: string
  /** The page of one item, drawn over the canvas at the last level. */
  renderItem: (item: ZoomItem) => ReactNode
  /** Where zooming out past the root goes. */
  beyond?: () => void
  /** Open the older finished work of a quiet group. */
  onOlder?: (id: string) => void
  /** Where to start: a node or `t:KEY`, travelled to once for each `startVisit` that asks for it. */
  start?: string
  startVisit?: string
  /** What the decision list shows of each decision, by id. */
  decisions?: PlanGraph["decision_rows"]
  /** The engine's controller, to steer it from outside; null when the engine goes. Read at mount. */
  onController?: (controller: ZoomController | null) => void
  /**
   * A node id or `t:KEY` to point out, with the usual highlight and a faint pulse.
   * A host can leave it out and call `controller.mark()` instead; once passed, a change of it wins.
   */
  mark?: string
  /** Tickets to draw at a place before, and just after, the host files them. */
  proposed?: ProposedTicket[]
  /** Host content kept under one place. */
  slot?: { place: string; content: ReactNode }
}

/** A slot is this wide until its place is drawn, so that it can be measured. */
const SLOT_MEASURE = 280

/** An engine narrower than this keeps its header to one row of path and one of status. */
const NARROW_HEADER = 480

export function PlanZoom({ graph: read, label, renderItem, beyond, onOlder, start, startVisit, decisions, onController, mark, proposed, slot }: PlanZoomProps) {
  // By value: a host that builds the list on each render must not replace the node set each time.
  const asked = JSON.stringify(proposed ?? [])
  const graph = useMemo(() => withProposed(read, JSON.parse(asked) as ProposedTicket[]), [read, asked])
  const root = useRef<HTMLDivElement>(null)
  const stage = useRef<HTMLDivElement>(null)
  const canvas = useRef<HTMLCanvasElement>(null)
  const controller = useRef<ZoomController | null>(null)
  const [view, setView] = useState<ZoomView>({ path: [graph.root], settled: true, selected: null, height: 560, width: 0, marking: "", marked: [], tags: [], slot: null })
  const [slotBox, setSlotBox] = useState<HTMLDivElement | null>(null)
  const [slotHeight, setSlotHeight] = useState(0)
  const slotPlace = slot && graph.nodes.has(slot.place) ? slot.place : undefined
  // The slot keeps its last width while it is hidden, so that its height holds through a zoom.
  const [kept, setKept] = useState({ place: "", w: SLOT_MEASURE })
  // The view can still be of the place the host asked for before.
  const drawnSlot = view.slot && view.slot.place === slotPlace ? view.slot : null
  if (drawnSlot && (kept.place !== drawnSlot.place || kept.w !== drawnSlot.w)) setKept({ place: drawnSlot.place, w: drawnSlot.w })
  const exposed = useRef(onController)
  const [sheet, setSheet] = useState<SheetRequest | null>(null)
  // Where focus goes back to when the side list closes.
  const opener = useRef<HTMLElement | null>(null)
  // The side list is drawn in here, over this engine and nothing around it.
  const [drawer, setDrawer] = useState<HTMLDivElement | null>(null)
  useVisibleSlice(root, drawer, sheet !== null)
  const path = useRef<HTMLElement>(null)
  const wentElsewhere = useRef(false)
  // A button names itself: Safari does not focus one that is clicked.
  const openSheet = useCallback((request: SheetRequest, button?: HTMLElement) => {
    wentElsewhere.current = false
    const from = button ?? document.activeElement
    if (from instanceof HTMLElement && !from.closest('[role="dialog"]')) opener.current = from
    setSheet(request)
  }, [])

  useEffect(() => {
    const c = new ZoomController(canvas.current!, stage.current!, graph, setView, openSheet)
    controller.current = c
    c.resize()
    const expose = exposed.current
    expose?.(c)
    const resize = () => c.resize()
    window.addEventListener("resize", resize)
    const sized = typeof ResizeObserver === "function" ? new ResizeObserver(resize) : null
    sized?.observe(stage.current!)
    // The theme is a class on the document, or on a box around the engine in a host; repaint
    // when it changes.
    const around = stage.current!
    let night = around.closest(".dark") !== null
    const themed = new MutationObserver((changes) => {
      const now = around.closest(".dark") !== null
      // Another box's own classes change often; only Day or Night there is a new theme.
      if (now === night && !changes.some((m) => m.target === document.documentElement)) return
      night = now
      c.restyle()
    })
    for (let at: Element | null = around; at; at = at.parentElement) themed.observe(at, { attributes: true, attributeFilter: ["class"] })
    void document.fonts?.ready.then(() => c.restyle())
    // Only the canvas may ask for the map's font in a host, and a canvas does not wait for one.
    void document.fonts?.load?.('12px "Inter Variable"').then(() => c.restyle(), () => {})
    // The stage, so a pinch still works with an item's page over the canvas.
    const el = stage.current!
    el.addEventListener("wheel", c.wheel, { passive: false })
    return () => {
      window.removeEventListener("resize", resize)
      el.removeEventListener("wheel", c.wheel)
      sized?.disconnect()
      themed.disconnect()
      c.destroy()
      expose?.(null)
    }
    // A new node set goes to the same controller below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])
  useEffect(() => controller.current?.setGraph(graph), [graph])
  // A host that never passed `mark` marks through the controller, and keeps what it marked there.
  const marksByProp = useRef(false)
  useEffect(() => {
    marksByProp.current ||= mark !== undefined
    if (marksByProp.current) controller.current?.mark(mark ?? "")
  }, [mark])
  useLayoutEffect(() => {
    if (!slotBox) return
    // A hidden slot has no size: its room stays, so the view keeps its height.
    const measure = () => {
      if (slotBox.offsetHeight || slotBox.offsetWidth) setSlotHeight(slotBox.offsetHeight)
    }
    measure()
    const sized = typeof ResizeObserver === "function" ? new ResizeObserver(measure) : null
    sized?.observe(slotBox)
    return () => sized?.disconnect()
  }, [slotBox])
  useEffect(() => {
    controller.current?.makeRoom(slotPlace ? { place: slotPlace, height: slotHeight } : null)
  }, [slotPlace, slotHeight])
  // A start the node set does not hold yet waits for the read that brings it, and is used once.
  const waiting = useRef<string | undefined>(undefined)
  useEffect(() => {
    waiting.current = start
  }, [start, startVisit])
  useEffect(() => {
    const to = waiting.current
    if (!to || !controller.current?.holds(to)) return
    waiting.current = undefined
    controller.current.travel(to)
  }, [graph, start, startVisit])
  useEffect(() => {
    if (controller.current) controller.current.beyond = beyond
  }, [beyond])
  useEffect(() => {
    if (controller.current) controller.current.onOlder = onOlder ?? (() => {})
  }, [onOlder])

  const narrow = view.width > 0 && view.width < NARROW_HEADER
  // A one row path shows its far end, where the place on screen is. Only a new
  // path moves it: a resize keeps where the reader scrolled to.
  const trail = JSON.stringify(view.path)
  useLayoutEffect(() => {
    if (narrow && path.current) path.current.scrollLeft = path.current.scrollWidth
  }, [narrow, trail])

  const level = view.path.length - 1
  const here = view.path[level]!
  const itemKey = itemKeyOf(here)
  const item = itemKey === null ? undefined : graph.items.get(itemKey)
  const node = graph.nodes.get(here)
  const items = node ? itemsOf(graph, node) : []
  const loose = view.path.some((id) => graph.nodes.get(id)?.loose) || here === graph.root
  const unplaced = [...graph.nodes.values()].find((n) => n.loose && n.parent === graph.root)?.title ?? "No Place Yet"
  const levelLabel = (id: string) => {
    const key = itemKeyOf(id) === null ? graph.nodes.get(id)?.level : graph.levels[graph.levels.length - 1]!.key
    return graph.levels.find((l) => l.key === key)?.label ?? ""
  }
  const titleOf = (id: string): string => {
    const key = itemKeyOf(id)
    if (key !== null) return `${graph.items.get(key)?.name ?? ""} · ${graph.items.get(key)?.title ?? ""}`
    const more = /^more:(.*):(why|where|how)$/.exec(id)
    if (more) return `More ${BANDS.find(([k]) => k === more[2])![1]} · ${graph.nodes.get(more[1]!)?.title ?? ""}`
    const target = chipTarget(id)
    const chip = () => {
      for (const n of graph.nodes.values()) for (const c of [...(n.why.chips ?? []), ...(n.where.chips ?? [])]) if (c.id === target) return c.label
      return ""
    }
    return graph.nodes.get(target)?.title ?? chip()
  }
  const travel = useCallback((id: string) => {
    setSheet(null)
    controller.current?.travel(id)
    // The control that was pressed is gone after the move.
    opener.current = canvas.current
    canvas.current?.focus({ preventScroll: true })
  }, [])

  // A wheel or pinch can close an item's page under the focus, and Open removes
  // itself as it moves; the canvas takes the focus over.
  const handBack = useCallback((el: HTMLElement | null) => {
    if (!el) return
    return () => {
      if (el.contains(document.activeElement)) canvas.current?.focus({ preventScroll: true })
    }
  }, [])

  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    const el = e.target as HTMLElement
    if (e.metaKey || e.ctrlKey || e.altKey || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName) || inSlot(el)) return
    if (!controller.current?.key(e.key, el === canvas.current)) return
    e.preventDefault()
    // A key that leaves an item's page takes focus back to the canvas.
    if (el.closest("[data-zoom-item]")) canvas.current?.focus({ preventScroll: true })
  }

  const counts = countStates(items)
  const tickets = filed(items).length
  const health = node ? (node.status ?? HEALTH[healthOf(node, items, graph.asOf)]) : null
  const selected = view.selected && itemKey === null ? view.selected : null
  // The group whose lists have buttons: the picked one, else the open one.
  const picked = selected ? graph.nodes.get(selected.id) : undefined
  const listed = itemKey === null ? (picked ?? node) : undefined
  // The open group itself can be picked; there is nothing further to open.
  const pickedKey = selected ? itemKeyOf(selected.id) : null
  const openable = selected !== null && selected.id !== here && !(pickedKey !== null && graph.items.get(pickedKey)?.noPage)
  // The legend's words for the picked box's flag; a count of flags has its own.
  const flag = selected ? picked?.flag : undefined
  const flagWords = (flag?.strength && graph.flags?.find((f) => f.tone === flag.tone && f.strength === flag.strength)?.word) || flag?.word
  const spoken = selected
    ? `${titleOf(selected.id)}.${flagWords ? ` ${flagWords}.` : ""}${openable ? " Press Enter to open." : ""}`
    : item
      ? titleOf(here)
      : `${node?.title ?? ""}, ${many(tickets, "ticket")}`

  return (
    <div className="plan-zoom relative min-w-0 space-y-1.5" ref={root} onKeyDown={onKeyDown} data-zoom-narrow={narrow || undefined}>
      <div className={cn("flex items-center gap-1.5", !narrow && "flex-wrap")}>
        <nav ref={path} aria-label="Zoom path" className={cn("flex flex-1 items-center gap-1", narrow ? "min-w-0 overflow-x-auto p-0.5" : "min-w-[200px] flex-wrap")}>
          {view.path.map((id, i) => (
            <span key={id} className="contents">
              {i > 0 && <i className="text-muted-foreground not-italic">›</i>}
              <Button
                variant="outline"
                size="sm"
                className={narrow ? "max-w-[170px] shrink-0" : "max-w-[260px]"}
                aria-current={i === level ? "location" : undefined}
                onClick={() => controller.current?.zoomTo(i)}
              >
                <em className={cn("text-[10.5px] text-muted-foreground not-italic", narrow && i < level && "sr-only")}>{levelLabel(id)}</em>
                <span className="truncate">{titleOf(id)}</span>
              </Button>
            </span>
          ))}
        </nav>
        <Button variant="outline" size="sm" aria-label="Zoom Out" disabled={level === 0 && !beyond} onClick={() => controller.current?.out()}>−</Button>
        <Button variant="outline" size="sm" aria-label="Zoom In" disabled={itemKey !== null} onClick={() => controller.current?.into()}>+</Button>
      </div>

      <div className={cn("flex min-h-[19px] gap-x-2.5 text-xs", narrow ? "overflow-x-auto whitespace-nowrap" : "flex-wrap")}
        data-zoom-status
        // It hands its focus to the canvas when it stops being a tab stop.
        ref={narrow && health ? handBack : undefined}
        // A row that scrolls needs a tab stop, so the keyboard reaches what is cut off.
        {...(narrow && health ? { tabIndex: 0, role: "group", "aria-label": "Status and ticket counts" } : {})}
      >
        {health && (
          <>
            <span className="font-semibold" style={{ color: `var(--pz-${health.tone})` }}>{health.mark} {health.word}</span>
            {node?.flag && (
              <span className="font-semibold" style={{ color: `var(--pz-${node.flag.tone})` }}>{node.flag.mark} {node.flag.word}</span>
            )}
            <span className="text-muted-foreground">
              {many(tickets, "ticket")}
              {STATE_ORDER.filter((s) => counts[s]).map((s) => ` · ${STATE_MARK[s].mark} ${counts[s].toLocaleString("en-US")} ${STATE_MARK[s].word}`)}
              {node?.leftOut ? ` · ${node.leftOutAtLeast ? "at least " : ""}${many(node.leftOut, "older finished ticket")} not shown` : ""}
            </span>
          </>
        )}
      </div>
      <p className="sr-only" role="status">{spoken}</p>

      <div
        ref={stage}
        className="relative w-full"
        style={{ height: view.height }}
        // A press in the host's slot is not the canvas's. A release there still ends a canvas press.
        onPointerDown={(e) => !inSlot(e.target) && controller.current?.pointerDown(e.nativeEvent)}
        onPointerMove={(e) => controller.current?.pointerMove(e.nativeEvent)}
        onPointerUp={(e) => controller.current?.pointerUp(e.nativeEvent)}
        onPointerCancel={(e) => controller.current?.pointerUp(e.nativeEvent)}
        onPointerLeave={(e) => controller.current?.pointerLeave(e.nativeEvent)}
      >
        <canvas
          ref={canvas}
          tabIndex={0}
          role="application"
          aria-label={`${label}. Arrow keys pick, Enter opens, Escape goes out, plus and minus zoom.`}
        />
        {view.marked.map((r, i) => (
          <div key={i} className="pz-marked pointer-events-none absolute" data-zoom-mark style={{ left: r.x, top: r.y, width: r.w, height: r.h }}>
            {i === 0 && <span className="sr-only">Pointed out: {titleOf(heldId(graph, view.marking))}</span>}
          </div>
        ))}
        {view.tags.map((t) => (
          <span
            key={t.key}
            data-zoom-tag
            className="pointer-events-none absolute z-10 truncate rounded-[4px] border bg-popover px-1 text-[10.5px] leading-[14px] font-semibold"
            style={{ left: t.x, top: t.y, width: t.w, height: t.h }}
          >
            {t.text}
          </span>
        ))}
        {slot && slotPlace && (
          <div
            key={slotPlace}
            ref={setSlotBox}
            data-zoom-slot={slotPlace}
            className="absolute overflow-hidden"
            style={{ left: drawnSlot?.x ?? 0, top: drawnSlot?.y ?? 0, width: drawnSlot?.w ?? (kept.place === slotPlace ? Math.min(kept.w, view.width) : SLOT_MEASURE), visibility: drawnSlot ? undefined : "hidden" }}
          >
            {slot.content}
          </div>
        )}
        {item && view.settled && (
          <div key={item.key} ref={handBack} className="@container absolute inset-0 overflow-auto rounded-[6px] border bg-card" data-zoom-item={item.key}>
            <TravelContext value={travel}>{renderItem(item)}</TravelContext>
          </div>
        )}
      </div>

      <div className="flex min-h-9 flex-wrap items-center gap-2 text-[12.5px]">
        {selected ? (
          <>
            <b>{titleOf(selected.id)}</b>
            <span className="text-muted-foreground">Solid line: part of. Dashed line: cross link.</span>
            {openable && <Button ref={handBack} size="sm" variant="outline" onClick={() => controller.current?.openSelected()}>Open</Button>}
            <Button size="sm" variant="outline" onClick={() => controller.current?.clear()}>Clear</Button>
          </>
        ) : (
          <span className="text-muted-foreground">Point at or tap a box to see what connects. Scroll, pinch or + and − to zoom.</span>
        )}
      </div>

      {listed && <GroupLists node={listed} items={itemsOf(graph, listed)} open={openSheet} older={onOlder} />}

      <Legend graph={graph} loose={loose} unplaced={unplaced} pointing={Boolean(view.marking)} />

      <div ref={setDrawer} className="pointer-events-none absolute inset-y-0 right-0 z-20 !mt-0 w-full max-w-[400px] [clip-path:inset(0_0_0_-3rem)]" />
      <Sheet modal={false} open={sheet !== null} onOpenChange={(o) => !o && setSheet(null)}>
        <SheetContent
          container={drawer}
          onInteractOutside={() => {
            wentElsewhere.current = true
          }}
          onCloseAutoFocus={(e) => {
            e.preventDefault()
            // Someone who clicked or tabbed elsewhere stays there.
            if (!wentElsewhere.current) opener.current?.focus({ preventScroll: true })
          }}
          side="right" aria-describedby={undefined} className="pointer-events-auto absolute gap-0 bg-popover p-0 data-[side=right]:w-full data-[side=right]:sm:max-w-none" onKeyDown={(e) => e.stopPropagation()}>
          {sheet && (
            <>
              <SheetHeader className="shrink-0 border-b px-4 py-3.5">
                <SheetTitle>
                  {sheet.kind === "pulls" ? "Pull Requests" : sheet.kind === "decisions" ? "Decisions" : sheet.kind === "linked" ? "Linked Tickets" : BANDS.find(([k]) => k === sheet.band)?.[1]}
                  {" · "}
                  {sheet.kind === "linked" ? sheet.chips?.[0]?.label : titleOf(sheet.id)}
                </SheetTitle>
              </SheetHeader>
              <ul className="min-h-0 flex-1 space-y-1.5 overflow-y-auto p-4 text-[13px]">
                <SheetRows graph={graph} sheet={sheet} travel={travel} show={setSheet} decisions={decisions} />
              </ul>
            </>
          )}
        </SheetContent>
      </Sheet>
    </div>
  )
}

/** A group's lists as real buttons: on the canvas they are only drawings. */
function GroupLists({
  node,
  items,
  open,
  older,
}: {
  node: ZoomNode
  items: ZoomItem[]
  open: (s: SheetRequest, button: HTMLElement) => void
  older?: (id: string) => void
}) {
  const id = node.id
  const lists: [string, number, SheetRequest][] = [
    ["Why", node.why.chips?.length ?? 0, { kind: "chips", id, chips: node.why.chips, band: "why" }],
    ["Where", node.where.chips?.length ?? 0, { kind: "chips", id, chips: node.where.chips, band: "where" }],
    ["Pull Requests", items.filter((t) => t.prUrl).length, { kind: "pulls", id }],
    ["Decisions", decisionsOf(items).size, { kind: "decisions", id }],
  ]
  const shown = lists.filter(([, n]) => n > 0)
  const earlier = older ? olderCount(node) : 0
  if (!shown.length && !earlier) return null
  return (
    <div className="flex flex-wrap items-center gap-1.5 text-[12.5px]" role="group" aria-label={`Lists for ${node.title}`}>
      <span className="text-muted-foreground">{node.title}:</span>
      {earlier > 0 && (
        <Button size="sm" variant="outline" onClick={() => older!(node.id)}>
          Show {olderWords(earlier)}
        </Button>
      )}
      {shown.map(([name, n, request]) => (
        <Button key={name} size="sm" variant="outline" onClick={(e) => open(request, e.currentTarget)}>
          {name} ({n.toLocaleString("en-US")})
        </Button>
      ))}
    </div>
  )
}

function SheetRows({
  graph,
  sheet,
  travel,
  show,
  decisions,
}: {
  graph: ZoomGraph
  sheet: SheetRequest
  travel: (id: string) => void
  show: (s: SheetRequest) => void
  decisions?: PlanGraph["decision_rows"]
}) {
  const act = (text: string, onClick: () => void) => (
    <button type="button" className="text-left underline underline-offset-2" onClick={onClick}>{text}</button>
  )
  const go = (id: string, text: string) => act(text, () => travel(id))
  // A row of a band's full list opens what its chip would.
  const chipRow = (c: { id: string; label: string }) => {
    if (graph.nodes.has(c.id)) return go(c.id, c.label)
    if (c.id.startsWith("#states:")) return c.label
    const kind = c.id.startsWith("#pulls:") ? "pulls" : c.id.startsWith("#decisions:") ? "decisions" : "linked"
    return act(c.label, () => show({ kind, id: chipTarget(c.id), chips: [c] }))
  }
  let rows: { key: string; body: ReactNode }[]
  if (sheet.kind === "chips") {
    rows = sheet.chips!.map((c) => ({ key: c.id, body: chipRow(c) }))
  } else {
    const items = itemsFor(graph, sheet.id)
    rows =
      sheet.kind === "linked"
        ? items.map((t) => ({ key: t.key, body: go(`t:${t.key}`, `${t.name} · ${t.title}`) }))
        : sheet.kind === "pulls"
          ? items.filter((t) => t.prUrl).map((t) => ({
              key: t.key,
              body: <a className="underline underline-offset-2" href={t.prUrl} target="_blank" rel="noreferrer noopener">{t.name} · {t.title}</a>,
            }))
          : []
  }
  if (sheet.kind === "decisions") return <DecisionRows items={itemsFor(graph, sheet.id)} decisions={decisions} zoomable={Boolean(graph.nodes.get(sheet.id)?.children.length)} />
  // Zooming narrows a list only while there are groups below this one.
  const zoomReaches = Boolean(graph.nodes.get(sheet.id)?.children.length)
  return (
    <>
      {rows.slice(0, SHEET_ROWS).map((r) => (
        <li key={r.key}>{r.body}</li>
      ))}
      <MoreRows total={rows.length} zoomable={zoomReaches} />
    </>
  )
}
