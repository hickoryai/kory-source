import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { Painter, readPalette } from "@/zoom-map/engine/draw"
import { makePose } from "@/zoom-map/engine/layout"
import { PlanZoom } from "@/zoom-map/engine/plan-zoom"
import { planGraphApi, type PlanGraph, type PlanTicket } from "@/lib/api/plan-graph"
import { roadmapApi } from "@/lib/api/roadmap"

import { processesGraph } from "@/zoom-map/views/processes-model"
import { countLevels, listName } from "@/lib/roadmap-names"

import { RoadmapZoomView } from "./roadmap-zoom"
import { mapRead } from "./zoom-host"
import { roadmapGraph, type RoadmapMilestone } from "@/zoom-map/views/roadmap-zoom-model"
import { useOlder } from "@/zoom-map/views/zoom-older"

// A made-up library. The read is on 2031-04-20.
const NOW = Date.parse("2031-04-20T12:00:00Z") / 1000
const DAY = 86_400

const ticket = (key: string, over: Partial<PlanTicket> = {}): PlanTicket => ({
  key, title: `Work ${key}`, state: "progress", moved: NOW - DAY, age: 3, ...over,
})

type Item = PlanGraph["roadmaps"][number]["items"][number]
const item = (key: string, initiative: string, over: Partial<Item> = {}): Item => ({
  key: `lib/${key}`, initiative, title: `Item ${key}`, kind: "checkpoint", state: "to_come", word: "To come",
  date: "2031-06-01", left_out: 0, ...over,
})
const shipped = { state: "shipped", word: "Shipped", date: "2030-03-01" }

const DATA: PlanGraph = {
  window: "90",
  as_of: NOW,
  tickets: [
    ticket("LB-1", { items: ["lib/cards"], jobs: ["desk/j1"] }),
    ticket("LB-2", { state: "todo" }),
  ],
  epics: [],
  maps: [{ key: "desk", name: "Front Desk", processes: [], jobs: [
    { id: "desk/j1", title: "Lend a book", decisions: 0, left_out: 0 },
    { id: "desk/j2", title: "Shelve returns", decisions: 0, left_out: 2 },
  ] }],
  roadmaps: [{
    key: "lib", name: "River Libraries",
    initiatives: [
      { key: "lending", name: "Easy borrowing", left_out: 2, track: { word: "Behind" } },
      { key: "desk", name: "Quick front desk", parent: "lending", left_out: 2 },
      { key: "signs", name: "New signs", left_out: 3 },
    ],
    items: [
      item("cards", "desk", { word: "Building", state: "building" }),
      item("queue", "desk", { ...shipped, left_out: 2 }),
      item("later", "desk", { date: "2032-01-01" }),
      item("paint", "signs", { ...shipped, left_out: 3 }),
    ],
  }],
  decisions: {},
  left_out: { total: 5, no_epic: 5, no_job: 3, no_item: 0 },
}

const FULL: PlanGraph = {
  ...DATA,
  window: "all",
  tickets: [
    ...DATA.tickets,
    ...["LB-3", "LB-4"].map((k) => ticket(k, { state: "done", items: ["lib/queue"], jobs: ["desk/j2"], moved: NOW - 300 * DAY })),
    ...["LB-5", "LB-6", "LB-7"].map((k) => ticket(k, { state: "done", items: ["lib/paint"], moved: NOW - 300 * DAY })),
  ],
  left_out: { total: 0, no_epic: 0, no_job: 0, no_item: 0 },
}

const build = (over: Partial<Parameters<typeof roadmapGraph>[1]> = {}, data = DATA) =>
  roadmapGraph(data, { roadmap: "lib", milestones: [], ...over })

