/** The planning graph as the Roadmap zooms it: initiative, sub initiative, item, epic, ticket. */
import type { ZoomFlag, ZoomGraph, ZoomStatus } from "@/components/plan-zoom/types"
import { rowId, type PlanEpic, type PlanGraph, type PlanRoadmap } from "@/lib/api/plan-graph"
import { localDay } from "@/lib/date-window"
import { SUB_TITLE, TOP_TITLE } from "@/lib/roadmap-names"

import { fmt } from "./roadmap-model"
import { jobNodeId, MOST_EPICS, planParts } from "./processes-model"
import { olderIndex, openedIn, type Older } from "./zoom-older-rows"

export const ROOT = "r"
export const OFF_ROADMAP = "u"
export const initiativeNodeId = (key: string) => `i:${key}`
const itemNodeId = (ref: string) => `m:${ref}`

const LEVELS = [
  { key: "view", label: "View" },
  { key: "company", label: TOP_TITLE },
  { key: "initiative", label: SUB_TITLE },
  { key: "item", label: "Item" },
  { key: "group", label: "Group" },
  { key: "epic", label: "Epic" },
  { key: "ticket", label: "Ticket" },
]

type Item = PlanRoadmap["items"][number]
type Initiative = PlanRoadmap["initiatives"][number]

/** The server's own words for an item and for an initiative's pace, with a mark for each. */
const WORD_STATUS: Record<string, Omit<ZoomStatus, "word">> = {
  "To come": { mark: "○", tone: "mute" },
  Briefed: { mark: "■", tone: "todo" },
  Building: { mark: "●", tone: "doing" },
  Shipped: { mark: "✓", tone: "done" },
  "In use": { mark: "✓", tone: "done" },
  Met: { mark: "✓", tone: "done" },
  Late: { mark: "◆", tone: "late" },
  "On track": { mark: "●", tone: "doing" },
  Behind: { mark: "▲", tone: "stall" },
  "Off track": { mark: "◆", tone: "late" },
  "Not started": { mark: "■", tone: "todo" },
}
const status = (word: string | undefined): ZoomStatus | undefined =>
  word ? { word, ...(WORD_STATUS[word] ?? { mark: "○", tone: "mute" }) } : undefined

const IDLE = { mark: "!", tone: "idle" } as const
/** Idle is louder this many days before the item's date, and loudest after it. */
const SOON_DAYS = 30
const UNLINKED: ZoomFlag = { mark: "⌀", word: "Not linked yet", tone: "mute" }
const IDLE_LEGEND: ZoomFlag[] = [
  { ...IDLE, word: "Idle: linked work, none open", strength: 1 },
  { ...IDLE, word: `Idle, due within ${SOON_DAYS} days`, strength: 2 },
  { ...IDLE, word: "Idle, past its date", strength: 3 },
]

/** The server says whether an item is idle; the date says how loud that is. */
function itemFlag(item: Item, asOf: string): ZoomFlag | undefined {
  if (item.unlinked) return UNLINKED
  if (!item.idle) return undefined
  const days = (Date.parse(item.date) - Date.parse(asOf)) / 86_400_000
  return { ...IDLE, word: "Idle", strength: item.late_days ? 3 : days <= SOON_DAYS ? 2 : 1 }
}

/** States the server gives a finished item. */
const FINISHED_ITEM = ["shipped", "in_use", "met"]

export interface RoadmapMilestone {
  key: string
  name: string
  date: string | null
}

export interface RoadmapZoom {
  graph: ZoomGraph
  /** The rows the graph was built from, the older ones too, for a ticket's own page. */
  detail: PlanGraph
  /** Initiatives whose items all finished before the window. */
  folded: { key: string; name: string; parent?: string }[]
}

export interface RoadmapZoomOptions {
  roadmap: string
  /** `null` until the milestones are read; no item on a milestone folds until then. */
  milestones: RoadmapMilestone[] | null
  older?: Older
  /** Draw the folded initiatives too. */
  unfolded?: boolean
}

/**
 * The one snapshot the graph is built from. Until the whole graph is read, that is the windowed
 * read. After, everything comes from the whole graph, and the windowed read says only which
 * tickets are inside the window: those it sent, and any now open. The rest stay older work.
 */
function latest(read: PlanGraph, older?: Older): PlanGraph {
  const full = older?.full
  if (!full) return read
  const sent = new Set(read.tickets.map(rowId))
  const inWindow = (t: PlanGraph["tickets"][number]) => sent.has(rowId(t)) || (t.state !== "done" && t.state !== "canceled")
  return { ...full, window: read.window, tickets: full.tickets.filter(inWindow) }
}

