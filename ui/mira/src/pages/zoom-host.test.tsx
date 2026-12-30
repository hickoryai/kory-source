/** What a host can do with the zoom engine: steer it, mark a place, propose a ticket and hold content. */
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import type { ZoomController } from "@/components/plan-zoom/controller"
import { makePose, SLOT_GAP } from "@/components/plan-zoom/layout"
import { countStates, itemsOf } from "@/components/plan-zoom/model"
import { PlanZoom, type PlanZoomProps } from "@/components/plan-zoom/plan-zoom"
import { newWorkId, withProposed } from "@/components/plan-zoom/proposed"
import type { ZoomGraph, ZoomItem, ZoomNode } from "@/components/plan-zoom/types"

// A made-up library.
const item = (key: string, title: string, over: Partial<ZoomItem> = {}): ZoomItem => ({
  key, name: key, title, state: "progress", age: 3, moved: 1_900_000_000, decisionIds: [], links: [], ...over,
})
const node = (id: string, title: string, parent: string | null, children: string[], items: string[], over: Partial<ZoomNode> = {}): ZoomNode => ({
  id, level: parent ? "group" : "view", title, parent, children, items, why: {}, where: {}, ...over,
})

function library({ moved = false } = {}): ZoomGraph {
  const shelf = moved ? [] : ["LB-1"]
  const desk = moved ? ["LB-2", "LB-1"] : ["LB-2"]
  return {
    root: "r",
    asOf: 1_900_000_000,
    levels: [{ key: "view", label: "View" }, { key: "group", label: "Group" }, { key: "ticket", label: "Ticket" }],
    items: new Map([["LB-1", item("LB-1", "Sort the returns")], ["LB-2", item("LB-2", "Print new cards", { state: "review" })]]),
    nodes: new Map(
      [
        node("r", "Library", null, ["lend", "shelve"], ["LB-1", "LB-2"]),
        node("lend", "Lending", "r", ["desk"], desk),
        node("desk", "Front desk", "lend", [], desk),
        node("shelve", "Shelving", "r", [], shelf),
      ].map((n) => [n.id, n]),
    ),
  }
}

beforeEach(() => {
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null)
})
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

function mount(props: Partial<PlanZoomProps> = {}) {
  let controller: ZoomController | null = null
  const onController = vi.fn((c: ZoomController | null) => {
    controller = c
  })
  const view = (more: Partial<PlanZoomProps>) => (
    <MemoryRouter>
      <PlanZoom graph={library()} label="Library" renderItem={(t) => <p>Page of {t.title}</p>} onController={onController} {...props} {...more} />
    </MemoryRouter>
  )
  const shown = render(view({}))
  const steer = (run: (c: ZoomController) => void) => act(() => run(controller!))
  const trail = () => [...shown.container.querySelectorAll("nav button span")].map((e) => e.textContent)
  return { ...shown, onController, steer, trail, held: () => controller!, again: (more: Partial<PlanZoomProps>) => shown.rerender(view(more)) }
}

const marks = (el: HTMLElement) => [...el.querySelectorAll<HTMLElement>("[data-zoom-mark]")]
const chips = (el: HTMLElement) => [...el.querySelectorAll("[data-zoom-tag]")].map((e) => e.textContent)
const legend = () => screen.getByRole("group", { name: "Legend" }).textContent!

describe("steering", () => {
  it("hands the host its controller, and takes it back when the engine goes", () => {
    const { onController, steer, trail, held, unmount } = mount()
    steer((c) => c.travel("desk"))
    expect(held().place).toEqual(["r", "lend", "desk"])
    expect(trail()).toEqual(["Library", "Lending", "Front desk"])
    unmount()
    expect(onController).toHaveBeenLastCalledWith(null)
  })

  it("starts at the place it is given", () => {
    const { trail } = mount({ start: "desk" })
    expect(trail()).toEqual(["Library", "Lending", "Front desk"])
  })

  it("stays put when told to travel to a ticket it does not hold", () => {
    const { steer, held } = mount({ start: "lend" })
    steer((c) => c.travel("t:LB-99"))
    expect(held().place).toEqual(["r", "lend"])
  })
})