describe("the Idle signal", () => {
  const [chosen] = DATA.roadmaps
  const rows = [
    item("far", "desk", { idle: true, date: "2031-09-01" }),
    item("soon", "desk", { idle: true, date: "2031-05-20" }),
    item("past", "desk", { idle: true, date: "2031-04-01", word: "Late", late_days: 19 }),
    item("none", "desk", { unlinked: true }),
    item("busy", "desk"),
  ]
  const made = () => build({}, { ...DATA, tickets: [ticket("LB-8", { items: ["lib/past"] })], roadmaps: [{ ...chosen!, items: rows }] })
  afterEach(cleanup)

  it("marks an idle item louder as its date nears, and loudest after it", () => {
    const { graph } = made()
    const flag = (k: string) => graph.nodes.get(`m:lib/${k}`)!.flag
    expect(["far", "soon", "past"].map((k) => [flag(k)!.word, flag(k)!.strength])).toEqual([["Idle", 1], ["Idle", 2], ["Idle", 3]])
    expect(graph.nodes.get("m:lib/past")!.status!.word).toBe("Late")
    expect(flag("busy")).toBeUndefined()
  })

  it("says an item with nothing linked is not linked yet, not idle", () => {
    const { graph } = made()
    const none = graph.nodes.get("m:lib/none")!
    expect([none.flag!.word, none.flag!.tone, none.emptyNote]).toEqual(["Not linked yet", "mute", "Not linked yet"])
    expect(graph.nodes.get("m:lib/busy")!.emptyNote).toBe("No ticket to show")
  })

  it("counts an initiative's idle items, through those below it, and names them in the legend", () => {
    const { graph, detail } = made()
    expect(graph.nodes.get("i:desk")!.flag!.word).toBe("3 Idle")
    expect(graph.nodes.get("i:lending")!.flag!.word).toBe("3 Idle")
    expect(graph.flags!.map((f) => f.word)).toEqual(["Idle: linked work, none open", "Idle, due within 30 days", "Idle, past its date", "Not linked yet"])
    expect(detail.roadmaps[0]!.items.map((i) => i.word)).toEqual(["To come", "To come", "Late", "To come", "To come"])
    expect(build().graph.flags).toEqual([])
  })

  it.each([105, 160, 200, 450])("keeps the mark inside a box %i wide", (width) => {
    const drawn: [string, number][] = []
    const g = new Proxy({ fillText: (s: string, x: number) => drawn.push([s, x]), measureText: (s: string) => ({ width: s.length * 6 }) } as Record<string, unknown>, {
      get: (target, key: string) => target[key] ?? (() => {}),
      set: () => true,
    }) as unknown as CanvasRenderingContext2D
    const painter = new Painter(g)
    painter.palette = readPalette(document.body)
    const pose = makePose(made().graph, "m:lib/far", width, 640, false, painter.measure)
    const [panel] = pose.panels
    painter.panels(pose, 1, (x, y) => [x, y], width, 640)
    const mark = drawn.find(([s]) => s.startsWith("!"))!
    expect(mark[1]).toBeGreaterThanOrEqual(panel!.x)
    expect(mark[1] + mark[0].length * 6).toBeLessThanOrEqual(panel!.x + panel!.w)
    if (width === 450) expect(mark[0]).toBe("! Idle")
  })

  it("keeps a long count inside a header too narrow for it", () => {
    const rows = Array.from({ length: 1000 }, (_, i) => item(`n${i}`, "desk", { idle: true }))
    const { graph } = build({}, { ...DATA, roadmaps: [{ ...chosen!, items: rows }] })
    const drawn: string[] = []
    const g = new Proxy({ fillText: (s: string) => drawn.push(s), measureText: (s: string) => ({ width: s.length * 8 }) } as Record<string, unknown>, {
      get: (target, key: string) => target[key] ?? (() => {}),
      set: () => true,
    }) as unknown as CanvasRenderingContext2D
    const painter = new Painter(g)
    painter.palette = readPalette(document.body)
    const pose = makePose(graph, "i:lending", 1200, 640, false, painter.measure)
    // The box mid-way through a move, 36 px wide.
    painter.panels(pose, 1, (x, y) => [x * (36 / pose.panels[0]!.w), y], 1200, 640)
    expect(drawn).toContain("!")
    expect(drawn).not.toContain("!1000")
  })

  type Rect = [x: number, y: number, w: number, h: number]
  type Rounded = [...Rect, radius: number]
  /** The canvas calls that paint the flagged boxes of the desk, in the order they are made. */
  function paintDesk(sx: number, sy: number) {
    const washes: Rounded[] = []
    const marks: { x: number; y: number; w: number; h: number; color: string; clip?: Rounded; left?: Rounded; after: Rect[] }[] = []
    let path: Rounded | undefined
    let clip: Rounded | undefined
    // As on a canvas: a clip lasts until the state saved before it is restored.
    const saved: (Rounded | undefined)[] = []
    let open: (typeof marks)[number] | undefined
    const px = () => Number(/([\d.]+)px/.exec(state.font as string)![1])
    const state: Record<string, unknown> = {
      measureText: (s: string) => ({ width: s.length * px() * 0.6 }),
      beginPath: () => (path = undefined),
      roundRect: (...r: Rounded) => (path = r),
      // A box starts with its own ground: what follows a mark is its box's only until the next one.
      fill: () => {
        if (state.fillStyle === "white") open = undefined
        if (state.fillStyle === "red" && path) washes.push(path)
      },
      clip: () => (clip = path),
      save: () => saved.push(clip),
      restore: () => {
        if (saved.length) clip = saved.pop()
        if (open) open.left = clip
      },
      // The canvas paints a negative size leftward or upward.
      fillRect: (x: number, y: number, w: number, h: number) => open?.after.push([Math.min(x, x + w), Math.min(y, y + h), Math.abs(w), Math.abs(h)]),
      fillText: (s: string, x: number, y: number) => {
        if (s === "!") marks.push((open = { x, y, w: px() * 0.6, h: px(), color: state.fillStyle as string, clip, left: clip, after: [] }))
      },
    }
    const g = new Proxy(state, { get: (target, key: string) => target[key] ?? (() => {}) }) as unknown as CanvasRenderingContext2D
    const painter = new Painter(g)
    painter.palette = { ...readPalette(document.body), idle: "red", panel: "white" }
    const pose = makePose(made().graph, "i:desk", 1200, 640, false, painter.measure)
    painter.panels(pose, 1, (x, y) => [x * sx, y * sy], 1200, 640)
    return { washes, marks, flagged: pose.panels.filter((p) => p.node.flag?.strength) }
  }

  const BARE = [
    ["narrow", 20 / 1200, 1],
    ["narrow and short", 20 / 1200, 0.05],
    ["short enough for the wash to reach the first band", 0.042, 0.1],
    ["wide and short", 1, 0.05],
    ["smaller than the mark", 0.006, 0.006],
  ] as const

  it.each(BARE)("draws the bare mark on a flagged box that is %s", (_, sx, sy) => {
    const { washes, marks, flagged } = paintDesk(sx, sy)
    expect(washes).toHaveLength(3)
    expect(marks).toHaveLength(3)
    marks.forEach((m, i) => {
      const [x, y, w, h] = washes[i]!
      // Inside the painted wash on all four sides.
      expect(m.x).toBeGreaterThanOrEqual(x - 1e-6)
      expect(m.x + m.w).toBeLessThanOrEqual(x + w + 1e-6)
      expect(m.y).toBeGreaterThanOrEqual(y - 1e-6)
      expect(m.y + m.h).toBeLessThanOrEqual(y + h + 1e-6)
      // On the solid header the mark takes the panel's color.
      expect(m.color).toBe(flagged[i]!.node.flag!.strength === 3 ? "white" : "red")
    })
  })

  it.each(BARE)("clips the bare mark to the wash of its own box, %s", (_, sx, sy) => {
    const { washes, marks } = paintDesk(sx, sy)
    expect(marks.map((m) => m.clip)).toEqual(washes)
    // And lets go of it, so the next box is not cut to this one's wash.
    expect(marks.map((m) => m.left)).toEqual([undefined, undefined, undefined])
  })

  it.each(BARE)("paints nothing over the bare mark of a box that is %s", (_, sx, sy) => {
    const { marks } = paintDesk(sx, sy)
    for (const m of marks) expect(m.after.filter(([x, y, w, h]) => x < m.x + m.w && x + w > m.x && y < m.y + m.h && y + h > m.y)).toEqual([])
  })

  it.each([
    ["m:lib/far", "Idle: linked work, none open."],
    ["m:lib/soon", "Idle, due within 30 days."],
    ["m:lib/past", "Idle, past its date."],
    ["m:lib/none", "Not linked yet."],
    ["m:lib/busy", ""],
  ])("says the flag of the box picked with the keys, %s, in the legend's words", (id, words) => {
    const { graph } = made()
    render(<PlanZoom graph={{ ...graph, root: "i:desk" }} label="Library" renderItem={() => null} />, { wrapper: MemoryRouter })
    const canvas = screen.getByRole("application")
    const title = `${graph.nodes.get(id)!.title}.`
    const said = () => screen.getByRole("status").textContent!
    fireEvent.keyDown(canvas, { key: "Home" })
    for (let i = 0; i < rows.length && !said().startsWith(title); i++) fireEvent.keyDown(canvas, { key: "ArrowRight" })
    expect(said()).toBe([title, words, "Press Enter to open."].filter(Boolean).join(" "))
  })

  it("draws the word on the box, beside the status", () => {
    const { graph } = made()
    const drawn: string[] = []
    const g = new Proxy({ fillText: (s: string) => drawn.push(s), measureText: (s: string) => ({ width: s.length * 6 }) } as Record<string, unknown>, {
      get: (target, key: string) => target[key] ?? (() => {}),
      set: () => true,
    }) as unknown as CanvasRenderingContext2D
    const painter = new Painter(g)
    painter.palette = readPalette(document.body)
    const pose = makePose(graph, "i:desk", 1200, 640, false, painter.measure)
    painter.panels(pose, 1, (x, y) => [x, y], 1200, 640)
    expect(drawn.filter((s) => s === "! Idle")).toHaveLength(3)
    expect(drawn).toContain("◆ Late")
  })
})

