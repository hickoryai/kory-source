import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { MemoryRouter, useLocation, useNavigate } from "react-router"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { ZoomController } from "@/zoom-map/engine/controller"
import { makePose, SHORTEST_PANEL, stageHeight } from "@/zoom-map/engine/layout"
import { healthOf, itemPath, itemsOf } from "@/zoom-map/engine/model"
import { planGraphApi, type PlanGraph, type PlanTicket } from "@/lib/api/plan-graph"
import { processMapApi } from "@/lib/api/process-map"
import { registryApi, type WorkView } from "@/lib/api/registry"
import { localDate } from "@/lib/local-time"

import { MapPage } from "./map"
import { MOST_EPICS, placedShare, processesGraph } from "@/zoom-map/views/processes-model"

const NOW = 1_900_000_000
const DAY = 86_400

// A made-up bakery.
const ticket = (key: string, title: string, over: Partial<PlanTicket> = {}): PlanTicket => ({
  key, title, state: "progress", moved: NOW - DAY, age: 3, ...over,
})

const DATA: PlanGraph = {
  window: "90",
  as_of: NOW,
  tickets: [
    ticket("BK-1", "Autumn menu", { jobs: ["bakery/j1"] }),
    ticket("BK-2", "Buy rye flour", { jobs: ["bakery/j1"], parent: "BK-1", items: ["plan/rye"], pr: { url: "https://example.com/pr/1", state: "open" } }),
    ticket("BK-3", "Label the jars", { jobs: ["bakery/j1"], state: "backlog" }),
    ticket("BK-4", "Fix the oven door", { jobs: ["bakery/j2"], state: "done" }),
    ticket("BK-5", "Paint the sign", { state: "todo", age: 40 }),
  ],
  epics: [{ key: "BK-1", title: "Autumn menu", state: "progress", left_out: 0 }],
  maps: [{
    key: "bakery", name: "Example Bakery",
    processes: [{ id: "p1", title: "Baking", group: "Make", left_out: 2 }],
    jobs: [
      { id: "bakery/j1", process: "p1", activity: "Prepare dough", title: "Mix the dough", decisions: 1, left_out: 0 },
      { id: "bakery/j2", process: "p1", title: "Bake the loaves", decisions: 0, left_out: 2 },
      { id: "bakery/j3", title: "Sweep up", decisions: 0, left_out: 0 },
    ],
  }],
  roadmaps: [{
    key: "plan", name: "Plan", initiatives: [],
    items: [{ key: "plan/rye", initiative: "bread", title: "Rye loaf on sale", kind: "deliverable", state: "open", word: "On track", date: "2031-01-01", left_out: 0 }],
  }],
  decisions: { "BK-2": ["dec_example"] },
  decision_rows: {
    dec_example: {
      plain_title: "Rye comes from one mill", plain_title_written: true, author_kind: "human",
      author: "pat@example.com", authority_tier: "explicit_human", created_at: NOW - 2 * DAY,
    },
  },
  left_out: { total: 2, no_epic: 2, no_job: 0, no_item: 2 },
}

const titles = (graph: ReturnType<typeof processesGraph>, ids: string[]) => ids.map((id) => graph.nodes.get(id)!.title)

describe("grouping", () => {
  const graph = processesGraph(DATA)

  it("goes map process, job, epic, and keeps tickets with no job apart", () => {
    expect(titles(graph, graph.nodes.get("r")!.children)).toEqual(["Baking", "Other Jobs", "No Place Yet"])
    expect(titles(graph, graph.nodes.get("p:bakery/p1")!.children)).toEqual(["Mix the dough", "Bake the loaves"])
    expect(titles(graph, graph.nodes.get("j:bakery/j1")!.children)).toEqual(["Autumn menu", "No Epic"])
    const epic = graph.nodes.get("g:j:bakery/j1|BK-1")!
    expect([epic.level, epic.items]).toEqual(["epic", ["BK-1", "BK-2"]])
    expect(graph.nodes.get("u")!.items).toEqual(["BK-5"])
    expect(graph.nodes.get("u")!.loose).toBe(true)
    expect(placedShare(graph)).toEqual({ placed: 3, open: 4 })
  })

  it("fills the Why and Where bands from roadmap items and the map", () => {
    const job = graph.nodes.get("j:bakery/j1")!
    expect(job.why.chips).toEqual([{ id: "m:plan/rye", label: "▢ Rye loaf on sale · 1" }])
    expect(job.where.text).toBe("Example Bakery · Prepare dough")
    expect(graph.nodes.get("p:bakery/p1")!.where.text).toBe("Example Bakery · Make")
  })

  it("puts the small epics in one group past the limit", () => {
    const parents = Array.from({ length: MOST_EPICS + 3 }, (_, i) => `BK-${100 + i}`)
    const many = processesGraph({
      ...DATA,
      tickets: parents.map((k) => ticket(k, k, { jobs: ["bakery/j1"] })),
      epics: parents.map((k) => ({ key: k, title: k, state: "progress", left_out: 0 })),
    })
    const groups = many.nodes.get("j:bakery/j1")!.children
    expect(groups).toHaveLength(MOST_EPICS)
    expect(many.nodes.get(groups.at(-1)!)!.title).toBe("Smaller Epics, Together")
    expect(many.nodes.get(groups.at(-1)!)!.items).toHaveLength(4)
  })

  it("reads health from the items, and counts only-left-out groups as done", () => {
    const of = (id: string, asOf = NOW) => healthOf(graph.nodes.get(id)!, itemsOf(graph, graph.nodes.get(id)!), asOf)
    expect(of("j:bakery/j1")).toBe("moving")
    expect(of("j:bakery/j1", NOW + 30 * DAY)).toBe("stalled")
    expect(of("j:bakery/j2")).toBe("done")
    expect(of("j:bakery/j3")).toBe("empty")
    expect(of("u")).toBe("wait")
  })

  it("marks a date late by the viewer's day, not the UTC day", () => {
    vi.stubEnv("TZ", "America/Denver")
    // 03:00 UTC on April 20 is still April 19 in Denver.
    const asOf = Date.parse("2031-04-20T03:00:00Z") / 1000
    const graph = processesGraph(DATA)
    const node = graph.nodes.get("j:bakery/j1")!
    const of = (due: string) => healthOf({ ...node, due }, itemsOf(graph, node), asOf)
    expect(of("2031-04-19")).not.toBe("late")
    expect(of("2031-04-18")).toBe("late")
    vi.unstubAllEnvs()
  })

  it("counts an old finished epic, sent only as an epic, as older finished work", () => {
    const old = processesGraph({
      ...DATA,
      epics: [...DATA.epics, { key: "BK-90", title: "Old refit", state: "done", jobs: ["bakery/j3"], left_out: 0 }],
    })
    const job = old.nodes.get("j:bakery/j3")!
    expect([job.leftOut, job.emptyNote]).toEqual([1, "Only older finished tickets"])
    expect(healthOf(job, [], NOW)).toBe("done")
    expect(old.nodes.get("p:bakery/")!.leftOut).toBe(1)
    expect(old.nodes.get("r")!.leftOut).toBe(DATA.left_out.total + 1)
  })

  it("tells apart two rows that share a key, by their work ids, and shows the key", () => {
    const shared = processesGraph({
      ...DATA,
      tickets: [
        ticket("BK-7", "Order the flour", { id: "work_a", jobs: ["bakery/j1"] }),
        ticket("BK-7", "Order the salt", { id: "work_b", jobs: ["bakery/j1"] }),
        ticket("BK-8", "Weigh the salt", { jobs: ["bakery/j1"], parent: "work_b" }),
      ],
      epics: [{ key: "BK-7", id: "work_b", title: "Order the salt", state: "progress", left_out: 0 }],
      decisions: { work_a: ["dec_flour"], work_b: ["dec_salt"] },
    })
    expect(["work_a", "work_b"].map((k) => [shared.items.get(k)!.name, shared.items.get(k)!.decisionIds])).toEqual([
      ["BK-7", ["dec_flour"]],
      ["BK-7", ["dec_salt"]],
    ])
    expect(shared.nodes.get("g:j:bakery/j1|work_b")!.items).toEqual(["work_b", "BK-8"])
    expect(shared.nodes.get("r")!.items).toEqual(["work_a", "work_b", "BK-8"])
  })

  it("puts an epic under another epic in its own group", () => {
    const nested = processesGraph({
      ...DATA,
      tickets: [
        ticket("BK-1", "Autumn menu", { jobs: ["bakery/j1"] }),
        ticket("BK-2", "Breads", { jobs: ["bakery/j1"], parent: "BK-1" }),
        ticket("BK-3", "Rye", { jobs: ["bakery/j1"], parent: "BK-2" }),
      ],
      epics: ["BK-1", "BK-2"].map((key) => ({ key, title: key, state: "progress", left_out: 0 })),
    })
    expect(nested.nodes.get("g:j:bakery/j1|BK-2")!.items).toEqual(["BK-2", "BK-3"])
    expect(nested.nodes.get("g:j:bakery/j1|BK-1")!.items).toEqual(["BK-1"])
  })

  it("keeps older finished work in Other Jobs, as a floor when jobs can share it", () => {
    const [map] = DATA.maps
    const stray = (...counts: number[]) =>
      processesGraph({
        ...DATA,
        maps: [{ ...map!, jobs: [...map!.jobs, ...counts.map((left_out, i) => ({ id: `bakery/s${i}`, title: `Stray ${i}`, decisions: 0, left_out }))] }],
      }).nodes.get("p:bakery/")!
    expect([stray(2).leftOut, stray(2).leftOutAtLeast]).toEqual([2, false])
    expect([stray(2, 3).leftOut, stray(2, 3).leftOutAtLeast]).toEqual([3, true])
  })

  it("draws every short chip that fits, and no age color for an unknown age", () => {
    const g = processesGraph({ ...DATA, tickets: [ticket("BK-9", "Sweep", { state: "done", age: undefined })], decisions: { "BK-9": ["dec_example"] } })
    const pose = makePose(g, "u", 1200, 640, false, (s, size) => s.length * size * 0.55)
    expect(pose.chips.filter((c) => c.band === "how").map((c) => c.label)).toEqual(["✓ 1", "1 decision"])
    expect(makePose(g, "r", 1200, 640, false, (s, size) => s.length * size * 0.55).boxes[0]!.age).toBe(-1)
  })

  it("links only absolute HTTP and HTTPS pull request addresses", () => {
    const linked = (url: string) =>
      processesGraph({ ...DATA, tickets: [ticket("BK-9", "Sweep", { pr: { url, state: "open" } })] }).items.get("BK-9")!.prUrl
    expect(linked("https://example.com/pr/1")).toBe("https://example.com/pr/1")
    expect(linked("http://example.com/pr/1")).toBe("http://example.com/pr/1")
    expect(linked("HTTPS://example.com/pr/1")).toBe("https://example.com/pr/1")
    for (const url of ["https:example.com/pr/1", "https:///example.com/pr/1", "http:\\\\example.com", "https://example.com\\pr/1", "https://exa\tmple.com/pr/1", "https://example.com/pr/1\n"]) expect(linked(url)).toBeUndefined()
    for (const url of ["mailto:baker@example.com", "javascript:alert(1)", "/pr/1", "//example.com/pr/1", "example.com/pr/1", ""])
      expect(linked(url)).toBeUndefined()
  })

  it("keeps the +N chip clear of the other chips", () => {
    const g = processesGraph({ ...DATA, decisions: { "BK-2": ["dec_example"] } })
    // Labels as wide as the panel, so the first row runs under where "+N" goes.
    const { chips } = makePose(g, "g:j:bakery/j1|BK-1", 600, 640, false, () => 10_000)
    const how = chips.filter((c) => c.band === "how")
    const more = how.find((c) => c.all)!
    const others = how.filter((c) => c !== more)
    expect(new Set(others.map((c) => c.y)).size).toBe(2)
    for (const c of others)
      expect(c.x + c.w <= more.x || more.x + more.w <= c.x || c.y + c.h <= more.y || more.y + more.h <= c.y).toBe(true)
  })

  it("counts a decision tied to two tickets once", () => {
    const tied = processesGraph({ ...DATA, decisions: { "BK-1": ["dec_example"], "BK-2": ["dec_example"] } })
    const pose = makePose(tied, "j:bakery/j1", 1200, 640, false, (s, size) => s.length * size * 0.55)
    expect(pose.panels[0]!.items).toHaveLength(2)
    expect(pose.panels[0]!.bands.how.chips!.map((c) => c.label)).toContain("1 decision")
  })

  it("draws every ticket as a box on every group level", () => {
    const measure = (s: string, size: number) => s.length * size * 0.55
    for (const [w, h, phone] of [[1200, 640, false], [374, 620, true]] as const) {
      const pose = makePose(graph, "r", w, h, phone, measure)
      expect(pose.panels.map((p) => p.node.title)).toEqual(["Baking", "Other Jobs", "No Place Yet"])
      expect(pose.boxes.map((b) => b.item.key).sort()).toEqual(["BK-1", "BK-2", "BK-3", "BK-4", "BK-5"])
      for (const b of pose.boxes) expect(b.x >= 0 && b.x + b.w <= w + 1 && b.y >= 0 && b.y + b.h <= h + 1).toBe(true)
    }
    expect(itemPath(graph, "BK-2", ["r"])).toEqual(["r", "p:bakery/p1", "j:bakery/j1", "g:j:bakery/j1|BK-1", "t:BK-2"])
  })
})