describe("a new read", () => {
  it("keeps the place", () => {
    const { again, held } = mount({ start: "desk" })
    again({ graph: library() })
    expect(held().place).toEqual(["r", "lend", "desk"])
  })

  it("follows an open ticket that moved to another group", () => {
    const { again, held } = mount({ start: "t:LB-1" })
    expect(held().place).toEqual(["r", "shelve", "t:LB-1"])
    again({ graph: library({ moved: true }) })
    expect(held().place).toEqual(["r", "lend", "desk", "t:LB-1"])
    expect(screen.getByText("Page of Sort the returns")).toBeTruthy()
  })

  it("keeps the pick", () => {
    const { again } = mount()
    fireEvent.keyDown(screen.getByRole("application"), { key: "Home" })
    again({ graph: library() })
    expect(screen.getByRole("button", { name: "Clear" })).toBeTruthy()
  })
})

describe("a marked place", () => {
  it("is outlined, and explained in the legend", () => {
    const { container, again } = mount({ mark: "shelve" })
    expect(marks(container)).toHaveLength(1)
    expect(marks(container)[0]!.textContent).toBe("Pointed out: Shelving")
    expect(legend()).toContain("Glow: the place pointed out")
    again({ mark: undefined })
    expect(marks(container)).toEqual([])
    expect(legend()).not.toContain("Glow")
  })

  it("outlines the panel that holds a place further down", () => {
    const { container } = mount({ mark: "desk" })
    const lending = makePose(library(), "r", 960, 560, false, (s) => s.length * 6).by.get("lend")!
    expect(marks(container)).toHaveLength(1)
    expect(parseFloat(marks(container)[0]!.style.left)).toBeCloseTo(lending.x)
  })

  it("can be one ticket", () => {
    const { container } = mount({ mark: "t:LB-2" })
    expect(marks(container)).toHaveLength(1)
  })
})

describe("a proposed ticket", () => {
  const ask = { place: "shelve", title: "Label the atlas shelf" }

  it("reads New, and is counted as no ticket", () => {
    const { container } = mount({ proposed: [ask] })
    expect(chips(container)).toEqual(["New"])
    expect(legend()).toContain('Dashed box, "New": proposed, not filed')
    expect(container.querySelector("[data-zoom-status]")!.textContent).toContain("2 tickets")
    const graph = withProposed(library(), [ask])
    expect(itemsOf(graph, graph.nodes.get("shelve")!)).toHaveLength(2)
    expect(countStates(itemsOf(graph, graph.nodes.get("r")!)).todo).toBe(0)
  })

  it("leaves a muted group its older work", () => {
    const graph = library()
    graph.nodes.set("shelve", { ...graph.nodes.get("shelve")!, items: [], quiet: true, leftOut: 4 })
    expect(withProposed(graph, [ask]).nodes.get("shelve")).toMatchObject({ quiet: true, leftOut: 4 })
  })

  it("then reads Filed with its key", () => {
    const { container, again } = mount({ proposed: [ask] })
    again({ proposed: [{ ...ask, ticket: "LB-3" }] })
    expect(chips(container)).toEqual(["Filed LB-3"])
    expect(legend()).toContain('"Filed": just filed, with its ticket key')
    expect(container.querySelector("[data-zoom-status]")!.textContent).toContain("3 tickets")
  })

  it("is not drawn twice once a read holds the filed ticket", () => {
    const graph = withProposed(library(), [{ ...ask, ticket: "LB-1" }])
    expect(graph.items.size).toBe(2)
    expect(graph.items.get("LB-1")!.proposed).toBe("filed")
    expect(graph.nodes.get("shelve")!.items).toEqual(["LB-1"])
  })

  it("sits in a group of its own where the place holds groups", () => {
    const graph = withProposed(library(), [{ place: "lend", title: "A" }, { place: "lend", title: "B" }])
    expect(graph.nodes.get("lend")!.children).toEqual(["desk", newWorkId("lend")])
    expect(graph.nodes.get(newWorkId("lend"))!.items).toEqual(["new:0", "new:1"])
    expect(graph.nodes.get("r")!.items).toEqual(["LB-1", "LB-2", "new:0", "new:1"])
    expect(library().nodes.get("lend")!.children).toEqual(["desk"])
  })

  it("has no page to open", () => {
    const { steer, held } = mount({ proposed: [ask], start: "shelve" })
    steer((c) => c.travel("t:new:0"))
    steer((c) => c.open({ id: "t:new:0", at: [0, 0] }))
    expect(held().place).toEqual(["r", "shelve"])
  })
})

