import { act, cleanup, fireEvent, render, renderHook, screen, within, waitFor } from "@testing-library/react"
import { MemoryRouter, useLocation, useNavigate } from "react-router"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { makePose } from "@/zoom-map/engine/layout"
import { itemPath } from "@/zoom-map/engine/model"
import { planGraphApi, usePlanGraph, type PlanGraph, type PlanTicket } from "@/lib/api/plan-graph"
import { processMapApi } from "@/lib/api/process-map"
import { registryApi, type WorkView } from "@/lib/api/registry"

import { MapPage } from "./map"
import { WorkPage } from "./work"
import { workGraph } from "@/zoom-map/views/work-model"

const NOW = 1_900_000_000

// A made-up bakery.
const ticket = (key: string, title: string, over: Partial<PlanTicket> = {}): PlanTicket => ({
  key, title, state: "progress", moved: NOW - 86_400, age: 3, ...over,
})

const DATA: PlanGraph = {
  window: "90",
  as_of: NOW,
  tickets: [
    ticket("BK-1", "Autumn menu", { jobs: ["bakery/j1"] }),
    ticket("BK-2", "Buy rye flour", { jobs: ["bakery/j1"], parent: "BK-1", state: "review" }),
    ticket("BK-3", "Label the jars", { jobs: ["bakery/j1"], state: "backlog" }),
    ticket("BK-4", "Fix the oven door", { jobs: ["bakery/j1"], state: "done" }),
    ticket("BK-6", "Old sign", { jobs: ["bakery/j1"], state: "canceled" }),
    ticket("BK-5", "Paint the sign", { state: "done", age: 40 }),
  ],
  epics: [
    { key: "BK-1", title: "Autumn menu", state: "progress", left_out: 0 },
    { key: "BK-90", title: "Old refit", state: "done", jobs: ["bakery/j1"], left_out: 0 },
    { key: "BK-91", title: "Old cellar", state: "done", left_out: 0 },
  ],
  maps: [{
    key: "bakery", name: "Example Bakery",
    processes: [{ id: "p1", title: "Baking", left_out: 0 }],
    jobs: [{ id: "bakery/j1", process: "p1", activity: "Prepare dough", title: "Mix the dough", decisions: 0, left_out: 0 }],
  }],
  roadmaps: [],
  decisions: {},
  left_out: { total: 7, no_epic: 7, no_job: 2, no_item: 7 },
}

const stateOf = (graph: ReturnType<typeof workGraph>, id: string) => [graph.nodes.get(id)!.items, graph.nodes.get(id)!.leftOut]

describe("grouping by state", () => {
  const graph = workGraph(DATA)

  it("holds the four states and No Place Yet, with canceled tickets in Done", () => {
    expect(graph.nodes.get("r")!.children.map((id) => graph.nodes.get(id)!.title)).toEqual(["In Progress", "In Review", "Not Started", "Done", "No Place Yet"])
    expect(stateOf(graph, "s:progress")).toEqual([["BK-1"], 0])
    expect(stateOf(graph, "s:review")).toEqual([["BK-2"], 0])
    expect(stateOf(graph, "s:todo")).toEqual([["BK-3"], 0])
    expect(stateOf(graph, "s:done")[0]).toEqual(["BK-4", "BK-6"])
    expect(graph.nodes.get("u")!.items).toEqual(["BK-5"])
    expect(graph.nodes.get("u")!.loose).toBe(true)
    expect(itemPath(graph, "BK-2", ["r"])).toEqual(["r", "s:review", "g:s:review|BK-1", "t:BK-2"])
  })

  it("counts older finished tickets as the read does, each on one group", () => {
    // Seven rows left out, two of them on no job, and one old epic on each side.
    expect(graph.nodes.get("s:done")!.leftOut).toBe(7 - 2 + 1)
    expect(graph.nodes.get("u")!.leftOut).toBe(2 + 1)
    expect(graph.nodes.get("r")!.leftOut).toBe(7 + 2)
  })

  it("names each group's jobs under Where", () => {
    expect(graph.nodes.get("s:done")!.where.chips).toEqual([{ id: "j:bakery/j1", label: "Mix the dough · 2" }])
    expect(graph.nodes.get("u")!.where).toEqual({ empty: "No job matches these" })
  })

  it("keeps every ticket in its state when no map is imported", () => {
    const bare = workGraph({ ...DATA, maps: [] })
    expect(bare.nodes.has("u")).toBe(false)
    expect(stateOf(bare, "s:done")).toEqual([["BK-4", "BK-6", "BK-5"], 9])
  })

  it("lays the states side by side, two to a row where four would not fit", () => {
    const measure = (s: string, size: number) => s.length * size * 0.55
    for (const [width, phone, perRow] of [[1200, false, 4], [632, false, 4], [620, false, 2], [358, true, 2]] as const) {
      const pose = makePose(graph, "r", width, 640, phone, measure)
      expect(pose.panels.filter((p) => p.y === 0)).toHaveLength(perRow)
      expect(pose.boxes).toHaveLength(DATA.tickets.length)
    }
  })
})

