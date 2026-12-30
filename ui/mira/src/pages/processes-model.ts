/** The planning graph as the Processes view zooms it: map, process, job, epic, ticket. */
import type { ZoomGraph, ZoomItem, ZoomNode, ZoomState } from "@/components/plan-zoom/types"
import { rowId, type PlanGraph, type PlanMap, type PlanTicket } from "@/lib/api/plan-graph"

import { olderIndex, openedIn, type Older } from "./zoom-older-rows"

export const ROOT = "r"
export const UNPLACED = "u"
/** Past this many epics in one job, the small ones share a group. */
export const MOST_EPICS = 22

const LEVELS = [
  { key: "view", label: "View" },
  { key: "process", label: "Process" },
  { key: "job", label: "Job" },
  { key: "group", label: "Group" },
  { key: "epic", label: "Epic" },
  { key: "ticket", label: "Ticket" },
]

const STATE: Record<PlanTicket["state"], ZoomState> = {
  progress: "progress",
  review: "review",
  todo: "todo",
  backlog: "todo",
  done: "done",
  canceled: "canceled",
}

export const jobNodeId = (job: string) => `j:${job}`
const itemChip = (ref: string) => `m:${ref}`
const emptyNote = (leftOut: number) => (leftOut ? "Only older finished tickets" : "No ticket placed here")