describe("older finished work with no place", () => {
  const placed = { ...DATA, tickets: DATA.tickets.filter((t) => t.key !== "BK-5") }

  it("says so in the empty group, and only then", () => {
    expect(processesGraph(placed).nodes.get("u")!.emptyNote).toBe("Every ticket has a job")
    const old = processesGraph({ ...placed, epics: [...DATA.epics, { key: "BK-9", title: "Old menu", state: "done", left_out: 0 }] })
    expect([old.nodes.get("u")!.leftOut, old.nodes.get("u")!.emptyNote]).toEqual([1, "Only older finished tickets"])
  })
})

describe("a level with very many groups", () => {
  const processes = Array.from({ length: 150 }, (_, i) => ({ id: `p${i}`, title: `Process ${i}`, left_out: 0 }))
  const graph = processesGraph({ ...DATA, maps: [{ ...DATA.maps[0]!, processes: [...DATA.maps[0]!.processes, ...processes.slice(2)] }] })
  const measure = (s: string, size: number) => s.length * size * 0.55

  it.each([[358, true], [1100, false]] as const)("grows the stage at %i px so no panel is crushed", (width, phone) => {
    const height = stageHeight(graph, "r", width, 700, phone)
    expect(height).toBeGreaterThan(700)
    const pose = makePose(graph, "r", width, height, phone, measure)
    for (const p of pose.panels) expect(p.h).toBeGreaterThanOrEqual(SHORTEST_PANEL)
  })

  it("draws the chips and their anchors on a panel of the shortest height", () => {
    const crowded = { ...DATA, maps: [{ ...DATA.maps[0]!, processes: [...DATA.maps[0]!.processes, ...processes.slice(2)] }] }
    for (const [width, phone] of [[358, true], [1100, false]] as const) {
      const g = processesGraph(crowded)
      const pose = makePose(g, "r", width, stageHeight(g, "r", width, 700, phone), phone, measure)
      const baking = pose.panels.find((p) => p.node.title === "Baking")!
      const bands = new Set(pose.chips.filter((c) => c.panel === baking.id).map((c) => c.band))
      expect([...bands].sort()).toEqual(["how", "why"])
      expect(pose.anchors.has("m:plan/rye")).toBe(true)
      for (const c of pose.chips) {
        const band = pose.by.get(c.panel)!.bands[c.band as "why" | "where" | "how"]
        expect(c.y).toBeGreaterThanOrEqual(band.y)
        expect(c.y + c.h).toBeLessThanOrEqual(band.y + band.h + 0.01)
      }
    }
  })

  it("gives up no room for +N when every chip fits", () => {
    const g = processesGraph({ ...DATA, tickets: [ticket("BK-9", "Sweep", { state: "done" })], decisions: { "BK-9": ["dec_example"] } })
    const how = (width: number, height: number) => {
      const pose = makePose(g, "u", width, height, false, () => 10)
      const chips = pose.chips.filter((c) => c.band === "how")
      return { chips, panel: pose.panels[0]!, band: pose.panels[0]!.bands.how }
    }
    // The shortest stage that draws them has one line, and 60 px of width just holds both.
    let height = 40
    while (!how(1200, height).chips.length) height++
    const { panel, band } = how(1200, height)
    expect(band.h).toBeLessThan(30)
    expect(how(1200 - (panel.w - 60), height).chips.map((c) => c.w)).toEqual([20, 20])
  })

  it("never draws bands past a panel that is still too short", () => {
    for (const p of makePose(graph, "r", 358, 500, true, measure).panels)
      expect(p.B.hd + p.B.why + p.B.what + p.B.where + p.B.how).toBeLessThanOrEqual(Math.max(p.h, 0) + 0.01)
  })
})

const WORK = {
  work: {
    id: "w2", title: "Buy rye flour", body: "Order two sacks of rye.", description_field: "body",
    source_system: "linear", source_url: "https://linear.app/example/issue/BK-2",
  },
  decisions: [{ id: "dec_example", title: "Buy rye from one mill" }],
} as unknown as WorkView

async function mount(url = "/map?show=zoom", data = DATA) {
  vi.spyOn(planGraphApi, "graph").mockResolvedValue(data)
  vi.spyOn(registryApi, "work").mockResolvedValue(WORK)
  const view = render(<MemoryRouter initialEntries={[url]}><MapPage /></MemoryRouter>)
  await screen.findByRole("application")
  return view
}