const WORK = { work: { id: "w4", title: "Fix the oven door", body: "", source_system: "" }, decisions: [] } as unknown as WorkView

const Address = () => {
  const at = useLocation()
  return <output data-testid="address">{at.pathname + at.search}</output>
}

async function mount(url = "/work?show=zoom") {
  const graph = vi.spyOn(planGraphApi, "graph").mockImplementation(async (window) => ({ ...DATA, window: window ?? "90" }))
  vi.spyOn(registryApi, "work").mockResolvedValue(WORK)
  render(<MemoryRouter initialEntries={[url]}><WorkPage /><Address /></MemoryRouter>)
  await screen.findByRole("application")
  return graph
}

const address = () => screen.getByTestId("address").textContent
const trail = () => within(screen.getByRole("navigation", { name: "Zoom path" })).getAllByRole("button").map((b) => b.textContent)
const press = (key: string) => act(() => { fireEvent.keyDown(screen.getByRole("application"), { key }) })
const pinch = (deltaY: number, ctrlKey = true) => act(() => { fireEvent.wheel(screen.getByRole("application").parentElement!, { deltaY, ctrlKey }) })
const pressed = (name: string) => screen.getByRole("button", { name }).getAttribute("aria-pressed")

beforeEach(() => {
  // Reduced motion, so every move lands at once; jsdom draws no canvas.
  vi.stubGlobal("matchMedia", (q: string) => ({ matches: q.includes("reduce"), addEventListener() {}, removeEventListener() {} }))
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null)
  localStorage.clear()
})
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe("the Work page", () => {
  it("reads the default window when none is named, with no retry under way", async () => {
    vi.spyOn(planGraphApi, "graph").mockResolvedValue(DATA)
    const { result } = renderHook(() => usePlanGraph())
    expect([result.current.retrying, result.current.error]).toEqual([false, null])
    await act(async () => {})
    expect(result.current.data).toBe(DATA)
  })

  it("opens on the list, and the switch keeps the zoom view in the address", async () => {
    vi.spyOn(processMapApi, "list").mockResolvedValue([])
    vi.spyOn(registryApi, "workCounts").mockResolvedValue({ by_status: {}, teams: [], owners: [], repos: [], to_place: 0 } as never)
    vi.spyOn(registryApi, "workPage").mockResolvedValue({ items: [], total: 0 } as never)
    const graph = vi.spyOn(planGraphApi, "graph").mockResolvedValue(DATA)
    render(<MemoryRouter initialEntries={["/work"]}><WorkPage /><Address /></MemoryRouter>)
    expect(await screen.findByRole("textbox", { name: "Search work" })).toBeTruthy()
    expect(pressed("List")).toBe("true")
    expect(graph).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole("button", { name: "Zoom" }))
    expect(await screen.findByRole("application")).toBeTruthy()
    expect(address()).toBe("/work?show=zoom")
    fireEvent.click(screen.getByRole("button", { name: "List" }))
    expect(await screen.findByRole("textbox", { name: "Search work" })).toBeTruthy()
    expect(address()).toBe("/work")
  })

  it("asks for 90 days first, says which window is on screen, and keeps the choice", async () => {
    const graph = await mount()
    expect(graph).toHaveBeenLastCalledWith("90")
    expect(pressed("90 Days")).toBe("true")
    expect(screen.getByText("from the last 90 days")).toBeTruthy()
    fireEvent.click(screen.getByRole("button", { name: "1 Year" }))
    expect(await screen.findByText("from the last year")).toBeTruthy()
    expect(graph).toHaveBeenLastCalledWith("365")
    cleanup()
    // The Processes view reads the same choice.
    render(<MemoryRouter initialEntries={["/map?show=zoom"]}><MapPage /></MemoryRouter>)
    expect(await screen.findByText("from the last year")).toBeTruthy()
    expect(pressed("1 Year")).toBe("true")
  })

  it("keeps the old data, named as such, when a new window fails to load", async () => {
    const graph = await mount()
    graph.mockRejectedValue(new Error("graph down"))
    fireEvent.click(screen.getByRole("button", { name: "All Time" }))
    expect((await screen.findByRole("alert")).textContent).toContain("graph down")
    expect(screen.getByText("from the last 90 days")).toBeTruthy()
  })

  it.each([["/work?show=zoom", WorkPage], ["/map?show=zoom", MapPage]])("keeps the window buttons when the first read of %s fails", async (url, Page) => {
    localStorage.setItem("kory-plan-window", "all")
    const graph = vi.spyOn(planGraphApi, "graph").mockImplementation(async (window) => {
      if (window === "all") throw new Error("graph down")
      return DATA
    })
    render(<MemoryRouter initialEntries={[url]}><Page /></MemoryRouter>)
    expect((await screen.findByRole("alert")).textContent).toContain("graph down")
    expect(screen.queryByText(/Showing finished tickets/)).toBeNull()
    fireEvent.click(screen.getByRole("button", { name: "90 Days" }))
    expect(await screen.findByRole("application")).toBeTruthy()
    expect(graph).toHaveBeenLastCalledWith("90")
  })

  const VIEWS = [["/work?show=zoom", WorkPage], ["/map?show=zoom", MapPage]] as const

  it.each(VIEWS)("reads the same window again on Retry after the first read of %s fails", async (url, Page) => {
    localStorage.setItem("kory-plan-window", "365")
    const graph = vi.spyOn(planGraphApi, "graph").mockRejectedValueOnce(new Error("graph down")).mockResolvedValue({ ...DATA, window: "365" })
    render(<MemoryRouter initialEntries={[url]}><Page /></MemoryRouter>)
    expect((await screen.findByRole("alert")).textContent).toContain("graph down")
    fireEvent.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByRole("application")).toBeTruthy()
    expect(screen.queryByRole("alert")).toBeNull()
    expect(graph.mock.calls).toEqual([["365"], ["365"]])
  })

  it.each(VIEWS)("retries a new window that failed to load on %s, keeping the old data meanwhile", async (url, Page) => {
    const graph = vi.spyOn(planGraphApi, "graph").mockResolvedValueOnce(DATA).mockRejectedValueOnce(new Error("graph down"))
      .mockRejectedValueOnce(new Error("still down")).mockResolvedValue({ ...DATA, window: "all" })
    render(<MemoryRouter initialEntries={[url]}><Page /></MemoryRouter>)
    await screen.findByRole("application")
    fireEvent.click(screen.getByRole("button", { name: "All Time" }))
    expect((await screen.findByRole("alert")).textContent).toContain("graph down")
    fireEvent.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByText(/still down/)).toBeTruthy()
    expect(screen.getByText("from the last 90 days")).toBeTruthy()
    fireEvent.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByText("from all time")).toBeTruthy()
    expect(screen.queryByRole("alert")).toBeNull()
    expect(graph.mock.calls.map(([w]) => w)).toEqual(["90", "all", "all", "all"])
  })

  it.each([
    ["/work?show=zoom", WorkPage, false], ["/map?show=zoom", MapPage, false],
    ["/work?show=zoom", WorkPage, true], ["/map?show=zoom", MapPage, true],
  ])("keeps focus on Retry while %s reads again, then hands it to the chosen window", async (url, Page, stale) => {
    let settle!: { resolve: (g: PlanGraph) => void; reject: (e: Error) => void }
    const held = () => new Promise<PlanGraph>((resolve, reject) => { settle = { resolve, reject } })
    const graph = vi.spyOn(planGraphApi, "graph")
    if (stale) graph.mockResolvedValueOnce(DATA)
    graph.mockRejectedValueOnce(new Error("graph down")).mockImplementation(held)
    render(<MemoryRouter initialEntries={[url]}><Page /></MemoryRouter>)
    if (stale) {
      await screen.findByRole("application")
      fireEvent.click(screen.getByRole("button", { name: "All Time" }))
    }
    const retry = await screen.findByRole("button", { name: "Retry" })
    retry.focus()
    fireEvent.click(retry)
    expect(document.activeElement).toBe(retry)
    expect(retry.textContent).toBe("Retrying…")
    expect(retry.getAttribute("aria-disabled")).toBe("true")
    const reads = graph.mock.calls.length
    fireEvent.click(retry)
    expect(graph).toHaveBeenCalledTimes(reads)
    await act(async () => settle.reject(new Error("still down")))
    expect(screen.getByRole("alert").textContent).toContain("still down")
    expect(document.activeElement).toBe(retry)
    expect(retry.textContent).toBe("Retry")
    fireEvent.click(retry)
    await act(async () => settle.resolve({ ...DATA, window: stale ? "all" : "90" }))
    expect(screen.queryByRole("alert")).toBeNull()
    expect(document.activeElement).toBe(screen.getByRole("button", { name: stale ? "All Time" : "90 Days" }))
  })

  it.each([false, true])("hands focus from Retry to the chosen window when no map comes back (older data: %s)", async (stale) => {
    const graph = vi.spyOn(planGraphApi, "graph")
    if (stale) graph.mockResolvedValueOnce(DATA)
    graph.mockRejectedValueOnce(new Error("graph down")).mockResolvedValue({ ...DATA, window: stale ? "all" : "90", maps: [] })
    render(<MemoryRouter initialEntries={["/map?show=zoom"]}><MapPage /></MemoryRouter>)
    if (stale) {
      await screen.findByRole("application")
      fireEvent.click(screen.getByRole("button", { name: "All Time" }))
    }
    const retry = await screen.findByRole("button", { name: "Retry" })
    retry.focus()
    fireEvent.click(retry)
    expect(await screen.findByText("No map imported yet")).toBeTruthy()
    expect(screen.queryByRole("alert")).toBeNull()
    expect(document.activeElement).toBe(screen.getByRole("button", { name: stale ? "All Time" : "90 Days" }))
  })

  it("offers Retry when a new window fails to load with no map", async () => {
    const empty = { ...DATA, maps: [] }
    const graph = vi.spyOn(planGraphApi, "graph").mockResolvedValueOnce(empty).mockRejectedValueOnce(new Error("graph down"))
      .mockResolvedValue({ ...empty, window: "all" })
    render(<MemoryRouter initialEntries={["/map?show=zoom"]}><MapPage /></MemoryRouter>)
    await screen.findByText("No map imported yet")
    fireEvent.click(screen.getByRole("button", { name: "All Time" }))
    expect((await screen.findByRole("alert")).textContent).toContain("graph down")
    const retry = screen.getByRole("button", { name: "Retry" })
    retry.focus()
    fireEvent.click(retry)
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull())
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "All Time" }))
    expect(graph.mock.calls.map(([w]) => w)).toEqual(["90", "all", "all"])
  })

  it("adds no history entry when the view on screen is picked again", async () => {
    vi.spyOn(processMapApi, "list").mockResolvedValue([])
    vi.spyOn(registryApi, "workCounts").mockResolvedValue({ by_status: {}, teams: [], owners: [], repos: [], to_place: 0 } as never)
    vi.spyOn(registryApi, "workPage").mockResolvedValue({ items: [], total: 0 } as never)
    vi.spyOn(planGraphApi, "graph").mockResolvedValue(DATA)
    const Back = () => {
      const navigate = useNavigate()
      return <button type="button" onClick={() => navigate(-1)}>Back</button>
    }
    render(<MemoryRouter initialEntries={["/work"]}><WorkPage /><Back /><Address /></MemoryRouter>)
    fireEvent.click(screen.getByRole("button", { name: "Zoom" }))
    await screen.findByRole("application")
    fireEvent.click(screen.getByRole("button", { name: "Zoom" }))
    fireEvent.click(screen.getByRole("button", { name: "Back" }))
    expect(address()).toBe("/work")
  })

  it("does not add up two short pinches with a plain wheel between them", async () => {
    await mount()
    await pinch(30)
    await pinch(30, false)
    await pinch(30)
    expect(address()).toBe("/work?show=zoom")
    await pinch(30)
    expect(address()).toBe("/map?show=zoom")
  })

  it.each([
    ["the Zoom Out button", () => act(() => { fireEvent.click(screen.getByRole("button", { name: "Zoom Out" })) })],
    ["the minus key", () => press("-")],
    ["a pinch", () => pinch(120)],
  ])("goes to Processes on %s from the top", async (_, out) => {
    await mount()
    await out()
    expect(address()).toBe("/map?show=zoom")
  })

  it("stays on the page for a plain wheel, a small pinch, and from below the top", async () => {
    await mount()
    await pinch(120, false)
    await pinch(5)
    await press("+")
    expect(trail()).toHaveLength(2)
    await press("-")
    expect(trail()).toEqual(["ViewWork"])
    expect(address()).toBe("/work?show=zoom")
  })

  it("opens a ticket with a way to its job on the Map and to its Work page", async () => {
    await mount()
    // Done is the fourth group; its one epic-less group holds the tickets.
    for (const key of ["ArrowRight", "ArrowRight", "ArrowRight", "ArrowRight", "Enter", "ArrowRight", "Enter", "ArrowRight", "Enter"]) await press(key)
    expect(trail().at(-1)).toBe("TicketBK-4 · Fix the oven door")
    expect(screen.getByRole("link", { name: "Mix the dough" }).getAttribute("href")).toBe("/map?show=map&map=bakery&job=j1")
    expect(screen.getByRole("link", { name: "Open In Work" }).getAttribute("href")).toBe("/work/bk-4")
  })
})