describe("the roadmap zoom graph", () => {
  it("goes initiative, sub initiative, item, epic, with the server's words", () => {
    const { graph } = build()
    expect(graph.nodes.get("r")!.children).toEqual(["i:lending", "u"])
    expect(graph.nodes.get("i:lending")!.children).toEqual(["i:desk"])
    expect(graph.nodes.get("i:desk")!.children[0]).toBe("m:lib/cards")
    expect(graph.nodes.get("m:lib/cards")!.children).toEqual(["g:m:lib/cards|"])
    expect(graph.nodes.get("m:lib/cards")!.status!.word).toBe("Building")
    expect(graph.nodes.get("i:lending")!.status!.word).toBe("Behind")
    expect(graph.nodes.get("u")!.items).toEqual(["LB-2"])
    expect(graph.nodes.get("u")!.title).toBe("Not on the Roadmap")
    expect(graph.levels.map((l) => l.label).slice(1, 3)).toEqual(["Initiative", "Sub initiative"])
  })

  it("counts each level by its own name in a list that holds both", () => {
    expect(countLevels([{}, { parent: "a" }, { parent: "a" }])).toBe("1 initiative, 2 sub initiatives")
    expect(countLevels([{ parent: "a" }])).toBe("1 sub initiative")
    expect(countLevels([])).toBe("0 initiatives")
    expect(listName([])).toBe("initiative")
    expect(listName([{ parent: "a" }])).toBe("sub initiative")
    expect(listName([{ parent: "a" }, {}])).toBe("initiative")
  })

  it("mutes a group with no work in the window and counts what the read left out", () => {
    const { graph } = build()
    const queue = graph.nodes.get("m:lib/queue")!
    expect([queue.quiet, queue.leftOut]).toEqual([true, 2])
    expect(graph.nodes.get("m:lib/cards")!.quiet).toBe(false)
    expect(graph.nodes.get("i:desk")!.quiet).toBe(false)
    const pose = makePose(graph, "i:desk", 1200, 640, false, (s, size) => s.length * size * 0.55)
    expect(pose.chips.map((c) => c.label)).toContain("2 finished earlier ›")
  })

  it("keeps a late group's word when it is muted", () => {
    const [chosen] = DATA.roadmaps
    const late = build({}, { ...DATA, roadmaps: [{ ...chosen!, items: [...chosen!.items, item("slip", "desk", { word: "Late", late_days: 4 })] }] })
    const slip = late.graph.nodes.get("m:lib/slip")!
    expect([slip.quiet, slip.status!.word]).toEqual([true, "Late"])
  })

  it("opens the older boxes of that group only", () => {
    const { graph } = build({ older: { full: FULL, opened: new Set(["m:lib/queue"]) } })
    expect(graph.nodes.get("m:lib/queue")!.items).toEqual(["LB-3", "LB-4"])
    expect(graph.nodes.get("m:lib/queue")!.leftOut).toBe(0)
    expect(graph.nodes.get("i:lending")!.leftOut).toBe(0)
    expect(graph.nodes.get("r")!.leftOut).toBe(DATA.left_out.total - 2)
    expect(graph.items.has("LB-5")).toBe(false)
  })

  it("folds an initiative that finished before the window, until it is asked for", () => {
    const { graph, folded } = build()
    expect(folded).toEqual([{ key: "signs", name: "New signs" }])
    expect(graph.nodes.has("i:signs")).toBe(false)
    expect(build({ unfolded: true }).graph.nodes.get("i:signs")!.leftOut).toBe(3)
    expect(build({}, { ...DATA, window: "all" }).folded).toEqual([])
  })

  it("never folds a future item, or an item on a milestone still to come", () => {
    const [chosen] = DATA.roadmaps
    const onMilestone: PlanGraph = {
      ...DATA,
      roadmaps: [{ ...chosen!, items: chosen!.items.map((i) => (i.initiative === "signs" ? { ...i, milestone: "m1" } : i)) }],
    }
    const ahead: RoadmapMilestone[] = [{ key: "m1", name: "Spring opening", date: "2031-05-01" }]
    expect(build({ milestones: ahead }, onMilestone).folded).toEqual([])
    expect(build({ milestones: null }, onMilestone).folded).toEqual([])
    expect(build({ milestones: [{ ...ahead[0]!, date: "2031-01-01" }] }, onMilestone).folded).toHaveLength(1)
    expect(build().graph.nodes.has("m:lib/later")).toBe(true)
  })
})

