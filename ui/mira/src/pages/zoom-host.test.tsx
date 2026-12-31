/** What a host can do with the zoom engine: steer it, mark a place, propose a ticket and hold content. */
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { ZoomController } from "@/zoom-map/engine/controller"
import { Painter } from "@/zoom-map/engine/draw"
import { makePose, SLOT_GAP, stageHeight } from "@/zoom-map/engine/layout"
import { countStates, heldId, itemsOf } from "@/zoom-map/engine/model"
import { PlanZoom, type PlanZoomProps } from "@/zoom-map/engine/plan-zoom"
import { newWorkId, withProposed } from "@/zoom-map/engine/proposed"
import type { ZoomGraph, ZoomItem, ZoomNode } from "@/zoom-map/engine/types"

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

  it("stays put when told to open a ticket it does not hold", () => {
    const { steer, held } = mount({ start: "lend" })
    steer((c) => c.open({ id: "t:LB-99", at: [0, 0] }))
    expect(held().place).toEqual(["r", "lend"])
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

  it("follows an open ticket whose group moved under another", () => {
    const { again, held } = mount({ start: "t:LB-2" })
    expect(held().place).toEqual(["r", "lend", "desk", "t:LB-2"])
    const graph = library()
    graph.nodes.set("desk", { ...graph.nodes.get("desk")!, parent: "shelve" })
    graph.nodes.set("shelve", { ...graph.nodes.get("shelve")!, children: ["desk"], items: ["LB-1", "LB-2"] })
    graph.nodes.set("lend", { ...graph.nodes.get("lend")!, children: [], items: [] })
    again({ graph })
    expect(held().place).toEqual(["r", "shelve", "desk", "t:LB-2"])
  })

  it.each(["t:LB-2", "desk"])("stays at %s when a group above it is gone", (start) => {
    const { again, held } = mount({ start })
    const graph = library()
    graph.nodes.delete("lend")
    graph.nodes.set("desk", { ...graph.nodes.get("desk")!, parent: "r" })
    graph.nodes.set("r", { ...graph.nodes.get("r")!, children: ["desk", "shelve"] })
    again({ graph })
    expect(held().place).toEqual(start === "desk" ? ["r", "desk"] : ["r", "desk", "t:LB-2"])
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

  it("is drawn for a host that marks through the controller, with no mark prop", () => {
    const { container, steer, again } = mount()
    steer((c) => c.mark("shelve"))
    expect(marks(container)).toHaveLength(1)
    expect(marks(container)[0]!.textContent).toBe("Pointed out: Shelving")
    expect(legend()).toContain("Glow: the place pointed out")
    again({ graph: library() })
    expect(marks(container)).toHaveLength(1)
    steer((c) => c.mark(""))
    expect(marks(container)).toEqual([])
    expect(legend()).not.toContain("Glow")
  })

  it("keeps a mark the host makes as it takes the controller", () => {
    const { container } = mount({ onController: (c) => c?.mark("shelve") })
    expect(marks(container)).toHaveLength(1)
  })

  it("can be one ticket", () => {
    const { container } = mount({ mark: "t:LB-2" })
    expect(marks(container)).toHaveLength(1)
  })
})

describe("the dashed panel", () => {
  it("is explained where an empty panel has its own words on its title row", () => {
    const graph = library()
    graph.nodes.set("shelve", { ...graph.nodes.get("shelve")!, items: [], status: { mark: "◇", word: "Planned", tone: "mute" } })
    mount({ graph })
    expect(legend()).toContain("Dashed panel")
  })
})

describe("the ticket count of the loose panel", () => {
  it("is counted as the place is laid out, not on each frame", () => {
    const graph = library()
    graph.nodes.set("shelve", { ...graph.nodes.get("shelve")!, loose: true })
    const pose = makePose(graph, "r", 960, 600, false, (s, size) => s.length * size * 0.55)
    const drawn: string[] = []
    const g = new Proxy({ fillText: (s: string) => drawn.push(s) } as unknown as CanvasRenderingContext2D, {
      get: (t, k) => (k === "fillText" ? t.fillText : k === "measureText" ? (s: string) => ({ width: s.length * 6 }) : () => {}),
      set: () => true,
    })
    const scans = pose.panels.map((p) => vi.spyOn(p.items, "filter"))
    const painter = new Painter(g)
    for (let frame = 0; frame < 2; frame++) painter.panels(pose, 1, (x, y) => [x, y], 960, 600)
    expect(drawn.filter((s) => s === "1 ticket")).toHaveLength(2)
    for (const scan of scans) expect(scan).not.toHaveBeenCalled()
  })
})

describe("a proposed ticket", () => {
  const ask = { id: "atlas", place: "shelve", title: "Label the atlas shelf" }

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
    const graph = withProposed(library(), [{ id: "a", place: "lend", title: "A" }, { id: "b", place: "lend", title: "B" }])
    expect(graph.nodes.get("lend")!.children).toEqual(["desk", newWorkId("lend")])
    expect(graph.nodes.get(newWorkId("lend"))!.items).toEqual(["new:a", "new:b"])
    expect(graph.nodes.get("r")!.items).toEqual(["LB-1", "LB-2", "new:a", "new:b"])
    expect(library().nodes.get("lend")!.children).toEqual(["desk"])
  })

  it("takes a filed ticket aimed at the New Work group an earlier one made", () => {
    const graph = withProposed(library(), [{ id: "a", place: "lend", title: "A" }, { id: "b", place: newWorkId("lend"), title: "B", ticket: "LB-3" }])
    expect(graph.nodes.get(newWorkId("lend"))!.items).toEqual(["new:a", "new:b"])
  })

  it("draws a filed ticket listed twice once", () => {
    const twice = [{ ...ask, ticket: "LB-3" }, { ...ask, id: "again", ticket: "LB-3" }]
    expect(withProposed(library(), twice).nodes.get("r")!.items).toEqual(["LB-1", "LB-2", "new:atlas"])
  })

  it("keeps the pick on its proposal when another is dropped", () => {
    const first = { id: "first", place: "shelve", title: "Dust the globe" }
    const { again, steer } = mount({ proposed: [first, ask], start: "shelve" })
    const canvas = screen.getByRole("application")
    const said = () => screen.getByRole("status").textContent!
    steer((c) => c.travel("shelve"))
    fireEvent.keyDown(canvas, { key: "Home" })
    for (let i = 0; i < 3 && !said().includes(ask.title); i++) fireEvent.keyDown(canvas, { key: "ArrowRight" })
    expect(said()).toBe(`New · ${ask.title}.`)
    again({ proposed: [ask] })
    expect(said()).toBe(`New · ${ask.title}.`)
  })

  it("can be marked by its key once filed", () => {
    const { container } = mount({ proposed: [{ ...ask, ticket: "LB-3" }], mark: "t:LB-3" })
    expect(marks(container)).toHaveLength(1)
    expect(marks(container)[0]!.textContent).toBe(`Pointed out: LB-3 · ${ask.title}`)
  })

  it("names several unwritten boxes of a panel in one label", () => {
    const many = [3, 4, 5].map((n) => ({ id: `p${n}`, place: "lend", title: `Shelf ${n}`, ticket: `LB-${n}` }))
    const { container } = mount({ proposed: [...many, { id: "n", place: "lend", title: "Later" }] })
    expect(chips(container)).toEqual(["New · 3 Filed"])
  })

  it("keeps its chip on the filed ticket when its place is gone from a new read", () => {
    const graph = withProposed(library(), [{ ...ask, place: "gone", ticket: "LB-2" }])
    expect(graph.items.get("LB-2")!.proposed).toBe("filed")
    expect(graph.items.size).toBe(2)
  })

  it.each([false, true])("takes the entry with the key when an id is listed twice (reversed: %s)", (reversed) => {
    const list = [ask, { ...ask, ticket: "LB-3" }]
    const graph = withProposed(library(), reversed ? list.reverse() : list)
    expect(graph.items.get("new:atlas")!.proposed).toBe("filed")
    expect(countStates(itemsOf(graph, graph.nodes.get("r")!)).todo).toBe(1)
  })

  it("passes the pick and the mark to the real ticket once a read holds it", () => {
    const filedAs = [{ ...ask, ticket: "LB-3" }]
    const { container, again, held } = mount({ proposed: filedAs, start: "shelve", mark: "t:new:atlas" })
    fireEvent.keyDown(screen.getByRole("application"), { key: "Home" })
    for (let i = 0; i < 3 && !screen.getByRole("status").textContent!.includes(ask.title); i++)
      fireEvent.keyDown(screen.getByRole("application"), { key: "ArrowRight" })
    const graph = library()
    graph.items.set("LB-3", item("LB-3", ask.title, { state: "todo" }))
    for (const id of ["r", "shelve"]) graph.nodes.set(id, { ...graph.nodes.get(id)!, items: [...graph.nodes.get(id)!.items, "LB-3"] })
    again({ graph })
    expect(marks(container)).toHaveLength(1)
    expect(screen.getByRole("status").textContent).toContain(`LB-3 · ${ask.title}`)
    fireEvent.click(screen.getByRole("button", { name: "Open" }))
    expect(held().place).toEqual(["r", "shelve", "t:LB-3"])
  })

  it("is travelled to by the key it was just filed with", () => {
    const { steer, held } = mount({ proposed: [{ ...ask, ticket: "LB-3" }], start: "lend" })
    steer((c) => c.travel("t:LB-3"))
    // The added box has no page to travel to.
    expect(held().place).toEqual(["r", "lend"])
  })

  it.each([
    [390, 600],
    [960, 600],
    [960, 100],
  ])("keeps every label clear of titles, bands and other boxes, on a %d by %d stage", (width, height) => {
    const many = [3, 4, 5].map((n) => ({ id: `p${n}`, place: "shelve", title: `Shelf ${n}`, ticket: `LB-${n}` }))
    const graph = withProposed(library(), [...many, { id: "l", place: "lend", title: "Later" }])
    const measure = (s: string, size: number) => s.length * size * 0.55
    const pose = makePose(graph, "r", width, Math.max(height, stageHeight(graph, "r", width, height, width < 660)), width < 660, measure)
    expect(pose.tags.length).toBeGreaterThan(0)
    const meets = (a: { x: number; y: number; w: number; h: number }, b: typeof a) => a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h
    for (const t of pose.tags) {
      const own = t.key.split("|")[1]
      const panel = pose.by.get(t.key.split("|")[0]!)!
      // Inside its panel's What band, so under no title and over no Why, Where or How.
      expect(t.y).toBeGreaterThanOrEqual(panel.bands.why.y + panel.B.why)
      expect(t.y + t.h).toBeLessThanOrEqual(panel.bands.where.y)
      expect(t.x >= panel.x && t.x + t.w <= panel.x + panel.w).toBe(true)
      expect(pose.boxes.filter((b) => b.item.key !== own && meets(t, b))).toEqual([])
      expect(pose.tags.filter((o) => o !== t && meets(t, o))).toEqual([])
    }
    // A panel with room for a label marks every proposed box, on its card or in the shared line.
    for (const panel of pose.by.values()) {
      const proposed = pose.boxes.filter((b) => b.panel === panel.id && b.item.proposed)
      if (!proposed.length || panel.B.what < 28) continue
      // What no card says is exactly what the shared line counts.
      const silent = proposed.filter((b) => !pose.tags.some((t) => t.key === `${panel.id}|${b.item.key}`))
      const shared = pose.tags.find((t) => t.key === panel.id)?.text ?? ""
      const news = silent.filter((b) => b.item.proposed === "new").length
      const done = silent.length - news
      expect(shared).toBe(
        [news ? (news > 1 ? `${news} New` : "New") : "", done > 1 ? `${done} Filed` : done ? `Filed ${silent.find((b) => b.item.proposed === "filed")!.item.filedKey}` : ""].filter(Boolean).join(" · "),
      )
    }
  })

  it("lets a later entry take a filed key that an entry with no place could not", () => {
    const graph = withProposed(library(), [{ ...ask, id: "a", place: "gone", ticket: "LB-3" }, { ...ask, id: "b", ticket: "LB-3" }])
    expect(graph.items.get("new:b")!.proposed).toBe("filed")
  })

  it("takes a read ticket by its key where its name differs", () => {
    const graph = library()
    graph.items.set("LB-1", { ...graph.items.get("LB-1")!, name: "Shelf labels" })
    const filedAs = withProposed(graph, [{ ...ask, ticket: "LB-1" }])
    expect(filedAs.items.size).toBe(2)
    const pose = makePose(filedAs, "r", 960, 600, false, (s) => s.length * 6)
    expect(pose.tags.map((t) => t.text)).toContain("Filed LB-1")
  })

  it("writes over nothing that was read", () => {
    const graph = library()
    graph.items.set("new:atlas", item("new:atlas", "A real ticket"))
    graph.nodes.set(newWorkId("lend"), node(newWorkId("lend"), "A real group", "lend", [], []))
    const out = withProposed(graph, [{ ...ask, place: "lend" }])
    expect(out.items.get("new:atlas")!.title).toBe("A real ticket")
    expect(out.nodes.get(newWorkId("lend"))!.title).toBe("A real group")
    expect([...out.items.values()].filter((t) => t.proposed === "new")).toHaveLength(1)
    expect([...out.nodes.values()].filter((n) => n.title === "New Work")).toHaveLength(1)
  })

  /** A root of many groups, the first holding filed tickets with long keys. */
  const crowded = (count: number, loose = false) => {
    const graph = library()
    const others = Array.from({ length: 7 }, (_, i) => `g${i}`)
    for (const id of others) graph.nodes.set(id, node(id, id, "r", [], []))
    graph.nodes.set("r", { ...graph.nodes.get("r")!, children: ["lend", "shelve", ...others] })
    if (loose) graph.nodes.set("shelve", { ...graph.nodes.get("shelve")!, loose: true })
    return withProposed(graph, Array.from({ length: count }, (_, i) => ({ id: `${i}`, place: "shelve", title: "T", ticket: `LB-${100 + i}` })))
  }

  it.each([
    [390, 12, false, "12 Filed"],
    [960, 200, false, "200 Filed"],
    [390, 200, true, "200 Filed"],
    [390, 1, false, "Filed LB-100"],
  ])("says one bounded line, %d wide with %d tickets (loose: %s)", (width, count, loose, said) => {
    const graph = crowded(count, loose)
    const phone = width < 660
    const height = stageHeight(graph, "r", width, 520, phone)
    // Labels grow neither the stage nor the loose band.
    expect(height).toBe(stageHeight(crowded(0, loose), "r", width, 520, phone))
    const pose = makePose(graph, "r", width, height, phone, (s) => s.length * 6)
    const panel = pose.by.get("shelve")!
    expect(pose.tags.map((t) => t.text)).toEqual([said])
    const [tag] = pose.tags
    if (count > 1) {
      expect(tag!.y).toBeGreaterThanOrEqual(panel.y + panel.B.hd + panel.B.why)
      expect(tag!.y + tag!.h).toBeLessThanOrEqual(panel.bands.where.y)
    }
    for (const box of pose.boxes) expect(Math.min(box.w, box.h)).toBeGreaterThan(0)
  })

  it("clips a label no wider than its panel, and counts what a card cannot say", () => {
    const long = `AVERYLONGTEAMNAME-${"9".repeat(60)}`
    const graph = withProposed(library(), [{ ...ask, ticket: long }])
    const pose = makePose(graph, "shelve", 390, 600, true, (s) => s.length * 6)
    const [tag] = pose.tags
    expect(tag!.text).toBe(`Filed ${long}`)
    expect(tag!.x + tag!.w).toBeLessThanOrEqual(390)
    const short = makePose(withProposed(library(), [{ ...ask, ticket: "LB-3" }]), "shelve", 390, 600, true, (s) => s.length * 6)
    expect(short.tags.map((t) => [t.key, t.text])).toEqual([["shelve|new:atlas", "Filed LB-3"]])
  })

  it("counts in the shared line only what no card says", () => {
    const long = `AVERYLONGTEAMNAME-${"9".repeat(60)}`
    const graph = withProposed(library(), [{ ...ask, id: "a", ticket: "LB-3" }, { ...ask, id: "b", ticket: long }])
    const pose = makePose(graph, "shelve", 960, 600, false, (s) => s.length * 6)
    expect(pose.tags.map((t) => [t.key, t.text])).toEqual([
      ["shelve|new:a", "Filed LB-3"],
      ["shelve", `Filed ${long}`],
    ])
  })

  it("leaves the shared line out of a panel too short for it", () => {
    const many = Array.from({ length: 40 }, (_, i) => ({ id: `${i}`, place: "shelve", title: "T" }))
    const pose = makePose(withProposed(library(), many), "shelve", 390, 40, true, (s) => s.length * 6)
    expect(pose.tags).toEqual([])
    for (const box of pose.boxes) expect(Math.min(box.w, box.h)).toBeGreaterThan(0)
  })

  it("drops the pick of a removed proposal though another takes its box's key", () => {
    let picked: string | undefined
    const stage = document.createElement("div")
    const canvas = document.createElement("canvas")
    stage.append(canvas)
    const read = () => {
      const graph = library()
      graph.items.set("new:atlas", item("new:atlas", "A real ticket"))
      return graph
    }
    const two = [ask, { ...ask, id: "atlas'", title: "Two" }]
    const before = withProposed(read(), two)
    const zoom = new ZoomController(canvas, stage, before, (v) => { picked = v.selected?.id }, () => {})
    zoom.resize()
    const box = makePose(before, "r", 960, 520, false, (s, size) => s.length * size * 0.55).boxes.find((b) => b.item.proposalId === "atlas")!
    Object.assign(zoom, { selected: { id: `t:${box.item.key}`, at: [box.x, box.y], hit: { id: `t:${box.item.key}`, at: [box.x, box.y], box } } })
    zoom.setGraph(withProposed(read(), two.slice(1)))
    expect(picked).toBeUndefined()
    zoom.destroy()
  })

  it("gives each proposal its own box beside a read item of the same id", () => {
    const graph = library()
    graph.items.set("new:atlas", item("new:atlas", "A real ticket"))
    const out = withProposed(graph, [{ ...ask, title: "One" }, { ...ask, id: "atlas'", title: "Two" }])
    expect([...out.items.values()].filter((t) => t.proposed).map((t) => t.title)).toEqual(["One", "Two"])
  })

  it("keeps the pick on a proposal whose box had to take another key", () => {
    let picked: string | undefined
    const stage = document.createElement("div")
    const canvas = document.createElement("canvas")
    stage.append(canvas)
    const read = library()
    read.items.set("new:atlas", item("new:atlas", "A real ticket"))
    const before = withProposed(read, [ask])
    const zoom = new ZoomController(canvas, stage, before, (v) => { picked = v.selected?.id }, () => {})
    zoom.resize()
    const box = makePose(before, "r", 960, 520, false, (s, size) => s.length * size * 0.55).boxes.find((b) => b.item.proposalId === "atlas")!
    Object.assign(zoom, { selected: { id: `t:${box.item.key}`, at: [box.x, box.y], hit: { id: `t:${box.item.key}`, at: [box.x, box.y], box } } })
    const after = library()
    after.items.set("new:atlas", item("new:atlas", "A real ticket"))
    after.items.set("LB-3", item("LB-3", ask.title))
    after.nodes.set("shelve", { ...after.nodes.get("shelve")!, items: ["LB-1", "LB-3"] })
    zoom.setGraph(withProposed(after, [{ ...ask, ticket: "LB-3" }]))
    expect(picked).toBe("t:LB-3")
    zoom.destroy()
  })

  it("keeps the pick on a ticket a new read moved to another panel", () => {
    let picked: string | undefined
    const stage = document.createElement("div")
    const canvas = document.createElement("canvas")
    stage.append(canvas)
    const zoom = new ZoomController(canvas, stage, library(), (v) => { picked = v.selected?.id }, () => {})
    zoom.resize()
    const box = makePose(library(), "r", 960, 520, false, (s, size) => s.length * size * 0.55).boxes.find((b) => b.item.key === "LB-1")!
    // A box this small is picked through its group, so the pick is set as a tap on it would.
    Object.assign(zoom, { selected: { id: "t:LB-1", at: [box.x, box.y], hit: { id: "t:LB-1", at: [box.x, box.y], box } } })
    zoom.setGraph(library({ moved: true }))
    expect(picked).toBe("t:LB-1")
    zoom.destroy()
  })

  it("takes no ticket for a proposal that has no id to match", () => {
    expect(heldId(library(), "t:new:undefined")).toBe("t:new:undefined")
  })

  it("has no page to open", () => {
    const { steer, held } = mount({ proposed: [ask], start: "shelve" })
    steer((c) => c.travel("t:new:atlas"))
    steer((c) => c.open({ id: "t:new:atlas", at: [0, 0] }))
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

describe("a slot during a zoom", () => {
  it("keeps its width while hidden", () => {
    vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(80)
    const { container, steer } = mount({ slot: { place: "r", content: "Card" } })
    const box = () => container.querySelector<HTMLElement>("[data-zoom-slot]")!
    const width = box().style.width
    steer((c) => c.travel("t:LB-1"))
    expect(box().style.visibility).toBe("hidden")
    expect(box().style.width).toBe(width)
    expect(width).not.toBe("280px")
  })
})

describe("an open ticket with a slot above it", () => {
  it("has a page of the ordinary height", () => {
    vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(300)
    const { container, steer } = mount({ start: "shelve", slot: { place: "shelve", content: "Card" } })
    const height = () => parseFloat(container.querySelector("canvas")!.style.height)
    const grown = height()
    steer((c) => c.travel("t:LB-1"))
    expect(grown - height()).toBe(300 + SLOT_GAP * 2)
    steer((c) => c.travel("shelve"))
    expect(height()).toBe(grown)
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
