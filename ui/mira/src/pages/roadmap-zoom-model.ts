/** The planning graph as the Roadmap zooms it: company initiative, initiative, item, epic, ticket. */
import type { ZoomGraph, ZoomStatus } from "@/components/plan-zoom/types"
import { rowId, type PlanGraph, type PlanRoadmap } from "@/lib/api/plan-graph"
import { localDay } from "@/lib/date-window"

import { fmt } from "./roadmap-model"
import { jobNodeId, planParts } from "./processes-model"
import { lateRows, olderIndex, openedIn, type Older } from "./zoom-older-rows"

export const ROOT = "r"
export const OFF_ROADMAP = "u"
export const initiativeNodeId = (key: string) => `i:${key}`
const itemNodeId = (ref: string) => `m:${ref}`

const LEVELS = [
  { key: "view", label: "View" },
  { key: "company", label: "Company Initiative" },
  { key: "initiative", label: "Initiative" },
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

/** States the server gives a finished item. */
const FINISHED_ITEM = ["shipped", "in_use", "met"]

export interface RoadmapMilestone {
  key: string
  name: string
  date: string | null
}

export interface RoadmapZoom {
  graph: ZoomGraph
  /** Initiatives whose items all finished before the window. */
  folded: { key: string; name: string }[]
}

export interface RoadmapZoomOptions {
  roadmap: string
  /** `null` until the milestones are read; no item on a milestone folds until then. */
  milestones: RoadmapMilestone[] | null
  older?: Older
  /** Draw the folded initiatives too. */
  unfolded?: boolean
}

export function roadmapGraph(read: PlanGraph, { roadmap, milestones, older, unfolded }: RoadmapZoomOptions): RoadmapZoom {
  // Work the later read finds open is current work: it is placed by that read.
  const late = lateRows(read, older)
  const data = late.length
    ? { ...read, tickets: [...read.tickets, ...late], decisions: { ...read.decisions, ...older!.full!.decisions } }
    : read
  const { items, nodes, jobNames, add, epicGroups, addTicket } = planParts(data)
  // An old finished ticket with children is sent only as an epic, with no box.
  const sentRows = new Set(data.tickets.map(rowId))
  const oldEpics = data.epics.filter((e) => !sentRows.has(rowId(e)))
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
  const oldKeys = new Set(oldEpics.map(rowId))
  const earlier = olderIndex(data, older)
  // Where each old epic is, and whether it is still finished: the later read once there is one.
  const heldEpics = older?.full ? earlier.rows.filter((t) => oldKeys.has(rowId(t))) : oldEpics
  const windowed = (held: Item[]) => new Set(held.flatMap((i) => inItem.get(i.key) ?? []))
  const epicsIn = (held: Item[]) => {
    const refs = new Set(held.map((i) => i.key))
    return heldEpics.filter((e) => e.items?.some((r) => refs.has(r))).map(rowId)
  }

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

  // An old finished epic that the view shows, as a box or as a named group, is not hidden.
  /**
   * Those of `epics` that are neither one of `boxes` nor the parent of one. A parent is shown by
   * the group of its tickets, under its own name or among Smaller Epics, Together.
   */
  const hiddenEpics = (epics: string[], boxes: ReadonlySet<string>) => {
    const parents = new Set([...boxes].map((k) => items.get(k)?.parent))
    return epics.filter((e) => !boxes.has(e) && !parents.has(e))
  }
  /**
   * The finished tickets a group does not show. `sent` is the read's own count. Once the whole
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

  const bySize = (a: string, b: string) => nodes.get(b)!.items.length - nodes.get(a)!.items.length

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
      quiet: !held.length,
    })
    const node = nodes.get(id)!
    node.children = epicGroups(id, keys, () => where, false)
    const boxed = new Set(keys)
    node.leftOut =
      hiddenRows(item.left_out, rowsOf([item]), boxed) + hiddenEpics(epicsIn([item]), boxed).length
    node.emptyNote = node.leftOut ? "Only older finished tickets" : "No ticket linked yet"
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
    const left = hiddenRows(ini.left_out ?? 0, rowsOf(held), boxed) + hiddenEpics(epicsIn(held), boxed).length
    const parent = initiatives.get(ini.parent ?? "")
    const track = ini.track as { word?: string } | undefined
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
      leftOut: left,
      quiet: !inWindow.size,
      emptyNote: left ? "Only older finished tickets" : "No ticket linked yet",
    })
    return id
  }

  const companies = (childrenOf.get("") ?? []).filter((i) => !hidden.has(i.key)).map((i) => addInitiative(i, ROOT, []))
  companies.sort(bySize)

  const noPlace = { empty: "Serves no roadmap item" }
  const offBoxes = openBoxes([OFF_ROADMAP], earlier.rows.filter((t) => !t.items?.length))
  const offKeys = [...offRoadmap, ...offBoxes]
  const offEpics = heldEpics.filter((e) => !e.items?.length).map(rowId)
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
  off.children = epicGroups(OFF_ROADMAP, offKeys, () => jobChips(offKeys), true)
  const offBoxed = new Set(offKeys)
  off.leftOut = hiddenRows(data.left_out.no_item, offRows, offBoxed) + hiddenEpics(offEpics, offBoxed).length
  off.emptyNote = off.leftOut ? "Only older finished tickets" : "Every ticket has a roadmap item"

  // With one roadmap the read's total is exact; with more, only the largest group's count is sure.
  const several = data.roadmaps.length > 1
  const rootIds = [...companies, OFF_ROADMAP]
  const rootKeys = [...new Set(rootIds.flatMap((c) => nodes.get(c)!.items))]
  const atRoot = new Set(rootKeys)
  const atTop = (sent: number, rows: () => string[], epics: string[]) =>
    hiddenRows(sent, rows, atRoot) + hiddenEpics(epics, atRoot).length
  // Every company of this roadmap, the folded ones too.
  const total = several
    ? Math.max(
        atTop(data.left_out.no_item, offRows, offEpics),
        ...(childrenOf.get("") ?? []).map((i) => {
          const held = under(i.key)
          return atTop(i.left_out ?? 0, rowsOf(held), epicsIn(held))
        }),
      )
    : atTop(data.left_out.total, () => earlier.rows.map(rowId), heldEpics.map(rowId))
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

  return { graph: { root: ROOT, nodes, items, levels: LEVELS, asOf: data.as_of }, folded: folded.map((i) => ({ key: i.key, name: i.name })) }
}