const trail = () => within(screen.getByRole("navigation", { name: "Zoom path" })).getAllByRole("button").map((b) => b.textContent)
const press = (key: string) => act(() => { fireEvent.keyDown(screen.getByRole("application"), { key }) })

describe("the Processes view", () => {
  beforeEach(() => {
    // Reduced motion, so every move lands at once; jsdom draws no canvas.
    vi.stubGlobal("matchMedia", (q: string) => ({ matches: q.includes("reduce"), addEventListener() {}, removeEventListener() {} }))
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null)
  })
  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  it("is not what a bare page address opens: that stays the Map", async () => {
    vi.spyOn(processMapApi, "list").mockResolvedValue([])
    const graph = vi.spyOn(planGraphApi, "graph")
    render(<MemoryRouter initialEntries={["/map"]}><MapPage /></MemoryRouter>)
    expect(await screen.findByText("No map imported yet")).toBeTruthy()
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Map")
    expect(screen.getByRole("button", { name: "Map" }).getAttribute("aria-pressed")).toBe("true")
    expect(screen.queryByRole("application")).toBeNull()
    expect(graph).not.toHaveBeenCalled()
  })

  it("opens from show=zoom, and the switch keeps the view in the address", async () => {
    vi.spyOn(processMapApi, "list").mockResolvedValue([])
    const Address = () => <output data-testid="address">{useLocation().search}</output>
    vi.spyOn(planGraphApi, "graph").mockResolvedValue(DATA)
    render(<MemoryRouter initialEntries={["/map?show=zoom"]}><MapPage /><Address /></MemoryRouter>)
    expect(await screen.findByRole("application")).toBeTruthy()
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Processes")
    expect(document.title).toBe("Processes · Kory Source")
    fireEvent.click(screen.getByRole("button", { name: "Map" }))
    expect(await screen.findByText("No map imported yet")).toBeTruthy()
    expect(screen.getByTestId("address").textContent).toBe("")
    fireEvent.click(screen.getByRole("button", { name: "Zoom" }))
    expect(await screen.findByRole("application")).toBeTruthy()
    expect(screen.getByTestId("address").textContent).toBe("?show=zoom")
  })

  it("zooms through every level to a ticket with the keyboard, and back out", async () => {
    await mount()
    expect(trail()).toEqual(["ViewProcesses"])
    await press("ArrowRight")
    expect(screen.getByRole("status").textContent).toContain("Baking")
    await press("Enter")
    expect(trail()).toEqual(["ViewProcesses", "ProcessBaking"])
    await press("ArrowRight")
    await press("Enter")
    expect(trail().at(-1)).toBe("JobMix the dough")
    await press("ArrowRight")
    await press("Enter")
    expect(trail().at(-1)).toBe("EpicAutumn menu")
    // At the last group the arrows walk the tickets.
    await press("ArrowRight")
    await press("ArrowRight")
    await press("Enter")
    expect(trail().at(-1)).toBe("TicketBK-1 · Autumn menu")
    expect(await screen.findByText("Order two sacks of rye.")).toBeTruthy()
    expect((screen.getByRole("button", { name: "Zoom In" }) as HTMLButtonElement).disabled).toBe(true)
    await press("Escape")
    expect(trail().at(-1)).toBe("EpicAutumn menu")
    await press("-")
    expect(trail().at(-1)).toBe("JobMix the dough")
    await press("+")
    expect(trail()).toHaveLength(4)
  })

  it("clears a pick on Escape before it goes out", async () => {
    await mount()
    await press("+")
    await press("ArrowDown")
    expect(screen.getByRole("button", { name: "Clear" })).toBeTruthy()
    await press("Escape")
    expect(screen.queryByRole("button", { name: "Clear" })).toBeNull()
    expect(trail()).toHaveLength(2)
    await press("Escape")
    expect(trail()).toHaveLength(1)
  })

  it("travels from a ticket page inside the canvas", async () => {
    await mount()
    await press("ArrowRight")
    for (let i = 0; i < 3; i++) await press("Enter")
    await press("ArrowRight")
    await press("Enter")
    // Keys are newest first within a state, so the first box of the epic is BK-2.
    expect(trail().at(-1)).toBe("TicketBK-2 · Buy rye flour")
    expect(await screen.findByText("Buy rye from one mill")).toBeTruthy()
    expect(screen.getByRole("link", { name: "Open In Work" }).getAttribute("href")).toBe("/work/bk-2")
    fireEvent.click(screen.getByRole("button", { name: "Mix the dough" }))
    expect(trail().at(-1)).toBe("JobMix the dough")
  })

  it("lists a band's chips and opens a list from there", async () => {
    // A canvas too narrow for the chips folds them into one "+N" chip.
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(130)
    await mount()
    await press("+")
    await press("+")
    await press("+")
    const canvas = screen.getByRole("application")
    const pose = makePose(processesGraph(DATA), "g:j:bakery/j1|BK-1", 130, Number.parseInt(canvas.style.height), true, (s, size) => s.length * size * 0.55)
    const more = pose.chips.find((c) => c.all && c.band === "how")!
    const tap = { pointerId: 1, pointerType: "mouse", clientX: more.x + 2, clientY: more.y + 2 }
    fireEvent.pointerDown(canvas, tap)
    fireEvent.pointerUp(canvas, tap)
    fireEvent.click(await screen.findByRole("button", { name: "1 decision" }))
    const link = screen.getByRole("link", { name: "Rye comes from one mill" })
    expect(link.getAttribute("href")).toBe("/decisions/dec_example")
    const row = link.closest("li")!.textContent
    expect(row).toContain(`pat@example.com · ${localDate(NOW - 2 * DAY)}`)
    expect(row).toContain("On BK-2 · Buy rye flour")
  })

  it("drops the pick when a wheel zooms to another level", async () => {
    // With motion on: a wheel then scrubs between levels and settles.
    vi.stubGlobal("matchMedia", () => ({ matches: false, addEventListener() {}, removeEventListener() {} }))
    await mount()
    await press("ArrowRight")
    act(() => { fireEvent.wheel(screen.getByRole("application"), { deltaY: -160, clientX: 100, clientY: 40 }) })
    await waitFor(() => expect((screen.getByRole("button", { name: "Zoom Out" }) as HTMLButtonElement).disabled).toBe(false))
    await act(() => new Promise((done) => setTimeout(done, 600)))
    expect(trail()).toEqual(["ViewProcesses", "ProcessBaking"])
    expect(screen.queryByRole("button", { name: "Clear" })).toBeNull()
  })

  it("keeps the pick when a reader leaves a ticket page", async () => {
    await mount()
    await press("ArrowRight")
    for (let i = 0; i < 3; i++) await press("Enter")
    await press("ArrowRight")
    await press("ArrowRight")
    await press("Enter")
    await press("Escape")
    expect(screen.getByRole("status").textContent).toContain("BK-1 · Autumn menu")
  })

  /** Picks the second ticket of the epic, BK-1. */
  const pickSecond = async () => {
    await press("ArrowRight")
    for (let i = 0; i < 3; i++) await press("Enter")
    await press("ArrowRight")
    await press("ArrowRight")
  }

  it("drops the pick when a wheel zooms onto another ticket", async () => {
    await mount()
    await pickSecond()
    // Then motion on, with frames timed on the clock the zoom reads (jsdom's are not).
    vi.stubGlobal("matchMedia", () => ({ matches: false, addEventListener() {}, removeEventListener() {} }))
    vi.stubGlobal("requestAnimationFrame", (frame: FrameRequestCallback) => window.setTimeout(() => frame(performance.now()), 16))
    vi.stubGlobal("cancelAnimationFrame", (id: number) => window.clearTimeout(id))
    const settle = () => act(() => new Promise((done) => setTimeout(done, 900)))
    const canvas = screen.getByRole("application")
    const pose = makePose(processesGraph(DATA), "g:j:bakery/j1|BK-1", 960, Number.parseInt(canvas.style.height), false, (s, size) => s.length * size * 0.55)
    const other = pose.boxes.find((b) => b.item.key === "BK-2")!
    act(() => { fireEvent.wheel(canvas, { deltaY: -160, clientX: other.x + other.w / 2, clientY: other.y + other.h / 2 }) })
    await settle()
    expect(trail().at(-1)).toBe("TicketBK-2 · Buy rye flour")
    await press("Escape")
    await settle()
    expect(screen.queryByRole("button", { name: "Clear" })).toBeNull()
  })

  it("keeps the pick when plus opens the picked ticket", async () => {
    await mount()
    await pickSecond()
    await press("+")
    expect(trail().at(-1)).toBe("TicketBK-1 · Autumn menu")
    await press("Escape")
    expect(screen.getByRole("status").textContent).toContain("BK-1 · Autumn menu")
  })

  it("lists a decision tied to two tickets as one row", async () => {
    await mount("/map?show=zoom", { ...DATA, decisions: { "BK-1": ["dec_example"], "BK-2": ["dec_example"] } })
    fireEvent.click(screen.getByRole("button", { name: "Decisions (1)" }))
    const list = within(await screen.findByRole("dialog"))
    expect(list.getAllByRole("listitem")).toHaveLength(1)
    expect(list.getByRole("listitem").textContent).toContain("and 1 more")
  })

  // The server picks the row; ``rows`` is its answer for each decision.
  const answers = (rows: Record<string, string>, recent: PlanGraph = DATA, all: PlanGraph = { ...recent, window: "all" }) => {
    vi.spyOn(registryApi, "work").mockResolvedValue(WORK)
    return vi.spyOn(planGraphApi, "graph").mockImplementation(async (w, decision) => {
      const data = w === "all" ? all : { ...recent, window: w ?? "90" }
      return decision ? { ...data, linked: { decision, row: rows[decision] ?? "" } } : data
    })
  }
  let go: (to: string) => void = () => {}
  let at = ""
  const Probe = () => {
    at = useLocation().search
    const navigate = useNavigate()
    go = (to) => void navigate(to)
    return null
  }
  const follow = (decision: string) =>
    render(<MemoryRouter initialEntries={[`/map?show=zoom&decision=${decision}`]}><MapPage /><Probe /></MemoryRouter>)
  const at2 = "TicketBK-2 · Buy rye flour"

  it("opens at the ticket a decision's link leads to", async () => {
    const read = answers({ dec_example: "BK-2" })
    follow("dec_example")
    await waitFor(() => expect(trail().at(-1)).toBe(at2))
    expect(read).not.toHaveBeenCalledWith("all", "dec_example")
  })

  it("reads all time for a linked ticket the chosen window leaves out", async () => {
    const all: PlanGraph = { ...DATA, window: "all", tickets: [...DATA.tickets, ticket("BK-60", "Old kiln", { state: "done" })] }
    answers({ dec_old: "BK-60" }, DATA, all)
    follow("dec_old")
    await waitFor(() => expect(trail().at(-1)).toBe("TicketBK-60 · Old kiln"))
    expect(window.localStorage.getItem("kory-plan-window")).toBeNull()
  })

  it("follows a link that changes in place, and drops it when a window is picked", async () => {
    answers({ dec_example: "BK-2", dec_other: "BK-5" })
    follow("dec_example")
    await waitFor(() => expect(trail().at(-1)).toBe(at2))
    act(() => go("/map?show=zoom&decision=dec_other"))
    await waitFor(() => expect(trail().at(-1)).toBe("TicketBK-5 · Paint the sign"))
    fireEvent.click(screen.getByRole("button", { name: "1 Year" }))
    expect(at).toBe("?show=zoom")
    window.localStorage.clear()
  })

  it("opens the ticket again for a new link to it", async () => {
    answers({ dec_example: "BK-2", dec_two: "BK-2" })
    follow("dec_example")
    await waitFor(() => expect(trail().at(-1)).toBe(at2))
    await press("Escape")
    expect(trail().at(-1)).not.toBe(at2)
    act(() => go("/map?show=zoom&decision=dec_two"))
    await waitFor(() => expect(trail().at(-1)).toBe(at2))
  })

  it("says so for a ticket that is not there, and closes the one open before", async () => {
    window.localStorage.setItem("kory-plan-window", "all")
    answers({ dec_example: "BK-2" })
    follow("dec_example")
    await waitFor(() => expect(trail().at(-1)).toBe(at2))
    act(() => go("/map?show=zoom&decision=dec_gone"))
    expect(await screen.findByText("That decision's ticket is not in this view.")).toBeTruthy()
    await waitFor(() => expect(trail()).toEqual(["ViewProcesses"]))
    window.localStorage.clear()
  })

  it("starts a later visit to a widened link in the chosen window again", async () => {
    const all: PlanGraph = { ...DATA, window: "all", tickets: [...DATA.tickets, ticket("BK-60", "Old kiln", { state: "done" })] }
    const read = answers({ dec_old: "BK-60", dec_example: "BK-2" }, DATA, all)
    follow("dec_old")
    await waitFor(() => expect(trail().at(-1)).toBe("TicketBK-60 · Old kiln"))
    act(() => go("/map?show=zoom&decision=dec_example"))
    await waitFor(() => expect(trail().at(-1)).toBe(at2))
    read.mockClear()
    act(() => go("/map?show=zoom&decision=dec_old"))
    await waitFor(() => expect(trail().at(-1)).toBe("TicketBK-60 · Old kiln"))
    expect(read.mock.calls[0]).toEqual(["90", "dec_old"])
  })

  it("leaves the open ticket at once, in the chosen window, for a link that has no ticket", async () => {
    const read = answers({ dec_example: "BK-2" })
    follow("dec_example")
    await waitFor(() => expect(trail().at(-1)).toBe(at2))
    act(() => go("/map?show=zoom&decision=dec_gone"))
    expect(await screen.findByText("That decision's ticket is not in this view.")).toBeTruthy()
    await waitFor(() => expect(trail()).toEqual(["ViewProcesses"]))
    expect(read).not.toHaveBeenCalledWith("all", "dec_gone")
  })

  it("does not carry one link's load failure over to another link", async () => {
    vi.spyOn(planGraphApi, "graph").mockImplementation((_, decision) =>
      decision === "dec_example" ? Promise.reject(new Error("offline")) : new Promise(() => {}),
    )
    follow("dec_example")
    fireEvent.click(await screen.findByRole("button", { name: /retry/i }))
    expect(screen.getByText(/offline/)).toBeTruthy()
    act(() => go("/map?show=zoom&decision=dec_other"))
    await waitFor(() => expect(screen.queryByText(/offline/)).toBeNull())
  })

  it("scrolls a pick into view", async () => {
    const scrolled = vi.fn()
    Element.prototype.scrollIntoView = scrolled
    await mount()
    await press("End")
    expect(scrolled).toHaveBeenCalledWith({ block: "nearest", inline: "nearest" })
    delete (Element.prototype as Partial<Element>).scrollIntoView
  })

  it("returns focus to the opener on Escape, not after a click elsewhere", async () => {
    await mount()
    await press("ArrowRight")
    const opener = screen.getByRole("button", { name: "Decisions (1)" })
    const elsewhere = screen.getByRole("button", { name: "Map" })
    opener.focus()
    fireEvent.click(opener)
    fireEvent.keyDown(await screen.findByRole("dialog"), { key: "Escape" })
    await waitFor(() => expect(document.activeElement).toBe(opener))
    fireEvent.click(opener)
    await screen.findByRole("dialog")
    // The list starts to watch for outside presses a tick after it opens.
    await act(() => new Promise((done) => setTimeout(done, 10)))
    elsewhere.focus()
    fireEvent.pointerDown(elsewhere)
    fireEvent.click(elsewhere)
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
    await act(() => new Promise((done) => setTimeout(done, 10)))
    expect(document.activeElement).not.toBe(opener)
  })

  it("moves by row, page and to either end", async () => {
    await mount()
    const spoken = () => screen.getByRole("status").textContent
    await press("End")
    expect(spoken()).toContain("No Place Yet")
    await press("Home")
    expect(spoken()).toContain("Baking")
    await press("PageDown")
    expect(spoken()).toContain("No Place Yet")
    await press("PageUp")
    expect(spoken()).toContain("Baking")
  })

  it("gives the picked group's lists real buttons, and returns focus to them", async () => {
    await mount()
    await press("ArrowRight")
    const lists = screen.getByRole("group", { name: "Lists for Baking" })
    expect(within(lists).getAllByRole("button").map((b) => b.textContent)).toEqual(["Why (1)", "Pull Requests (1)", "Decisions (1)"])
    const why = within(lists).getByRole("button", { name: "Why (1)" })
    why.focus()
    fireEvent.click(why)
    fireEvent.click(await screen.findByRole("button", { name: "▢ Rye loaf on sale · 1" }))
    expect(screen.getByRole("button", { name: "BK-2 · Buy rye flour" })).toBeTruthy()
  })

  it("links the ticket to its source and keeps focus on the canvas as it travels", async () => {
    await mount()
    await press("ArrowRight")
    for (let i = 0; i < 3; i++) await press("Enter")
    await press("ArrowRight")
    await press("Enter")
    const linear = await screen.findByRole("link", { name: /Open In Linear/ })
    expect(linear.getAttribute("href")).toBe("https://linear.app/example/issue/BK-2")
    const canvas = screen.getByRole("application")
    linear.focus()
    act(() => { fireEvent.wheel(linear, { deltaY: 160 }) })
    expect(trail().at(-1)).toContain("Ticket")
    act(() => { fireEvent.wheel(linear, { deltaY: 160, ctrlKey: true }) })
    expect(trail().at(-1)).toBe("EpicAutumn menu")
    await press("ArrowRight")
    await press("Enter")
    const job = await screen.findByRole("button", { name: "Mix the dough" })
    job.focus()
    fireEvent.click(job)
    expect(document.activeElement).toBe(canvas)
  })

  it("keeps the picked ticket when landing on its page resizes the stage", async () => {
    const width = vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(900)
    width.mockReturnValue(600)
    await mount()
    await pickSecond()
    // The new width is read on arrival, as a grown or phone stage is laid out again.
    width.mockReturnValue(500)
    await press("Enter")
    expect(trail().at(-1)).toBe("TicketBK-1 · Autumn menu")
    await press("Escape")
    expect(screen.getByRole("status").textContent).toContain("BK-1 · Autumn menu")
    await press("Enter")
    expect(trail().at(-1)).toBe("TicketBK-1 · Autumn menu")
  })

  it("keeps the bitmap of a very tall stage within what a browser draws", async () => {
    vi.stubGlobal("devicePixelRatio", 2)
    const processes = Array.from({ length: 300 }, (_, i) => ({ id: `q${i}`, title: `Process ${i}`, left_out: 0 }))
    await mount("/map?show=zoom", { ...DATA, maps: [{ ...DATA.maps[0]!, processes: [...DATA.maps[0]!.processes, ...processes] }] })
    const canvas = screen.getByRole("application") as HTMLCanvasElement
    expect(Number.parseInt(canvas.style.height)).toBeGreaterThan(2048)
    expect(canvas.height).toBeLessThanOrEqual(4096)
    expect(canvas.width).toBeLessThanOrEqual(4096)
    // Both sides shrink together, so the picture is not stretched.
    expect(canvas.width / canvas.height).toBeCloseTo(960 / Number.parseInt(canvas.style.height), 2)
  })

  it("moves up and down by the rows as drawn, past a short one", async () => {
    const processes = ["Icing", "Packing", "Selling"].map((title, i) => ({ id: `q${i}`, title, left_out: 0 }))
    const data = { ...DATA, maps: [{ ...DATA.maps[0]!, processes: [...DATA.maps[0]!.processes, ...processes] }] }
    await mount("/map?show=zoom", data)
    const height = Number.parseInt(screen.getByRole("application").style.height)
    const { panels } = makePose(processesGraph(data), "r", 960, height, false, (s, size) => s.length * size * 0.55)
    const main = panels.slice(0, -1)
    const first = main.filter((p) => p.y === main[0]!.y)
    const last = main.filter((p) => p.y === main.at(-1)!.y)
    expect(last.length).toBeLessThan(first.length)
    const spoken = () => screen.getByRole("status").textContent
    await press("End")
    await press("ArrowUp")
    // The row just above the full-width group, not the first one.
    expect(last.some((p) => spoken()!.startsWith(p.node.title))).toBe(true)
    await press("ArrowDown")
    expect(spoken()).toContain("No Place Yet")
  })

  it("returns focus to the list button that was clicked without taking focus", async () => {
    await mount()
    await press("ArrowRight")
    const button = screen.getByRole("button", { name: "Decisions (1)" })
    screen.getByRole("application").focus()
    fireEvent.click(button)
    fireEvent.keyDown(await screen.findByRole("dialog"), { key: "Escape" })
    await waitFor(() => expect(document.activeElement).toBe(button))
  })

  it("focuses the canvas when a pinch closes the ticket page under the focus", async () => {
    await mount()
    await pickSecond()
    await press("Enter")
    const linear = await screen.findByRole("link", { name: /Open In Linear/ })
    linear.focus()
    act(() => { fireEvent.wheel(linear, { deltaY: 160, ctrlKey: true }) })
    expect(document.activeElement).toBe(screen.getByRole("application"))
  })

  const motionOn = () => {
    vi.stubGlobal("matchMedia", () => ({ matches: false, addEventListener() {}, removeEventListener() {} }))
    vi.stubGlobal("requestAnimationFrame", (frame: FrameRequestCallback) => window.setTimeout(() => frame(performance.now()), 16))
    vi.stubGlobal("cancelAnimationFrame", (id: number) => window.clearTimeout(id))
  }
  const rest = () => act(() => new Promise((done) => setTimeout(done, 900)))

  it("keeps the picked group when Enter is pressed twice mid-zoom", async () => {
    await mount()
    motionOn()
    await press("ArrowRight")
    await press("ArrowRight")
    const picked = screen.getByRole("status").textContent!.split(".")[0]!
    await press("Enter")
    await press("Enter")
    await rest()
    expect(trail()[1]).toBe(`Process${picked}`)
  })

  it("keeps a zoom under way through a wheel with nowhere to go", async () => {
    await mount()
    motionOn()
    await press("+")
    expect(fireEvent.wheel(screen.getByRole("application"), { deltaY: 160 })).toBe(true)
    await rest()
    expect(trail()).toEqual(["ViewProcesses", "ProcessBaking"])
  })

  it("uncovers the canvas as soon as it starts to zoom out of a ticket", async () => {
    const view = await mount()
    await pickSecond()
    await press("Enter")
    motionOn()
    await press("Escape")
    expect(view.container.querySelector("[data-zoom-item]")).toBeNull()
    await rest()
    expect(trail().at(-1)).toBe("EpicAutumn menu")
  })

  it("scrolls a stage taller than the window with a plain wheel, and zooms it with ctrl", async () => {
    vi.stubGlobal("innerHeight", 300)
    await mount()
    await press("+")
    const canvas = screen.getByRole("application")
    expect(fireEvent.wheel(canvas, { deltaY: 160 })).toBe(true)
    expect(trail()).toHaveLength(2)
    act(() => { fireEvent.wheel(canvas, { deltaY: 160, ctrlKey: true }) })
    expect(trail()).toHaveLength(1)
  })

  it("leaves a zoom under way alone on a key it does not use", async () => {
    await mount()
    motionOn()
    await press("+")
    const before = trail()
    expect(fireEvent.keyDown(screen.getByRole("application"), { key: "Tab" })).toBe(true)
    expect(trail()).toEqual(before)
    await rest()
  })

  it("keeps the ticket page mounted when its own crumb is clicked", async () => {
    const view = await mount()
    await pickSecond()
    await press("Enter")
    motionOn()
    const page = view.container.querySelector("[data-zoom-item]")
    const crumbs = within(screen.getByRole("navigation", { name: "Zoom path" })).getAllByRole("button")
    act(() => { fireEvent.click(crumbs.at(-1)!) })
    expect(view.container.querySelector("[data-zoom-item]")).toBe(page)
  })

  it("zooms a grown stage that fits in the window with a plain wheel", async () => {
    vi.stubGlobal("innerHeight", 8000)
    const more = Array.from({ length: 150 }, (_, i) => ({ id: `x${i}`, title: `Process ${i}`, group: "Make", left_out: 0 }))
    await mount("/map?show=zoom", { ...DATA, maps: [{ ...DATA.maps[0]!, processes: [...DATA.maps[0]!.processes, ...more] }] })
    const canvas = screen.getByRole("application")
    expect(Number.parseInt(canvas.style.height)).toBeGreaterThan(900)
    expect(Number.parseInt(canvas.style.height)).toBeLessThan(8000)
    expect(fireEvent.wheel(canvas, { deltaY: -160, clientX: 100, clientY: 40 })).toBe(false)
  })

  it("opens a ticket by two taps on a box too small to aim at", async () => {
    const many = Array.from({ length: 1500 }, (_, i) => ticket(`BK-${100 + i}`, `Loaf ${i}`, { jobs: ["bakery/j1"] }))
    const data = { ...DATA, tickets: many, epics: [] }
    await mount("/map?show=zoom", data)
    await press("ArrowRight")
    for (let i = 0; i < 3; i++) await press("Enter")
    const canvas = screen.getByRole("application")
    const id = processesGraph(data).nodes.get("j:bakery/j1")!.children[0]!
    const pose = makePose(processesGraph(data), id, 960, Number.parseInt(canvas.style.height), false, (s, size) => s.length * size * 0.55)
    const box = pose.boxes.at(-1)!
    expect(box.w).toBeLessThan(22)
    const tap = { pointerId: 1, pointerType: "touch", clientX: box.x + box.w / 2, clientY: box.y + box.h / 2 }
    for (let i = 0; i < 2; i++) {
      fireEvent.pointerDown(canvas, tap)
      fireEvent.pointerUp(canvas, tap)
    }
    expect(trail().at(-1)).toBe(`Ticket${box.item.name} · ${box.item.title}`)
  })

  const measure = (s: string, size: number) => s.length * size * 0.55
  const canvasHeight = () => Number.parseInt(screen.getByRole("application").style.height)
  const poseOf = (focus: string, data = DATA) => makePose(processesGraph(data), focus, 960, canvasHeight(), false, measure)
  const click = (x: number, y: number, over: { pointerType?: string; button?: number } = {}) => {
    const tap = { pointerId: 1, pointerType: "mouse", clientX: x, clientY: y, ...over }
    act(() => {
      fireEvent.pointerDown(screen.getByRole("application"), tap)
      fireEvent.pointerUp(screen.getByRole("application"), tap)
    })
  }
  const EPIC = "g:j:bakery/j1|BK-1"
  const toEpic = async () => {
    await press("ArrowRight")
    for (let i = 0; i < 3; i++) await press("Enter")
  }

  it("keeps the Map's selections and filters through a switch to Zoom and back", async () => {
    vi.spyOn(processMapApi, "list").mockReturnValue(new Promise(() => {}))
    vi.spyOn(planGraphApi, "graph").mockResolvedValue(DATA)
    const Address = () => <output data-testid="address">{useLocation().search}</output>
    render(<MemoryRouter initialEntries={["/map?map=bakery&view=grid&q=dough"]}><MapPage /><Address /></MemoryRouter>)
    fireEvent.click(screen.getByRole("button", { name: "Zoom" }))
    await screen.findByRole("application")
    expect(screen.getByTestId("address").textContent).toBe("?map=bakery&view=grid&q=dough&show=zoom")
    fireEvent.click(screen.getByRole("button", { name: "Map" }))
    expect(screen.getByTestId("address").textContent).toBe("?map=bakery&view=grid&q=dough")
  })

  it("keeps the picked group through a new layout", async () => {
    const width = vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(900)
    await mount()
    await press("ArrowRight")
    await press("ArrowRight")
    width.mockReturnValue(700)
    act(() => { window.dispatchEvent(new Event("resize")) })
    expect(screen.getByRole("status").textContent).toContain("Other Jobs")
    await press("Enter")
    expect(trail().at(-1)).toBe("ProcessOther Jobs")
  })

  /** BK-2 sits in two processes, so its roadmap chip is drawn in both. */
  const twice = () => {
    const [map] = DATA.maps
    return {
      ...DATA,
      tickets: DATA.tickets.map((t) => (t.key === "BK-2" ? { ...t, jobs: ["bakery/j1", "bakery/j9"] } : t)),
      maps: [{
        ...map!,
        processes: [...map!.processes, { id: "p2", title: "Selling", group: "Make", left_out: 0 }],
        jobs: [...map!.jobs, { id: "bakery/j9", process: "p2", title: "Sell the loaves", decisions: 0, left_out: 0 }],
      }],
    }
  }

  it("zooms into the panel whose copy of a chip was picked", async () => {
    const data = twice()
    await mount("/map?show=zoom", data)
    const copies = poseOf("r", data).chips.filter((c) => c.id === "m:plan/rye")
    expect(copies).toHaveLength(2)
    const second = copies[1]!
    click(second.x + 2, second.y + 2, { pointerType: "touch" })
    await press("+")
    expect(trail().at(-1)).toBe(`Process${processesGraph(data).nodes.get(second.panel)!.title}`)
  })

  it("stays on the picked panel when new text widths move its chip", async () => {
    let wide = 6
    // A canvas that only measures, so a font that loads late can be acted out.
    const context = new Proxy({}, {
      get: (_, k) => (k === "measureText" ? (s: string) => ({ width: s.length * wide }) : () => {}),
      set: () => true,
    })
    vi.mocked(HTMLCanvasElement.prototype.getContext).mockReturnValue(context as CanvasRenderingContext2D)
    const data = twice()
    await mount("/map?show=zoom", data)
    const second = makePose(processesGraph(data), "r", 960, canvasHeight(), false, (s) => s.length * wide).chips.filter((c) => c.id === "m:plan/rye")[1]!
    click(second.x + 2, second.y + 2, { pointerType: "touch" })
    wide = 3
    await act(async () => { document.documentElement.classList.toggle("dark") })
    await press("+")
    document.documentElement.classList.remove("dark")
    expect(trail().at(-1)).toBe(`Process${processesGraph(data).nodes.get(second.panel)!.title}`)
  })

  it("draws the picked chip's links from the same copy after new text widths", async () => {
    let wide = 6
    let from: number[] = []
    let starts: number[][] = []
    // A canvas that measures and notes where each curve begins.
    const context = new Proxy({}, {
      get: (_, k) => {
        if (k === "measureText") return (s: string) => ({ width: s.length * wide })
        if (k === "clearRect") return () => { starts = [] }
        if (k === "moveTo") return (x: number, y: number) => { from = [x, y] }
        if (k === "quadraticCurveTo") return () => { starts.push(from) }
        return () => {}
      },
      set: () => true,
    })
    vi.mocked(HTMLCanvasElement.prototype.getContext).mockReturnValue(context as CanvasRenderingContext2D)
    const data = twice()
    await mount("/map?show=zoom", data)
    const copies = () => makePose(processesGraph(data), "r", 960, canvasHeight(), false, (s) => s.length * wide)
      .chips.filter((c) => c.id === "m:plan/rye").map((c) => [c.x + c.w / 2, c.y + c.h / 2])
    const frame = () => act(() => new Promise((done) => setTimeout(done, 50)))
    const [, before] = copies()
    click(before![0]!, before![1]!, { pointerType: "touch" })
    await frame()
    expect(starts).toContainEqual(before)
    wide = 3
    await act(async () => { document.documentElement.classList.toggle("dark") })
    await frame()
    document.documentElement.classList.remove("dark")
    const [first, second] = copies()
    expect(second).not.toEqual(before)
    expect(starts).toContainEqual(second)
    expect(starts).not.toContainEqual(first)
  })

  /** A controller alone, so the graph can be replaced in the middle of a wheel gesture. */
  const bare = () => {
    const stage = document.createElement("div")
    const canvas = document.createElement("canvas")
    stage.append(canvas)
    const seen = { path: [] as string[] }
    const zoom = new ZoomController(canvas, stage, processesGraph(DATA), (v) => { seen.path = v.path }, () => {})
    zoom.resize()
    const wheel = (deltaY: number, ctrlKey = false) => zoom.wheel(new WheelEvent("wheel", { deltaY, ctrlKey, clientX: 100, clientY: 40 }))
    return { zoom, seen, wheel, replace: () => zoom.setGraph(processesGraph(DATA)) }
  }

  it("drops a wheel step gathered on the graph that was replaced", async () => {
    for (const replaced of [false, true]) {
      const { zoom, seen, wheel, replace } = bare()
      wheel(-100)
      if (replaced) replace()
      await new Promise((done) => setTimeout(done, 200))
      expect(seen.path).toEqual(replaced ? ["r"] : ["r", "p:bakery/p1"])
      zoom.destroy()
    }
  })

  it("starts a new pinch after the graph is replaced", () => {
    for (const replaced of [false, true]) {
      const { zoom, wheel, replace } = bare()
      zoom.beyond = vi.fn()
      // Each half is short of leaving the page; together they pass it.
      wheel(30, true)
      if (replaced) replace()
      wheel(30, true)
      expect(zoom.beyond).toHaveBeenCalledTimes(replaced ? 0 : 1)
      zoom.destroy()
    }
  })

  it("takes no second step from a wheel gesture that goes on past a new graph", async () => {
    const { zoom, seen, wheel, replace } = bare()
    wheel(-160)
    expect(seen.path).toEqual(["r", "p:bakery/p1"])
    replace()
    // The same gesture, not yet settled.
    wheel(-160)
    expect(seen.path).toEqual(["r", "p:bakery/p1"])
    // Once it has settled, the next one steps.
    await new Promise((done) => setTimeout(done, 200))
    wheel(-160)
    expect(seen.path).toEqual(["r", "p:bakery/p1", "j:bakery/j1"])
    zoom.destroy()
  })

  it("does not leave the page on a pinch that goes on past a new graph", () => {
    const { zoom, seen, wheel, replace } = bare()
    zoom.beyond = vi.fn()
    // Begun inside a level: the gesture may reach the root but not leave from it.
    zoom.into()
    wheel(160, true)
    expect(seen.path).toEqual(["r"])
    replace()
    wheel(160, true)
    expect(zoom.beyond).not.toHaveBeenCalled()
    zoom.destroy()
  })

  it("drops a touch pinch that had stepped, and lets the next one step", () => {
    const { zoom, seen, replace } = bare()
    const touch = (pointerId: number, clientX: number) => ({ pointerId, pointerType: "touch", clientX, clientY: 40, type: "pointerup" }) as PointerEvent
    zoom.pointerDown(touch(1, 100))
    zoom.pointerDown(touch(2, 200))
    zoom.pointerMove(touch(2, 600))
    replace()
    for (const id of [1, 2]) zoom.pointerUp(touch(id, 100))
    zoom.pointerDown(touch(3, 100))
    zoom.pointerDown(touch(4, 200))
    zoom.pointerMove(touch(4, 600))
    expect(seen.path).toEqual(["r", "p:bakery/p1", "j:bakery/j1"])
    zoom.destroy()
  })

  const finger = (pointerId: number, clientX: number) => ({ pointerId, pointerType: "touch", clientX, clientY: 40, type: "pointerup" }) as PointerEvent

  it("keeps a wheel's step while a touch pinch under way is dropped", () => {
    const { zoom, seen, wheel, replace } = bare()
    zoom.pointerDown(finger(1, 100))
    zoom.pointerDown(finger(2, 200))
    wheel(-160)
    replace()
    wheel(-160)
    expect(seen.path).toEqual(["r", "p:bakery/p1"])
    zoom.destroy()
  })

  it("keeps a wheel's step past a pinch's own step and a new graph", () => {
    const { zoom, seen, wheel, replace } = bare()
    wheel(-160)
    zoom.pointerDown(finger(1, 100))
    zoom.pointerDown(finger(2, 200))
    zoom.pointerMove(finger(2, 600))
    expect(seen.path).toEqual(["r", "p:bakery/p1", "j:bakery/j1"])
    replace()
    wheel(-160)
    expect(seen.path).toEqual(["r", "p:bakery/p1", "j:bakery/j1"])
    zoom.destroy()
  })

  it("leaves what the wheel gathered to the wheel when a still pinch lifts", async () => {
    const { zoom, seen, wheel } = bare()
    zoom.pointerDown(finger(1, 100))
    zoom.pointerDown(finger(2, 200))
    // Short of a step until the wheel settles.
    wheel(-100)
    zoom.pointerUp(finger(2, 200))
    expect(seen.path).toEqual(["r"])
    await new Promise((done) => setTimeout(done, 200))
    expect(seen.path).toEqual(["r", "p:bakery/p1"])
    zoom.destroy()
  })

  it("does not leave the page on a step still pending when the other input reached the root", async () => {
    const { zoom, seen, wheel } = bare()
    zoom.beyond = vi.fn()
    zoom.into()
    // Short of a step until the wheel settles.
    wheel(100)
    zoom.pointerDown(finger(1, 100))
    zoom.pointerDown(finger(2, 600))
    zoom.pointerMove(finger(2, 200))
    expect(seen.path).toEqual(["r"])
    await new Promise((done) => setTimeout(done, 200))
    expect(zoom.beyond).not.toHaveBeenCalled()
    zoom.destroy()
  })

  it("starts no pinch with a finger held from before the new graph", () => {
    const { zoom, seen, replace } = bare()
    zoom.pointerDown(finger(1, 100))
    zoom.pointerDown(finger(2, 200))
    replace()
    zoom.pointerUp(finger(2, 200))
    zoom.pointerDown(finger(3, 200))
    zoom.pointerMove(finger(3, 600))
    expect(seen.path).toEqual(["r"])
    for (const id of [1, 3]) zoom.pointerUp(finger(id, 100))
    zoom.pointerDown(finger(4, 100))
    zoom.pointerDown(finger(5, 200))
    zoom.pointerMove(finger(5, 600))
    expect(seen.path).toEqual(["r", "p:bakery/p1"])
    zoom.destroy()
  })

  it("keeps a pinch out from the root rooted past a new graph", () => {
    const { zoom, wheel, replace } = bare()
    zoom.beyond = vi.fn()
    wheel(30, true)
    replace()
    // Only what is gathered after the new graph counts.
    wheel(30, true)
    expect(zoom.beyond).not.toHaveBeenCalled()
    wheel(30, true)
    expect(zoom.beyond).toHaveBeenCalledTimes(1)
    zoom.destroy()
  })

  it("drops a touch pinch under way when the graph is replaced", () => {
    for (const replaced of [false, true]) {
      const { zoom, seen, replace } = bare()
      const touch = (pointerId: number, clientX: number) => ({ pointerId, pointerType: "touch", clientX, clientY: 40 }) as PointerEvent
      zoom.pointerDown(touch(1, 100))
      zoom.pointerDown(touch(2, 200))
      if (replaced) replace()
      zoom.pointerMove(touch(2, 600))
      expect(seen.path).toEqual(replaced ? ["r"] : ["r", "p:bakery/p1"])
      // A new pair of fingers starts from the new graph.
      for (const id of [1, 2]) zoom.pointerUp({ ...touch(id, 100), type: "pointerup" })
      zoom.pointerDown(touch(3, 100))
      zoom.pointerDown(touch(4, 200))
      zoom.pointerMove(touch(4, 600))
      // Without a new graph the first pinch stepped, so this one goes a level further.
      expect(seen.path).toEqual(replaced ? ["r", "p:bakery/p1"] : ["r", "p:bakery/p1", "j:bakery/j1"])
      zoom.destroy()
    }
  })

  it("opens the panel of the picked chip after the canvas changes width", async () => {
    const width = vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(900)
    const data = twice()
    await mount("/map?show=zoom", data)
    const copies = makePose(processesGraph(data), "r", 900, canvasHeight(), false, measure).chips.filter((c) => c.id === "m:plan/rye")
    expect(copies).toHaveLength(2)
    const second = copies[1]!
    click(second.x + second.w / 2, second.y + second.h / 2, { pointerType: "touch" })
    width.mockReturnValue(700)
    act(() => { window.dispatchEvent(new Event("resize")) })
    expect(screen.getByRole("button", { name: "Clear" })).toBeTruthy()
    await press("+")
    expect(trail().at(-1)).toBe(`Process${processesGraph(data).nodes.get(second.panel)!.title}`)
  })

  it("keeps a picked chip that a narrower layout folds into +N", async () => {
    const width = vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(900)
    // Two roadmap items on BK-2, so each panel's Why band has a chip to fold.
    const base = twice()
    const [plan] = DATA.roadmaps
    const data = {
      ...base,
      tickets: base.tickets.map((t) => (t.key === "BK-2" ? { ...t, items: ["plan/rye", "plan/oats"] } : t)),
      roadmaps: [{ ...plan!, items: [...plan!.items, { ...plan!.items[0]!, key: "plan/oats", title: "Oat loaf on sale" }] }],
    }
    await mount("/map?show=zoom", data)
    const at = (w: number) => makePose(processesGraph(data), "r", w, canvasHeight(), false, measure)
    const drawn = at(900).chips.filter((c) => c.band === "why" && !c.all)
    // The last chip of the second panel.
    const second = drawn.filter((c) => c.panel === drawn.at(-1)!.panel).at(-1)!
    expect(second.panel).not.toBe(drawn[0]!.panel)
    click(second.x + second.w / 2, second.y + second.h / 2, { pointerType: "touch" })
    // The widest canvas on which that panel's copy is no longer drawn.
    let narrow = 900
    while (at(narrow).chips.some((c) => c.id === second.id && c.panel === second.panel)) narrow -= 5
    expect(at(narrow).chips.some((c) => c.panel === second.panel && c.all?.some((o) => o.id === second.id))).toBe(true)
    width.mockReturnValue(narrow)
    act(() => { window.dispatchEvent(new Event("resize")) })
    expect(screen.getByRole("button", { name: "Clear" })).toBeTruthy()
    await press("+")
    expect(trail().at(-1)).toBe(`Process${processesGraph(data).nodes.get(second.panel)!.title}`)
  })

  it("leaves the level alone on a click of the state tally", async () => {
    await mount()
    for (const open of [async () => {}, toEpic]) {
      await open()
      const before = trail()
      const tally = poseOf(before.length === 1 ? "r" : EPIC).chips.find((c) => c.id.startsWith("#states:"))!
      click(tally.x + 2, tally.y + 2)
      expect(trail()).toEqual(before)
    }
  })

  it("opens no ticket from a click on the open group's title", async () => {
    await mount()
    await toEpic()
    const pose = poseOf(EPIC)
    const panel = pose.panels[0]!
    click(panel.x + 4, panel.y + 2)
    expect(trail().at(-1)).toBe("EpicAutumn menu")
    expect(screen.queryByRole("button", { name: "Open" })).toBeNull()
    expect(screen.getByRole("status").textContent).not.toContain("Press Enter")
    const box = pose.boxes[0]!
    click(box.x + box.w / 2, box.y + box.h / 2)
    expect(trail().at(-1)).toBe(`Ticket${box.item.name} · ${box.item.title}`)
  })

  it("picks and opens with the primary mouse button only", async () => {
    await mount()
    const panel = poseOf("r").panels[0]!
    for (const button of [1, 2]) click(panel.x + 4, panel.y + 2, { button })
    expect(trail()).toHaveLength(1)
    expect(screen.queryByRole("button", { name: "Clear" })).toBeNull()
    click(panel.x + 4, panel.y + 2, { button: 0 })
    expect(trail()).toHaveLength(2)
  })

  it("hands focus to the canvas when Open removes itself", async () => {
    await mount()
    await press("ArrowRight")
    const open = screen.getByRole("button", { name: "Open" })
    open.focus()
    fireEvent.click(open)
    expect(trail()).toHaveLength(2)
    expect(document.activeElement).toBe(screen.getByRole("application"))
  })

  it("moves a level on one wheel notch under reduced motion", async () => {
    await mount()
    const wheel = async (deltaY: number) => {
      act(() => { fireEvent.wheel(screen.getByRole("application"), { deltaY, clientX: 100, clientY: 40 }) })
      await act(() => new Promise((done) => setTimeout(done, 200)))
    }
    await wheel(-100)
    expect(trail()).toEqual(["ViewProcesses", "ProcessBaking"])
    await wheel(100)
    expect(trail()).toHaveLength(1)
    // One step for one gesture, however much of it is left over.
    act(() => { fireEvent.wheel(screen.getByRole("application"), { deltaY: -160, clientX: 100, clientY: 40 }) })
    await wheel(-60)
    expect(trail()).toHaveLength(2)
  })

  it("takes one level from one long gesture under reduced motion", async () => {
    await mount()
    const wheel = () => act(() => { fireEvent.wheel(screen.getByRole("application"), { deltaY: -160, clientX: 100, clientY: 40 }) })
    const pause = () => act(() => new Promise((done) => setTimeout(done, 200)))
    wheel()
    wheel()
    wheel()
    await pause()
    expect(trail()).toHaveLength(2)
    wheel()
    await pause()
    expect(trail()).toHaveLength(3)
  })

  it("settles a wheel that counts in lines where one that counts in pixels does", async () => {
    await mount()
    motionOn()
    act(() => { fireEvent.wheel(screen.getByRole("application"), { deltaY: -3, deltaMode: 1, clientX: 100, clientY: 40 }) })
    await rest()
    expect(trail()).toEqual(["ViewProcesses", "ProcessBaking"])
  })

  it("comes to rest on the level after a very small pinch", async () => {
    vi.stubGlobal("innerHeight", 300)
    await mount()
    await press("+")
    motionOn()
    const canvas = screen.getByRole("application")
    act(() => { fireEvent.wheel(canvas, { deltaY: -0.05, ctrlKey: true, clientX: 100, clientY: 40 }) })
    await rest()
    // At rest a stage taller than the window scrolls with a plain wheel.
    expect(fireEvent.wheel(canvas, { deltaY: 160 })).toBe(true)
    expect(trail()).toHaveLength(2)
  })

  const stageWidth = (px: number) => vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(px)
  const resized = () => act(() => { fireEvent(window, new Event("resize")) })

  it("picks its layout from its own width, not the window's", async () => {
    vi.stubGlobal("innerHeight", 768)
    vi.stubGlobal("innerWidth", 1440)
    const width = stageWidth(390)
    await mount()
    // A narrow panel in a wide window takes the phone height.
    expect(canvasHeight()).toBe(460)
    // Just past the line it stays put, so a scrollbar cannot flip it back and forth.
    width.mockReturnValue(670)
    resized()
    expect(canvasHeight()).toBe(460)
    vi.stubGlobal("innerWidth", 600)
    width.mockReturnValue(900)
    resized()
    // A wide stage in a narrow window takes the desktop height.
    expect(canvasHeight()).toBe(638)
  })

  it("keeps the header to one row of path at 320 px, with every level still in it", async () => {
    stageWidth(320)
    const view = await mount()
    await press("+")
    await press("+")
    const path = screen.getByRole("navigation", { name: "Zoom path" })
    expect(view.container.querySelector("[data-zoom-narrow]")).toBeTruthy()
    expect(path.className).toContain("overflow-x-auto")
    expect(path.className).not.toContain("flex-wrap")
    expect(view.container.querySelector("[data-zoom-status]")!.className).toContain("whitespace-nowrap")
    expect(within(path).getAllByRole("button")).toHaveLength(3)
    fireEvent.click(within(path).getAllByRole("button")[0]!)
    expect(trail()).toHaveLength(1)
  })

  it("lets the header wrap where the engine is wide", async () => {
    stageWidth(900)
    const view = await mount()
    expect(view.container.querySelector("[data-zoom-narrow]")).toBeNull()
    expect(screen.getByRole("navigation", { name: "Zoom path" }).className).toContain("flex-wrap")
  })

  it("opens the side list inside the engine, on the part of it in view", async () => {
    vi.stubGlobal("innerHeight", 600)
    const view = await mount()
    const engine = view.container.querySelector<HTMLElement>(".plan-zoom")!
    // A tall engine, scrolled so that its first 200 px are above the window.
    engine.getBoundingClientRect = () => ({ left: 0, right: 900, top: -200, bottom: 1300 }) as DOMRect
    await press("ArrowRight")
    fireEvent.click(screen.getByRole("button", { name: "Decisions (1)" }))
    const list = await screen.findByRole("dialog")
    expect(engine.contains(list)).toBe(true)
    expect(list.className).toContain("absolute")
    expect(list.className).not.toContain("fixed")
    const box = list.parentElement!
    expect([box.style.top, box.style.height]).toEqual(["200px", "600px"])
    engine.getBoundingClientRect = () => ({ left: 0, right: 900, top: -500, bottom: 1000 }) as DOMRect
    fireEvent.scroll(window)
    expect(box.style.top).toBe("500px")
  })

  it("keeps the side list on the visible part as a box around it is cut off or resized", async () => {
    const resizes: (() => void)[] = []
    vi.stubGlobal("ResizeObserver", class {
      constructor(run: () => void) { resizes.push(run) }
      observe() {}
      disconnect() {}
    })
    vi.stubGlobal("innerHeight", 600)
    const view = await mount()
    const engine = view.container.querySelector<HTMLElement>(".plan-zoom")!
    // A 900 px engine in a 450 px pane that scrolls sideways.
    const pane = engine.parentElement!
    pane.style.overflowX = pane.style.overflowY = "auto"
    let bottom = 600
    let left = 0
    // A 2 px border all round and a 15 px scrollbar on the right.
    Object.defineProperties(pane, {
      clientLeft: { get: () => 2 },
      clientTop: { get: () => 2 },
      clientWidth: { get: () => 431 },
      clientHeight: { get: () => bottom - 4 },
    })
    pane.getBoundingClientRect = () => ({ left: 0, right: 450, top: 0, bottom }) as DOMRect
    engine.getBoundingClientRect = () => ({ left, right: left + 900, top: 0, bottom: 1500 }) as DOMRect
    await press("ArrowRight")
    fireEvent.click(screen.getByRole("button", { name: "Decisions (1)" }))
    const box = (await screen.findByRole("dialog")).parentElement!
    expect([box.style.right, box.style.width, box.style.height]).toEqual(["467px", "400px", "596px"])
    left = -450
    fireEvent.scroll(pane)
    expect(box.style.right).toBe("17px")
    // The pane shrinks while the window stays as it was.
    bottom = 300
    act(() => resizes.forEach((run) => run()))
    expect(box.style.height).toBe("296px")
  })

  it("keeps where the path was scrolled to until the path changes", async () => {
    const width = stageWidth(320)
    await mount()
    await press("+")
    const path = screen.getByRole("navigation", { name: "Zoom path" })
    Object.defineProperty(path, "scrollWidth", { configurable: true, value: 700 })
    Object.defineProperty(path, "scrollLeft", { configurable: true, writable: true, value: 0 })
    width.mockReturnValue(340)
    resized()
    expect(path.scrollLeft).toBe(0)
    await press("+")
    expect(path.scrollLeft).toBe(700)
  })

  it("lets the keyboard reach a narrow status row without zooming", async () => {
    stageWidth(320)
    await mount()
    await press("+")
    const status = screen.getByRole("group", { name: "Status and ticket counts" })
    expect(status.tabIndex).toBe(0)
    // The arrow is left to the browser, which scrolls the row.
    expect(fireEvent.keyDown(status, { key: "ArrowRight" })).toBe(true)
    expect(trail()).toHaveLength(2)
  })

  it("keeps its layout through a time out of sight", async () => {
    vi.stubGlobal("innerHeight", 768)
    const width = stageWidth(650)
    await mount()
    for (const px of [670, 0, 670]) {
      width.mockReturnValue(px)
      resized()
      expect(canvasHeight()).toBe(460)
    }
    width.mockReturnValue(680)
    resized()
    expect(canvasHeight()).toBe(638)
  })

  it("keeps a desktop height through a time out of sight", async () => {
    vi.stubGlobal("innerHeight", 900)
    const width = stageWidth(900)
    // A hidden element's box is all zeros.
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      return { left: 0, right: 0, bottom: 0, top: this.clientWidth ? 100 : 0 } as DOMRect
    })
    await mount()
    for (const px of [900, 0, 900]) {
      width.mockReturnValue(px)
      resized()
      expect(canvasHeight()).toBe(670)
    }
  })

  it("hands the status row's focus to the canvas when the row goes empty", async () => {
    stageWidth(320)
    await mount()
    await pickSecond()
    const status = screen.getByRole("group", { name: "Status and ticket counts" })
    status.focus()
    // A key the row leaves to the engine takes it to the ticket.
    fireEvent.keyDown(status, { key: "+" })
    await waitFor(() => expect(screen.queryByRole("group", { name: "Status and ticket counts" })).toBeNull())
    expect(trail().at(-1)).toContain("Ticket")
    expect(document.activeElement).toBe(screen.getByRole("application"))
  })

  it("says so when there is no map", async () => {
    vi.spyOn(planGraphApi, "graph").mockResolvedValue({ ...DATA, maps: [] })
    render(<MemoryRouter initialEntries={["/map?show=zoom"]}><MapPage /></MemoryRouter>)
    expect(await screen.findByText("No map imported yet")).toBeTruthy()
  })
})