describe("older work in the zoom graphs", () => {
  const done = (key: string, over: Partial<PlanTicket> = {}) => ticket(key, { state: "done", moved: NOW - 300 * DAY, ...over })
  const epic = (key: string, items?: string[]) => ({ ...done(key, { items }), left_out: 0 })

  it("opens the unlinked older tickets under Not on the Roadmap", () => {
    const data = { ...DATA, tickets: [DATA.tickets[0]!], left_out: { total: 2, no_epic: 2, no_job: 2, no_item: 1 } }
    const full = { ...FULL, tickets: [...data.tickets, done("LB-8"), done("LB-9", { items: ["lib/queue"] })] }
    expect(build({}, data).graph.nodes.get("u")!.quiet).toBe(true)
    const off = build({ older: { full, opened: new Set(["u"]) } }, data).graph.nodes.get("u")!
    expect([off.items, off.leftOut]).toEqual([["LB-8"], 0])
  })

  it("takes revealed rows off the total once when there are several roadmaps", () => {
    const roadmaps = [...DATA.roadmaps, { ...DATA.roadmaps[0]!, key: "other", initiatives: [], items: [] }]
    const { graph } = build({ older: { full: { ...FULL, roadmaps }, opened: new Set(["m:lib/queue"]) } }, { ...DATA, roadmaps })
    expect(graph.nodes.get("i:lending")!.leftOut).toBe(0)
    // The folded company still hides its three.
    expect(graph.nodes.get("r")!.leftOut).toBe(3)
    const bigger = [{ ...roadmaps[0]!, initiatives: roadmaps[0]!.initiatives.map((i) => (i.key === "lending" ? { ...i, left_out: 4 } : i)) }, roadmaps[1]!]
    const more = { ...FULL, roadmaps: bigger, tickets: [...FULL.tickets, done("LB-10", { items: ["lib/later"] }), done("LB-11", { items: ["lib/later"] })] }
    const company = build({ older: { full: more, opened: new Set(["m:lib/queue"]) } }, { ...DATA, roadmaps: bigger })
    expect(company.graph.nodes.get("i:lending")!.leftOut).toBe(2)
    expect(company.graph.nodes.get("r")!.leftOut).toBe(3)
  })

  it("does not count a shared ticket that another company already shows", () => {
    const [chosen] = DATA.roadmaps
    const shared: PlanGraph = {
      ...DATA,
      roadmaps: [
        {
          ...chosen!,
          initiatives: [{ key: "a", name: "Lending", left_out: 1 }, { key: "b", name: "Signs", left_out: 1 }],
          items: [item("one", "a", { left_out: 1 }), item("two", "b", { left_out: 1 })],
        },
        { ...chosen!, key: "other", initiatives: [], items: [] },
      ],
      tickets: [],
      left_out: { total: 1, no_epic: 1, no_job: 1, no_item: 0 },
    }
    const full = { ...shared, tickets: [done("LB-8", { items: ["lib/one", "lib/two"] })] }
    const { graph } = build({ older: { full, opened: new Set(["m:lib/one"]) } }, shared)
    expect(graph.nodes.get("r")!.items).toEqual(["LB-8"])
    expect(graph.nodes.get("r")!.leftOut).toBe(0)
    expect(graph.nodes.get("i:b")!.leftOut).toBe(1)

    // LB-8 gains its second company after the windowed read, where B counted only LB-9.
    const later = { ...shared, tickets: [done("LB-8", { items: ["lib/one", "lib/two"] }), done("LB-9", { items: ["lib/two"] })] }
    const moved = build({ older: { full: later, opened: new Set(["m:lib/one"]) } }, { ...shared, left_out: { ...shared.left_out, total: 2 } })
    expect(moved.graph.nodes.get("r")!.leftOut).toBe(1)
  })

  it("names an old finished epic with no ticket in view and counts none", () => {
    const data: PlanGraph = {
      ...DATA,
      tickets: [ticket("LB-1", { items: ["lib/cards"], parent: "LB-20" }), ticket("LB-2", { state: "todo", parent: "LB-22" })],
      // LB-20 and LB-22 have a child in view; LB-21 and LB-23 have none.
      epics: [epic("LB-20", ["lib/cards"]), epic("LB-21", ["lib/queue"]), epic("LB-22"), epic("LB-23")],
      left_out: { total: 0, no_epic: 0, no_job: 0, no_item: 0 },
      roadmaps: [{ ...DATA.roadmaps[0]!, initiatives: DATA.roadmaps[0]!.initiatives.map((i) => ({ ...i, left_out: 0 })), items: [item("cards", "desk"), item("queue", "desk")] }],
    }
    const several = { ...data, roadmaps: [...data.roadmaps, { ...data.roadmaps[0]!, key: "other", initiatives: [], items: [] }] }
    for (const read of [data, several]) {
      const { graph } = build({}, read)
      expect(["m:lib/cards", "m:lib/queue", "i:desk", "i:lending", "u", "r"].map((id) => graph.nodes.get(id)!.leftOut)).toEqual([0, 0, 0, 0, 0, 0])
      for (const [id, up] of [["g:m:lib/queue|LB-21", "m:lib/queue"], ["g:u|LB-23", "u"]] as const) {
        const node = graph.nodes.get(id)!
        expect([node.title, node.quiet, node.items]).toEqual([`Work ${id.split("|")[1]}`, true, []])
        expect(graph.nodes.get(up)!.children).toContain(id)
      }
    }
  })

  it("does not say nothing is linked where an old epic is", () => {
    const data: PlanGraph = {
      ...DATA,
      tickets: [],
      epics: [epic("LB-21", ["lib/queue"]), epic("LB-23")],
      roadmaps: [{ ...DATA.roadmaps[0]!, initiatives: [{ key: "a", name: "Lending", left_out: 0 }], items: [item("queue", "a")] }],
      left_out: { total: 0, no_epic: 0, no_job: 0, no_item: 0 },
    }
    const { graph } = build({}, data)
    expect(["m:lib/queue", "i:a", "u"].map((id) => graph.nodes.get(id)!.emptyNote)).toEqual(Array(3).fill("Only older finished work"))
  })

  it("moves a ticket that stopped being an epic, and gives its page the same rows", () => {
    const [chosen] = DATA.roadmaps
    const data: PlanGraph = {
      ...DATA,
      tickets: [ticket("LB-30", { items: ["lib/one"] })],
      epics: [{ ...ticket("LB-30", { items: ["lib/one"] }), left_out: 0 }],
      roadmaps: [{ ...chosen!, initiatives: [{ key: "a", name: "Lending", left_out: 0 }], items: [item("one", "a"), item("two", "a")] }],
      decisions: { "LB-30": ["dec_old"] },
    }
    const full = { ...data, epics: [], tickets: [ticket("LB-30", { items: ["lib/two"] }), ticket("LB-31", { items: ["lib/two"] })], decisions: { "LB-31": ["dec_new"] } }
    const { graph, detail } = build({ older: { full, opened: new Set(["m:lib/one"]) } }, data)
    expect(graph.nodes.get("m:lib/one")!.items).toEqual([])
    expect(graph.nodes.get("m:lib/two")!.items).toEqual(["LB-30", "LB-31"])
    expect(detail.tickets.map((t) => [t.key, t.items])).toEqual([["LB-30", ["lib/two"]], ["LB-31", ["lib/two"]]])
    expect([graph.items.get("LB-30")!.decisionIds, graph.items.get("LB-31")!.decisionIds]).toEqual([[], ["dec_new"]])
    expect(detail.decisions).toEqual({ "LB-31": ["dec_new"] })
  })

  it("keeps a ticket moved to an item and a job that only the whole graph has", () => {
    const [chosen] = DATA.roadmaps
    const [map] = DATA.maps
    const full: PlanGraph = {
      ...FULL,
      tickets: [ticket("LB-1", { items: ["lib/fresh"], jobs: ["desk/j9"] })],
      roadmaps: [{ ...chosen!, items: [...chosen!.items, item("fresh", "desk")] }],
      maps: [{ ...map!, jobs: [...map!.jobs, { id: "desk/j9", title: "Order books", decisions: 0, left_out: 0 }] }],
    }
    const { graph, detail } = build({ older: { full, opened: new Set(["m:lib/queue"]) } })
    expect(graph.nodes.get("m:lib/fresh")!.items).toEqual(["LB-1"])
    expect(graph.nodes.get("m:lib/fresh")!.where.chips!.map((c) => c.label)).toEqual(["Order books · 1"])
    expect(detail.roadmaps).toBe(full.roadmaps)
    expect(detail.maps).toBe(full.maps)
    // LB-2 is not in the whole graph, so it is gone from every part of the view.
    expect(graph.items.has("LB-2")).toBe(false)
  })

  it("is built from the windowed read alone until the whole graph arrives", () => {
    expect(build({ older: { full: null, opened: new Set(["m:lib/queue"]) } })).toEqual(build())
  })

  it("names each epic among the smaller ones and counts none", () => {
    const [chosen] = DATA.roadmaps
    const keys = Array.from({ length: 30 }, (_, n) => `LB-${40 + n}`)
    const data: PlanGraph = {
      ...DATA,
      tickets: keys.map((k) => ticket(`${k}-child`, { items: ["lib/cards"], parent: k })),
      epics: keys.map((k) => ({ ...done(k, { items: ["lib/cards"] }), left_out: 0 })),
      roadmaps: [{ ...chosen!, initiatives: [{ key: "a", name: "Lending", left_out: 0 }], items: [item("cards", "a")] }],
      left_out: { total: 0, no_epic: 0, no_job: 0, no_item: 0 },
    }
    const { graph } = build({}, data)
    const pooled = graph.nodes.get("g:m:lib/cards|+")!
    expect(pooled.children).toHaveLength(30 - 21)
    for (const id of pooled.children) expect(graph.nodes.get(id)!.title).toBe(`Work ${id.split("|")[1]}`)
    for (const k of keys) expect(graph.nodes.has(`g:m:lib/cards|${k}`)).toBe(true)
    expect(["m:lib/cards", "i:a", "r"].map((id) => graph.nodes.get(id)!.leftOut)).toEqual([0, 0, 0])
  })

  it("moves the older-work control with a ticket that changed item between the reads", () => {
    const [chosen] = DATA.roadmaps
    const data: PlanGraph = {
      ...DATA,
      tickets: [],
      roadmaps: [{ ...chosen!, initiatives: [{ key: "a", name: "Lending", left_out: 1 }], items: [item("one", "a", { left_out: 1 }), item("two", "a")] }],
      left_out: { total: 1, no_epic: 1, no_job: 1, no_item: 0 },
    }
    const full = { ...data, tickets: [done("LB-8", { items: ["lib/two"] })] }
    const counts = (opened: string) => {
      const { graph } = build({ older: { full, opened: new Set([opened]) } }, data)
      return ["m:lib/one", "m:lib/two", "i:a", "r"].map((id) => graph.nodes.get(id)!.leftOut)
    }
    expect(counts("m:lib/one")).toEqual([0, 1, 1, 1])
    expect(counts("m:lib/two")).toEqual([0, 0, 0, 0])
  })

  it("places an epic by the full read once it is there", () => {
    const [chosen] = DATA.roadmaps
    const data: PlanGraph = {
      ...DATA,
      tickets: [],
      epics: [epic("LB-30", ["lib/one"])],
      roadmaps: [{ ...chosen!, initiatives: [{ key: "a", name: "Lending", left_out: 0 }], items: [item("one", "a"), item("two", "a")] }],
      left_out: { total: 0, no_epic: 0, no_job: 0, no_item: 0 },
    }
    const placed = (now: PlanTicket) => {
      const full = { ...data, tickets: [now], epics: [{ ...now, left_out: 0 }] }
      return build({ older: { full, opened: new Set(["m:lib/one"]) } }, data).graph
    }
    expect(build({}, data).graph.nodes.has("g:m:lib/one|LB-30")).toBe(true)

    const finished = placed(done("LB-30", { items: ["lib/two"] }))
    expect(finished.nodes.has("g:m:lib/one|LB-30")).toBe(false)
    expect(finished.nodes.get("g:m:lib/two|LB-30")!.quiet).toBe(true)
    expect(finished.nodes.get("r")!.leftOut).toBe(0)

    const reopened = placed(ticket("LB-30", { items: ["lib/two"] }))
    const two = reopened.nodes.get("m:lib/two")!
    expect([two.items, two.leftOut, two.quiet]).toEqual([["LB-30"], 0, false])
    expect(reopened.nodes.get("g:m:lib/two|LB-30")!.items).toEqual(["LB-30"])
  })

  it("takes today and the window start from the viewer's calendar near midnight", () => {
    vi.stubEnv("TZ", "America/Denver")
    // 03:00 UTC on April 20 is still April 19 in Denver, and the window starts on January 19, not the UTC 20th.
    const [chosen] = DATA.roadmaps
    const data: PlanGraph = {
      ...DATA,
      as_of: Date.parse("2031-04-20T03:00:00Z") / 1000,
      roadmaps: [{ ...chosen!, initiatives: [{ key: "signs", name: "New signs", left_out: 0 }], items: [item("paint", "signs", { ...shipped, date: "2031-01-19" })] }],
    }
    expect(build({}, data).folded).toEqual([])
    const onMilestone = { ...data, roadmaps: [{ ...data.roadmaps[0]!, items: [item("paint", "signs", { ...shipped, milestone: "m1" })] }] }
    expect(build({ milestones: [{ key: "m1", name: "Opening", date: "2031-04-19" }] }, onMilestone).folded).toEqual([])
    vi.unstubAllEnvs()
  })

  it("counts a folded company in the total of several roadmaps", () => {
    const roadmaps = [...DATA.roadmaps, { ...DATA.roadmaps[0]!, key: "other", initiatives: [], items: [] }]
    const data = { ...DATA, roadmaps: [{ ...roadmaps[0]!, initiatives: [{ key: "signs", name: "New signs", left_out: 1 }], items: [item("paint", "signs", { ...shipped, left_out: 1 })] }, roadmaps[1]!] }
    const { graph, folded } = build({}, data)
    expect(folded).toHaveLength(1)
    expect(graph.nodes.get("r")!.leftOut).toBe(1)
  })

  it("keeps the count of an unopened job under Other Jobs", () => {
    const [map] = DATA.maps
    const data = { ...DATA, maps: [{ ...map!, jobs: map!.jobs.map((j) => ({ ...j, left_out: 1 })) }] }
    const full = { ...FULL, tickets: [...DATA.tickets, done("LB-8", { jobs: ["desk/j1"] }), done("LB-9", { jobs: ["desk/j2"] })] }
    expect(processesGraph(data).nodes.get("p:desk/")!.leftOutAtLeast).toBe(true)
    const other = processesGraph(data, { full, opened: new Set(["j:desk/j2"]) }).nodes.get("p:desk/")!
    expect([other.leftOut, other.leftOutAtLeast]).toEqual([1, false])
  })
})