export function roadmapGraph(read: PlanGraph, { roadmap, milestones, older, unfolded }: RoadmapZoomOptions): RoadmapZoom {
  const data = latest(read, older)
  const { items, nodes, jobNames, add, epicGroups, addTicket, roadmapMarks } = planParts(data)
  // An old finished ticket with children is sent only as an epic, with no box.
  const sentRows = new Set(data.tickets.map(rowId))
  const epicById = new Map(data.epics.map((e) => [rowId(e), e]))
  const oldKeys = new Set([...epicById.keys()].filter((k) => !sentRows.has(k)))
  const chosen = data.roadmaps.find((r) => r.key === roadmap)
  const initiatives = new Map((chosen?.initiatives ?? []).map((i) => [i.key, i]))
  const asOf = localDay(new Date(data.as_of * 1000))
  const milestoneOf = new Map((milestones ?? []).map((m) => [m.key, m]))

  const childrenOf = new Map<string, Initiative[]>()
  for (const i of initiatives.values()) {
    const up = i.parent && initiatives.has(i.parent) ? i.parent : ""
    childrenOf.set(up, [...(childrenOf.get(up) ?? []), i])
  }
  const itemsOfInitiative = new Map<string, Item[]>()
  for (const item of chosen?.items ?? [])
    itemsOfInitiative.set(item.initiative, [...(itemsOfInitiative.get(item.initiative) ?? []), item])
  /** An initiative's items and those of every initiative below it. */
  const under = (key: string): Item[] => [
    ...(itemsOfInitiative.get(key) ?? []),
    ...(childrenOf.get(key) ?? []).flatMap((c) => under(c.key)),
  ]

  const inItem = new Map<string, string[]>()
  const offRoadmap: string[] = []
  const here = new Set((chosen?.items ?? []).map((i) => i.key))
  for (const t of data.tickets) {
    const refs = t.items ?? []
    const key = rowId(t)
    // A ticket that serves another roadmap alone is on that roadmap's tab.
    if (refs.length && !refs.some((r) => here.has(r))) {
      items.delete(key)
      continue
    }
    if (!refs.length) offRoadmap.push(key)
    for (const ref of refs) {
      if (!here.has(ref)) continue
      const held = inItem.get(ref)
      if (held) held.push(key)
      else inItem.set(ref, [key])
    }
  }
  const openBoxes = (ids: string[], rows: PlanGraph["tickets"] | undefined) =>
    openedIn(older, ids, rows).map((t) => addTicket(t, older!.full!.decisions))
  const earlier = olderIndex(data, older)
  // Where each epic belongs: under the items it serves, else under Not on the Roadmap.
  const epicsOf = new Map<string, PlanEpic[]>()
  const offEpics: PlanEpic[] = []
  for (const e of data.epics) {
    if (!e.items?.length) offEpics.push(e)
    for (const ref of new Set(e.items)) {
      const held = epicsOf.get(ref)
      if (held) held.push(e)
      else epicsOf.set(ref, [e])
    }
  }
  const windowed = (held: Item[]) => new Set(held.flatMap((i) => inItem.get(i.key) ?? []))
  const days = Number(data.window)
  const cutoff = days ? localDay(new Date((data.as_of - days * 86_400) * 1000)) : ""
  const waitsForMilestone = (item: Item) => {
    if (!item.milestone) return false
    const held = milestoneOf.get(item.milestone)
    return !held || !held.date || held.date >= asOf
  }
  const finishedEarlier = (i: Initiative) => {
    const held = under(i.key)
    return (
      Boolean(cutoff && held.length) &&
      held.every((x) => FINISHED_ITEM.includes(x.state) && !x.late_days && x.date < cutoff && !waitsForMilestone(x)) &&
      !windowed(held).size
    )
  }
  const folded = [...initiatives.values()]
    .filter(finishedEarlier)
    // The outermost one stands for those below it.
    .filter((i) => !(i.parent && initiatives.has(i.parent) && finishedEarlier(initiatives.get(i.parent)!)))
  const hidden = new Set(unfolded ? [] : folded.map((i) => i.key))

  /**
   * The finished tickets a group does not show. Epics are never counted: each one is shown by
   * name. `sent` is the read's own count. Once the whole
   * graph is read, `rows` of it are counted instead: a ticket can have moved since that count,
   * and the boxes follow the later read.
   */
  const hiddenRows = (sent: number, rows: () => string[], boxes: ReadonlySet<string>) =>
    older?.full ? new Set(rows().filter((k) => !boxes.has(k) && !oldKeys.has(k))).size : sent
  const rowsOf = (held: Item[]) => () => held.flatMap((i) => (earlier.byItem.get(i.key) ?? []).map(rowId))
  const offRows = () => earlier.rows.filter((t) => !t.items?.length).map(rowId)

  const jobChips = (keys: string[], named: string[] = []) => {
    const n = new Map<string, number>(named.filter((j) => jobNames.has(j)).map((j) => [jobNodeId(j), 0]))
    for (const k of keys)
      for (const link of items.get(k)!.links) if (link.startsWith("j:")) n.set(link, (n.get(link) ?? 0) + 1)
    if (!n.size) return { empty: "No job linked" }
    return {
      chips: [...n]
        .sort((a, b) => b[1] - a[1])
        .map(([id, count]) => ({ id, label: count ? `${jobNames.get(id.slice(2))} · ${count}` : jobNames.get(id.slice(2))! })),
    }
  }

  /** What an empty group says. An epic is named but never counted, so it is asked for apart. */
  const emptyNote = (left: number, epics: boolean, none: string) =>
    left ? "Only older finished tickets" : epics ? "Only older finished work" : none

  const bySize = (a: string, b: string) => nodes.get(b)!.items.length - nodes.get(a)!.items.length

  /**
   * The groups of one place by epic. Every epic `placed` there is named, one with
   * no ticket in view as a quiet group, and one among the smaller ones beneath that group.
   */
  const epicNodes = (up: string, keys: string[], where: (keys: string[]) => ReturnType<typeof jobChips>, loose: boolean, placed: PlanEpic[]) => {
    const made = epicGroups(up, keys, where, loose)
    const groupId = (epic: string) => `g:${up}|${epic}`
    const pooledId = groupId("+")
    const noEpicId = groupId("")
    const named = made.filter((id) => id !== pooledId && id !== noEpicId)
    const epicGroup = (parent: string, epic: string, held: string[]) => {
      const { title, jobs } = epicById.get(epic)!
      return add({
        id: groupId(epic),
        level: "epic",
        title,
        parent,
        items: held,
        where: held.length ? where(held) : jobChips([], jobs),
        loose,
        quiet: !held.length,
        emptyNote: "No ticket in this time window",
      })
    }
    let pooled = nodes.get(pooledId)
    if (pooled) {
      const by = new Map<string, string[]>()
      for (const k of pooled.items) {
        const epic = epicById.has(k) ? k : items.get(k)!.parent!
        const held = by.get(epic)
        if (held) held.push(k)
        else by.set(epic, [k])
      }
      pooled.children = [...by].map(([epic, held]) => epicGroup(pooledId, epic, held))
    }
    const missing = placed.map(rowId).filter((e) => !nodes.has(groupId(e)))
    const room = pooled ? 0 : MOST_EPICS - named.length
    const direct = missing.slice(0, missing.length <= room ? room : Math.max(0, room - 1))
    const rest = missing.slice(direct.length)
    if (rest.length) {
      if (!pooled) {
        add({ id: pooledId, level: "group", title: "Smaller Epics, Together", parent: up, items: [], where: where([]), loose, quiet: true })
        pooled = nodes.get(pooledId)!
      }
      pooled.children = [...pooled.children, ...rest.map((e) => epicGroup(pooledId, e, []))]
    }
    return [
      ...named,
      ...direct.map((e) => epicGroup(up, e, [])),
      ...(pooled ? [pooledId] : []),
      ...made.filter((id) => id === noEpicId),
    ]
  }

  /** The boxes of one roadmap item, and the older ones opened on it or above it. */
  const addItem = (item: Item, up: string, above: string[]) => {
    const id = itemNodeId(item.key)
    const held = inItem.get(item.key) ?? []
    const boxes = openBoxes([id, ...above], earlier.byItem.get(item.key))
    const keys = [...held, ...boxes]
    const milestone = item.milestone ? (milestoneOf.get(item.milestone)?.name ?? item.milestone) : ""
    const where = jobChips(keys, item.jobs)
    add({
      id,
      level: "item",
      title: item.title,
      parent: up,
      items: keys,
      why: { text: [`${item.kind === "deliverable" ? "▢" : "○"} ${fmt(item.date, asOf)}`, milestone && `◇ ${milestone}`].filter(Boolean).join(" · ") },
      where,
      status: status(item.word),
      flag: itemFlag(item, asOf),
      quiet: !held.length,
    })
    const node = nodes.get(id)!
    node.children = epicNodes(id, keys, () => where, false, epicsOf.get(item.key) ?? [])
    const boxed = new Set(keys)
    node.leftOut = hiddenRows(item.left_out, rowsOf([item]), boxed)
    node.emptyNote = item.unlinked ? UNLINKED.word : emptyNote(node.leftOut, node.children.length > 0, "No ticket to show")
    return id
  }

  const addInitiative = (ini: Initiative, up: string, above: string[]): string => {
    const id = initiativeNodeId(ini.key)
    const path = [...above, id]
    const children = [
      ...(childrenOf.get(ini.key) ?? []).filter((c) => !hidden.has(c.key)).map((c) => addInitiative(c, id, path)),
      ...(itemsOfInitiative.get(ini.key) ?? []).map((item) => addItem(item, id, path)),
    ]
    children.sort(bySize)
    const keys = [...new Set(children.flatMap((c) => nodes.get(c)!.items))]
    const held = under(ini.key)
    const inWindow = windowed(held)
    const boxed = new Set(keys)
    const left = hiddenRows(ini.left_out ?? 0, rowsOf(held), boxed)
    const parent = initiatives.get(ini.parent ?? "")
    const track = ini.track as { word?: string } | undefined
    const idle = held.filter((i) => i.idle).length
    add({
      id,
      level: parent ? "initiative" : "company",
      title: ini.name,
      parent: up,
      children,
      items: keys,
      why: { text: parent ? parent.name : `${chosen!.name} roadmap` },
      where: jobChips(keys, ini.jobs),
      status: status(track?.word),
      flag: idle ? { ...IDLE, word: `${idle} Idle` } : undefined,
      leftOut: left,
      quiet: !inWindow.size,
      emptyNote: emptyNote(left, held.some((i) => epicsOf.has(i.key)), "No ticket linked yet"),
    })
    return id
  }

  const companies = (childrenOf.get("") ?? []).filter((i) => !hidden.has(i.key)).map((i) => addInitiative(i, ROOT, []))
  companies.sort(bySize)

  const noPlace = { empty: "Serves no roadmap item" }
  const offBoxes = openBoxes([OFF_ROADMAP], earlier.rows.filter((t) => !t.items?.length))
  const offKeys = [...offRoadmap, ...offBoxes]
  add({
    id: OFF_ROADMAP,
    level: "group",
    title: "Not on the Roadmap",
    parent: ROOT,
    items: offKeys,
    why: noPlace,
    where: jobChips(offKeys),
    loose: true,
    quiet: !offRoadmap.length,
  })
  const off = nodes.get(OFF_ROADMAP)!
  off.children = epicNodes(OFF_ROADMAP, offKeys, jobChips, true, offEpics)
  const offBoxed = new Set(offKeys)
  off.leftOut = hiddenRows(data.left_out.no_item, offRows, offBoxed)
  off.emptyNote = emptyNote(off.leftOut, off.children.length > 0, "Every ticket has a roadmap item")

  // With one roadmap the read's total is exact; with more, only the largest group's count is sure.
  const several = data.roadmaps.length > 1
  const rootIds = [...companies, OFF_ROADMAP]
  const rootKeys = [...new Set(rootIds.flatMap((c) => nodes.get(c)!.items))]
  const atRoot = new Set(rootKeys)
  // Every company of this roadmap, the folded ones too.
  const total = several
    ? Math.max(
        hiddenRows(data.left_out.no_item, offRows, atRoot),
        ...(childrenOf.get("") ?? []).map((i) => hiddenRows(i.left_out ?? 0, rowsOf(under(i.key)), atRoot)),
      )
    : hiddenRows(data.left_out.total, () => earlier.rows.map(rowId), atRoot)
  add({
    id: ROOT,
    level: "view",
    title: "Roadmap",
    parent: null,
    children: [...companies, OFF_ROADMAP],
    items: rootKeys,
    where: {},
    leftOut: total,
    leftOutAtLeast: several,
  })

  const detail = { ...data, tickets: [...data.tickets, ...earlier.rows] }
  const shown = [...nodes.values()].flatMap((n) => n.flag ?? [])
  const flags = [
    ...(shown.some((f) => f.tone === "idle") ? IDLE_LEGEND : []),
    ...(shown.includes(UNLINKED) ? [UNLINKED] : []),
  ]
  const dated = chosen?.items ?? []
  const marks = [
    ...roadmapMarks(),
    ...(dated.some((i) => i.kind === "deliverable") ? [{ mark: "▢", word: "before a date: a deliverable" }] : []),
    ...(dated.some((i) => i.kind !== "deliverable") ? [{ mark: "○", word: "before a date: a checkpoint" }] : []),
    ...(milestones?.length || dated.some((i) => i.milestone) ? [{ mark: "◇", word: "a milestone" }] : []),
  ]
  return { graph: { root: ROOT, nodes, items, levels: LEVELS, asOf: data.as_of, flags, marks }, detail, folded: folded.map((i) => ({ key: i.key, name: i.name, parent: i.parent })) }
}