describe("a slot under a place", () => {
  const measure = (s: string, size: number) => s.length * size * 0.55

  it.each(["lend", "shelve", "r"])("covers no panel, under %s", (place) => {
    for (const width of [390, 768, 1440]) {
      const pose = makePose(library(), "r", width, 600, width < 660, measure, { place, height: 90 })
      expect(pose.height).toBe(600 + 90 + SLOT_GAP * 2)
      const under = pose.by.get(place)
      const top = (under ? under.y + under.h : 600) + SLOT_GAP
      for (const p of pose.panels) expect(p.y + p.h <= top || p.y >= top + 90).toBe(true)
    }
  })

  it("takes no room where its place is not drawn", () => {
    expect(makePose(library(), "lend", 768, 600, false, measure, { place: "shelve", height: 90 }).height).toBe(600)
  })

  it("holds the host's content, and keeps its presses and keys off the canvas", () => {
    vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(80)
    const press = vi.fn()
    const { container, held } = mount({ slot: { place: "shelve", content: <button onClick={press}>Place it here</button> } })
    const box = container.querySelector<HTMLElement>("[data-zoom-slot]")!
    expect(box.style.visibility).toBe("")
    expect(parseFloat(box.style.top)).toBeGreaterThan(0)
    const button = screen.getByRole("button", { name: "Place it here" })
    fireEvent.pointerDown(button, { pointerId: 1, pointerType: "mouse", button: 0 })
    fireEvent.pointerUp(button, { pointerId: 1, pointerType: "mouse", button: 0 })
    fireEvent.keyDown(button, { key: "+" })
    fireEvent.click(button)
    expect(press).toHaveBeenCalledOnce()
    expect(held().place).toEqual(["r"])
    expect(screen.queryByRole("button", { name: "Clear" })).toBeNull()
  })
})

describe("a hidden view with a slot", () => {
  it("keeps the slot's room", () => {
    let height = 80
    let measure = () => {}
    vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockImplementation(() => height)
    vi.stubGlobal("ResizeObserver", class {
      constructor(changed: () => void) {
        measure = changed
      }
      observe() {}
      disconnect() {}
    })
    const { container } = mount({ slot: { place: "shelve", content: "Card" } })
    const stage = () => container.querySelector("canvas")!.style.height
    const shown = stage()
    height = 0
    act(() => measure())
    expect(stage()).toBe(shown)
    vi.unstubAllGlobals()
  })
})

describe("the legend", () => {
  it("explains every mark the engine draws for a node set", () => {
    const graph = library()
    graph.nodes.set("shelve", { ...graph.nodes.get("shelve")!, loose: true, title: "No Place Yet" })
    graph.marks = [{ mark: "◇", word: "a milestone" }]
    graph.flags = [{ mark: "!", word: "Idle: linked work, none open", tone: "idle", strength: 1 }]
    render(<PlanZoom graph={graph} label="Library" renderItem={() => null} />, { wrapper: MemoryRouter })
    const words = legend()
    for (const entry of [
      "On a box's title row:● Moving",
      "! Idle: linked work, none open",
      "◇ a milestone",
      "Dashed panel: No Place Yet, or no work",
      "Color bar",
      "+3: that many more names",
      "Small blocks",
      "Dash: an empty row",
      "part of",
      "cross link",
      "what is not connected fades",
    ])
      expect(words).toContain(entry)
    expect(words).not.toContain("different maps")
  })

  it("names the faint line only where groups of different maps can share tickets", () => {
    const graph = library()
    for (const [id, cluster] of [["lend", "a"], ["shelve", "b"]] as const) graph.nodes.set(id, { ...graph.nodes.get(id)!, cluster })
    render(<PlanZoom graph={graph} label="Library" renderItem={() => null} />, { wrapper: MemoryRouter })
    expect(legend()).toContain("groups in different maps share tickets")
  })
})