describe("asking for older work", () => {
  afterEach(() => vi.restoreAllMocks())

  it("asks again after a failed read, and a new window closes what was opened", async () => {
    const read = vi.spyOn(planGraphApi, "graph").mockRejectedValueOnce(new Error("offline")).mockResolvedValue(FULL)
    const { result, rerender } = renderHook((data: PlanGraph) => useOlder(data, mapRead.graph), { initialProps: DATA })
    act(() => result.current.open("j:desk/j2"))
    await waitFor(() => expect(result.current.error).toBe("offline"))
    act(() => result.current.open("j:desk/j2"))
    await waitFor(() => expect(result.current.older.full).toBe(FULL))
    expect(read).toHaveBeenCalledTimes(2)
    rerender({ ...DATA, window: "30" })
    rerender(DATA)
    expect(result.current.older.opened.size).toBe(0)
    expect(read).toHaveBeenCalledTimes(2)
  })

  it.each([60, 0])("drops the whole graph when the windowed read is replaced %i seconds later, and reads it again", async (later) => {
    let arrive: (full: PlanGraph) => void = () => {}
    const read = vi
      .spyOn(planGraphApi, "graph")
      .mockResolvedValueOnce(FULL)
      .mockImplementation(() => new Promise((resolve) => (arrive = resolve)))
    const { result, rerender } = renderHook((data: PlanGraph) => useOlder(data, mapRead.graph), { initialProps: DATA })
    act(() => result.current.open("j:desk/j2"))
    await waitFor(() => expect(result.current.older.full).toBe(FULL))

    const newer = { ...DATA, as_of: NOW + later, tickets: [...DATA.tickets, ticket("LB-9")] }
    rerender(newer)
    expect(result.current.older.full).toBeNull()
    expect(result.current.all!.tickets.map((t) => t.key)).toContain("LB-9")

    const again = { ...FULL, as_of: NOW + later }
    await act(async () => arrive(again))
    expect(result.current.older.full).toBe(again)
    expect(read).toHaveBeenCalledTimes(2)
  })
})