/** The address as a link may carry it: absolute HTTP or HTTPS, else none. */
function webUrl(raw: string | undefined): string | undefined {
  // The parser repairs "https:host", "https:///host", backslashes and control characters into
  // links, so the written form is read first.
  if (!raw || !/^https?:\/\/[^/?#\s]/i.test(raw) || /[\\\p{Cc}]/u.test(raw)) return
  try {
    const url = new URL(raw)
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : undefined
  } catch {
    return
  }
}

/** What every page's grouping starts from: the tickets as items, and how to group them. */
export function planParts(data: PlanGraph) {
  const items = new Map<string, ZoomItem>()
  const nodes = new Map<string, ZoomNode>()
  const epics = new Map(data.epics.map((e) => [rowId(e), e]))
  const roadmapItems = new Map(data.roadmaps.flatMap((r) => r.items.map((i) => [i.key, i] as const)))
  const jobNames = new Map<string, string>()
  for (const m of data.maps) for (const j of m.jobs) jobNames.set(j.id, j.title)

  const addTicket = (t: PlanTicket, decisions = data.decisions) => {
    const key = rowId(t)
    items.set(key, {
      key,
      name: t.key,
      title: t.title,
      state: STATE[t.state] ?? "todo",
      age: t.age ?? null,
      moved: t.moved ?? null,
      parent: t.parent,
      prUrl: webUrl(t.pr?.url),
      decisionIds: decisions[key] ?? [],
      links: [...(t.jobs ?? []).filter((j) => jobNames.has(j)).map(jobNodeId), ...(t.items ?? []).map(itemChip)],
    })
    return key
  }
  const unplaced: string[] = []
  for (const t of data.tickets) {
    const key = addTicket(t)
    if (!t.jobs?.some((j) => jobNames.has(j))) unplaced.push(key)
  }

  // An old finished ticket with children is sent only as an epic. It has no box,
  // so it counts as older finished work wherever it sits.
  const old = data.epics.filter((e) => !items.has(rowId(e))).map((e) => (e.jobs ?? []).filter((j) => jobNames.has(j)))
  const oldByJob = new Map<string, number[]>()
  old.forEach((held, i) => {
    for (const j of new Set(held)) {
      const list = oldByJob.get(j)
      if (list) list.push(i)
      else oldByJob.set(j, [i])
    }
  })
  // An epic in two of these jobs still counts once.
  const oldIn = (jobs: string[]) => new Set(jobs.flatMap((j) => oldByJob.get(j) ?? [])).size
  const oldUnplaced = old.filter((held) => !held.length).length

  /** Why: the roadmap items these tickets serve. */
  const why = (keys: string[]) => {
    const n = new Map<string, number>()
    for (const k of keys)
      for (const link of items.get(k)!.links) if (link.startsWith("m:")) n.set(link, (n.get(link) ?? 0) + 1)
    if (!n.size) return { empty: "No roadmap item linked" }
    return {
      chips: [...n]
        .sort((a, b) => b[1] - a[1])
        .map(([id, count]) => ({ id, label: `▢ ${roadmapItems.get(id.slice(2))?.title ?? id.slice(2)} · ${count}` })),
    }
  }

  const add = (node: Omit<ZoomNode, "why" | "children"> & Partial<Pick<ZoomNode, "why" | "children">>) => {
    nodes.set(node.id, { children: [], why: why(node.items), ...node })
    return node.id
  }

  /** A job's tickets by epic. A ticket with children sits in its own group. */
  const epicGroups = (up: string, keys: string[], where: (keys: string[]) => ZoomNode["where"], loose: boolean) => {
    const by = new Map<string, string[]>()
    for (const k of keys) {
      const t = items.get(k)!
      const epic = epics.has(k) ? k : t.parent && epics.has(t.parent) ? t.parent : ""
      const held = by.get(epic)
      if (held) held.push(k)
      else by.set(epic, [k])
    }
    const open = (list: string[]) => list.filter((k) => !["done", "canceled"].includes(items.get(k)!.state)).length
    const named = [...by].filter(([e]) => e).sort((a, b) => open(b[1]) - open(a[1]) || b[1].length - a[1].length)
    const kept = named.slice(0, named.length > MOST_EPICS ? MOST_EPICS - 1 : MOST_EPICS)
    const groups: { key: string; level: string; title: string; keys: string[] }[] = kept.map(([e, list]) => ({
      key: e,
      level: "epic",
      title: epics.get(e)!.title,
      keys: list,
    }))
    const rest = named.slice(kept.length).flatMap(([, list]) => list)
    if (rest.length) groups.push({ key: "+", level: "group", title: "Smaller Epics, Together", keys: rest })
    if (by.has("")) groups.push({ key: "", level: "group", title: "No Epic", keys: by.get("")! })
    return groups.map((g) =>
      add({ id: `g:${up}|${g.key}`, level: g.level, title: g.title, parent: up, items: g.keys, where: where(g.keys), loose }),
    )
  }

  /** The mark the Why chips carry, for the legend of a node set that has any. */
  const roadmapMarks = () =>
    [...nodes.values()].some((n) => n.why.chips?.length) ? [{ mark: "▢", word: "Roadmap item a box's tickets serve" }] : []

  return { items, nodes, jobNames, unplaced, old, oldIn, oldUnplaced, add, epicGroups, addTicket, roadmapMarks }
}

export function processesGraph(data: PlanGraph, older?: Older): ZoomGraph {
  const { items, nodes, jobNames, unplaced, old, oldIn, oldUnplaced, add, epicGroups, addTicket, roadmapMarks } = planParts(data)
  const inJob = new Map<string, string[]>()
  for (const t of data.tickets)
    for (const j of t.jobs ?? []) {
      const held = inJob.get(j)
      if (held) held.push(rowId(t))
      else inJob.set(j, [rowId(t)])
    }

  // Each job's older boxes, where the reader opened it.
  const earlier = olderIndex(data, older)
  const openedOf = new Map(
    [...jobNames.keys()].map((j) => [j, openedIn(older, [jobNodeId(j)], earlier.byJob.get(j)).map((t) => addTicket(t, older!.full!.decisions))]),
  )
  const opened = (jobs: string[]) => new Set(jobs.flatMap((j) => openedOf.get(j) ?? []))

  const processes: string[] = []
  for (const map of data.maps) {
    const known = new Set(map.processes.map((p) => p.id))
    const list: (PlanMap["processes"][number] & { jobs: PlanMap["jobs"]; stray?: boolean })[] = map.processes.map(
      (p) => ({ ...p, jobs: map.jobs.filter((j) => j.process === p.id) }),
    )
    const stray = map.jobs.filter((j) => !j.process || !known.has(j.process))
    if (stray.length) {
      list.push({ id: "", title: "Other Jobs", left_out: 0, stray: true, jobs: stray })
    }
    const ids = list.map((p) => {
      const id = `p:${map.key}/${p.id}`
      const shown = opened(p.jobs.map((j) => j.id))
      const keys = [...new Set([...p.jobs.flatMap((j) => inJob.get(j.id) ?? []), ...shown])]
      const jobs = p.jobs.map((j) => {
        const jobId = jobNodeId(j.id)
        const held = inJob.get(j.id) ?? []
        const where = { text: [map.name, j.activity].filter(Boolean).join(" · ") }
        const boxes = openedOf.get(j.id) ?? []
        const older = Math.max(0, j.left_out + oldIn([j.id]) - boxes.length)
        add({
          id: jobId,
          level: "job",
          title: j.title,
          parent: id,
          items: [...held, ...boxes],
          where,
          leftOut: older,
          quiet: !held.length,
          emptyNote: emptyNote(older),
        })
        nodes.get(jobId)!.children = epicGroups(jobId, [...held, ...boxes], () => where, false)
        return jobId
      })
      jobs.sort((a, b) => nodes.get(b)!.items.length - nodes.get(a)!.items.length)
      // Two stray jobs can count one ticket, so with several only the largest remaining count is sure.
      const remaining = p.stray
        ? p.jobs.map((j) => {
            const seen = (earlier.byJob.get(j.id) ?? []).filter((t) => shown.has(rowId(t))).length
            return Math.max(0, j.left_out + oldIn([j.id]) - seen)
          })
        : [Math.max(0, p.left_out + oldIn(p.jobs.map((j) => j.id)) - shown.size)]
      const older = Math.max(...remaining)
      add({
        id,
        level: "process",
        title: p.title,
        parent: ROOT,
        children: jobs,
        items: keys,
        where: { text: [map.name, p.group].filter(Boolean).join(" · ") },
        cluster: map.key,
        leftOut: older,
        leftOutAtLeast: remaining.filter(Boolean).length > 1,
        emptyNote: emptyNote(older),
      })
      return id
    })
    // Maps keep the order they are sent in; the busiest process of each leads.
    ids.sort((a, b) => nodes.get(b)!.items.length - nodes.get(a)!.items.length)
    processes.push(...ids)
  }

  const noPlace = { empty: "No job matches these" }
  const olderUnplaced = data.left_out.no_job + oldUnplaced
  add({
    id: UNPLACED,
    level: "group",
    title: "No Place Yet",
    parent: ROOT,
    items: unplaced,
    where: noPlace,
    loose: true,
    leftOut: olderUnplaced,
    emptyNote: olderUnplaced ? emptyNote(olderUnplaced) : "Every ticket has a job",
  })
  nodes.get(UNPLACED)!.children = epicGroups(UNPLACED, unplaced, () => noPlace, true)
  add({
    id: ROOT,
    level: "view",
    title: "Processes",
    parent: null,
    children: [...processes, UNPLACED],
    items: [...items.keys()],
    where: {},
    leftOut: Math.max(0, data.left_out.total + old.length - opened([...jobNames.keys()]).size),
  })

  return { root: ROOT, nodes, items, levels: LEVELS, asOf: data.as_of, marks: roadmapMarks() }
}

/** How many open tickets have a job. */
export function placedShare(graph: ZoomGraph): { placed: number; open: number } {
  const open = [...graph.items.values()].filter((t) => t.state !== "done" && t.state !== "canceled")
  return { placed: open.filter((t) => t.links.some((l) => l.startsWith("j:"))).length, open: open.length }
}