describe("jobs in the Processes zoom graph", () => {
  it("mutes a job with no work in the window and hides none", () => {
    const graph = processesGraph(DATA)
    expect(graph.nodes.get("j:desk/j1")!.quiet).toBe(false)
    expect([graph.nodes.get("j:desk/j2")!.quiet, graph.nodes.get("j:desk/j2")!.leftOut]).toEqual([true, 2])
    const opened = processesGraph(DATA, { full: FULL, opened: new Set(["j:desk/j2"]) })
    expect(opened.nodes.get("j:desk/j2")!.items).toEqual(["LB-3", "LB-4"])
  })
})

describe("the Roadmap zoom view", () => {
  beforeEach(() => {
    window.localStorage.clear()
    vi.spyOn(planGraphApi, "graph").mockImplementation((w) => Promise.resolve({ ...DATA, window: w ?? "90" }))
    vi.spyOn(roadmapApi, "milestones").mockResolvedValue({
      roadmap: { key: "lib", name: "River Libraries", starts_on: "2031-01-01" },
      milestones: [{ key: "m1", name: "Spring opening", date: "2031-05-01" }],
    } as unknown as Awaited<ReturnType<typeof roadmapApi.milestones>>)
    HTMLCanvasElement.prototype.getContext = vi.fn(() => null)
  })
  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
  })

  const open = () => render(<MemoryRouter><RoadmapZoomView roadmap="lib" /></MemoryRouter>)

  it("says which window is in effect, keeps the choice and always lists milestones", async () => {
    open()
    expect(await screen.findByText(/last 90 days/)).toBeTruthy()
    expect(await screen.findByText(/Spring opening/)).toBeTruthy()
    fireEvent.click(screen.getByRole("button", { name: "1 Year" }))
    await waitFor(() => expect(screen.getByText(/last year/)).toBeTruthy())
    expect(planGraphApi.graph).toHaveBeenLastCalledWith("365")
    expect(window.localStorage.getItem("kory-plan-window")).toBe("365")
    expect(screen.getByText(/Spring opening/)).toBeTruthy()
    cleanup()
    open()
    expect(await screen.findByText(/last year/)).toBeTruthy()
  })

  it("folds nothing on a milestone date read for an earlier graph", async () => {
    const [chosen] = DATA.roadmaps
    const roadmaps = [{ ...chosen!, initiatives: [{ key: "signs", name: "New signs", left_out: 0 }], items: [item("paint", "signs", { ...shipped, milestone: "m1" })] }]
    vi.mocked(planGraphApi.graph).mockImplementation((w) =>
      // Both windows are read within the same second.
      Promise.resolve({ ...DATA, roadmaps, window: w ?? "90" }),
    )
    const past = {
      roadmap: { key: "lib", name: "River Libraries", starts_on: "2031-01-01" },
      milestones: [{ key: "m1", name: "Spring opening", date: "2031-03-01" }],
    } as unknown as Awaited<ReturnType<typeof roadmapApi.milestones>>
    vi.mocked(roadmapApi.milestones).mockResolvedValueOnce(past).mockReturnValue(new Promise(() => {}))
    open()
    expect(await screen.findByRole("button", { name: /Finished earlier/ })).toBeTruthy()
    fireEvent.click(screen.getByRole("button", { name: "1 Year" }))
    await waitFor(() => expect(screen.getByText(/last year/)).toBeTruthy())
    expect(roadmapApi.milestones).toHaveBeenCalledTimes(2)
    expect(screen.queryByRole("button", { name: /Finished earlier/ })).toBeNull()
    expect(screen.getByText(/Spring opening/)).toBeTruthy()
  })

  it("offers Retry for a failed read, and keeps it on screen while it runs", async () => {
    let arrive: (data: PlanGraph) => void = () => {}
    vi.mocked(planGraphApi.graph)
      .mockRejectedValueOnce(new Error("offline"))
      .mockImplementationOnce(() => new Promise((resolve) => (arrive = resolve)))
    open()
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }))
    expect(screen.getByRole("button", { name: "Retrying…" })).toBeTruthy()
    expect(screen.getByRole("alert").textContent).toContain("offline")
    await act(async () => arrive(DATA))
    expect(screen.queryByRole("alert")).toBeNull()
    expect(screen.getByText(/last 90 days/)).toBeTruthy()
  })

  it("opens the Finished earlier row", async () => {
    open()
    const row = await screen.findByRole("button", { name: /Finished earlier · 1 initiative/ })
    expect(row.getAttribute("aria-expanded")).toBe("false")
    fireEvent.click(row)
    expect(screen.getByText(/New signs/)).toBeTruthy()
  })
})
