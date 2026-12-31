/** The package as a host mounts it: its own reads, no router, no request. River Libraries sample. */
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { ZoomController } from "./engine/controller"
import { ProcessesMap, RoadmapMap, WorkMap, ZoomMap, type MapRead, type PlanGraph, type ZoomGraph } from "."

const NOW = Date.parse("2031-04-20T12:00:00Z") / 1000

const GRAPH: PlanGraph = {
  window: "90",
  as_of: NOW,
  tickets: [
    { key: "LIB-1", title: "Print the reader cards", state: "progress", jobs: ["library/j1"], items: ["cp-cards"], moved: NOW },
    { key: "LIB-2", title: "Check the returns box", state: "todo" },
  ],
  epics: [],
  maps: [{
    key: "library", name: "River Libraries",
    processes: [{ id: "p1", title: "Lending", left_out: 0 }],
    jobs: [{ id: "library/j1", process: "p1", activity: "Front desk", title: "Lend and take back books", decisions: 1, left_out: 0 }],
  }],
  roadmaps: [{
    key: "library", name: "River Libraries",
    initiatives: [{ key: "lending", name: "Easy borrowing", left_out: 0 }],
    items: [{ key: "cp-cards", initiative: "lending", title: "Cards printed", kind: "checkpoint", state: "building", word: "Building", date: "2031-05-14", left_out: 0 }],
  }],
  decisions: { "LIB-1": ["d1"] },
  left_out: { total: 0, no_epic: 0, no_job: 0, no_item: 0 },
}

const host = (): MapRead => ({
  graph: vi.fn(async () => structuredClone(GRAPH)),
  work: vi.fn(async () => ({
    work: { body: "Print the first batch." },
    decisions: [{ id: "d1", title: "Cards are printed at the desk" }],
  })),
  milestones: vi.fn(async (key: string) => ({ roadmap: { key }, milestones: [{ key: "m1", name: "Doors open", date: "2031-05-01" }] })),
})

const trail = () => [...document.querySelectorAll('nav[aria-label="Zoom path"] button span')].map((e) => e.textContent)
const request = vi.fn(() => Promise.reject(new Error("the package made a request")))

beforeEach(() => {
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null)
  vi.stubGlobal("fetch", request)
  window.localStorage.clear()
})
afterEach(() => {
  cleanup()
  expect(request).not.toHaveBeenCalled()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

/** Mounts a view and waits for its engine. */
async function mounted(view: (onController: (c: ZoomController | null) => void) => React.ReactNode) {
  let controller: ZoomController | null = null
  const onController = vi.fn((c: ZoomController | null) => {
    controller = c
  })
  const shown = render(view(onController))
  await waitFor(() => expect(controller).not.toBeNull())
  return { ...shown, onController, steer: (run: (c: ZoomController) => void) => act(() => run(controller!)) }
}

describe("the three views", () => {
  it("draws the roadmap from the host's reads, inside its own box", async () => {
    const read = host()
    const { container } = await mounted((c) => <RoadmapMap read={read} roadmap="library" onController={c} />)
    expect(container.firstElementChild!.className).toBe("kory-map")
    expect(read.graph).toHaveBeenCalledWith("90")
    expect(read.milestones).toHaveBeenCalledWith("library")
    expect(await screen.findByRole("list", { name: "Milestones" })).toBeTruthy()
    expect(screen.getByRole("group", { name: "Legend" })).toBeTruthy()
  })

  it("draws the processes, and a ticket's page with plain links and no router", async () => {
    const read = host()
    const { steer } = await mounted((c) => <ProcessesMap read={read} onController={c} />)
    steer((c) => c.travel("t:LIB-1"))
    const link = await screen.findByRole("link", { name: "Cards are printed at the desk" })
    expect(link.getAttribute("href")).toBe("/decisions/d1")
    expect(screen.getByRole("link", { name: "Open In Work" }).getAttribute("href")).toBe("/work/lib-1")
    expect(screen.getByText("Print the first batch.")).toBeTruthy()
    expect(read.work).toHaveBeenCalledWith("LIB-1")
  })

  it("uses the host's own link when it gives one", async () => {
    const { steer } = await mounted((c) => (
      <ProcessesMap read={host()} onController={c} link={({ to, ...rest }) => <a {...rest} href={`https://source.example.com${to}`} />} />
    ))
    steer((c) => c.travel("t:LIB-1"))
    expect((await screen.findByRole("link", { name: "Open In Work" })).getAttribute("href")).toBe("https://source.example.com/work/lib-1")
  })

  it("draws the work by state, and tells the host when the reader zooms out past it", async () => {
    const onBeyond = vi.fn()
    const { steer } = await mounted((c) => <WorkMap read={host()} onBeyond={onBeyond} onController={c} />)
    expect(trail()).toEqual(["Work"])
    steer((c) => c.out())
    expect(onBeyond).toHaveBeenCalledOnce()
  })

  it("draws a node set the host prepared itself", async () => {
    const graph: ZoomGraph = {
      root: "r",
      asOf: NOW,
      levels: [{ key: "view", label: "View" }, { key: "ticket", label: "Ticket" }],
      items: new Map(),
      nodes: new Map([["r", { id: "r", level: "view", title: "River Libraries", parent: null, children: [], items: [], why: {}, where: {} }]]),
    }
    await mounted((c) => <ZoomMap graph={graph} label="Libraries" renderItem={() => null} onController={c} />)
    expect(trail()).toEqual(["River Libraries"])
  })

  it("shows a failed read with a way to ask again", async () => {
    const read = host()
    vi.mocked(read.graph).mockRejectedValueOnce(new Error("offline"))
    render(<WorkMap read={read} />)
    expect((await screen.findByRole("alert")).textContent).toContain("offline")
    fireEvent.click(screen.getByRole("button", { name: "Retry" }))
    await waitFor(() => expect(trail()).toEqual(["Work"]))
  })
})

describe("a host that changes what it passes", () => {
  it("keeps the map, its place and its read when a link is given or dropped", async () => {
    const read = host()
    const { steer, rerender, onController } = await mounted((c) => <ProcessesMap read={read} onController={c} />)
    steer((c) => c.travel("t:LIB-1"))
    const page = document.querySelector("[data-zoom-item]")
    rerender(
      <ProcessesMap read={read} onController={onController} link={({ to, ...rest }) => <a {...rest} href={`https://source.example.com${to}`} />} />,
    )
    expect((await screen.findByRole("link", { name: "Open In Work" })).getAttribute("href")).toBe("https://source.example.com/work/lib-1")
    rerender(<ProcessesMap read={read} onController={onController} />)
    expect(screen.getByRole("link", { name: "Open In Work" }).getAttribute("href")).toBe("/work/lib-1")
    expect(document.querySelector("[data-zoom-item]")).toBe(page)
    expect(read.graph).toHaveBeenCalledOnce()
    expect(onController).toHaveBeenCalledOnce()
  })

  it.each([["a string", "offline", "offline"], ["nothing", null, "The read failed."]])(
    "shows a read rejected with %s, and Retry recovers",
    async (_, reason, shown) => {
      const read = host()
      vi.mocked(read.graph).mockRejectedValueOnce(reason)
      render(<WorkMap read={read} />)
      expect((await screen.findByRole("alert")).textContent).toContain(shown)
      fireEvent.click(screen.getByRole("button", { name: "Retry" }))
      await waitFor(() => expect(trail()).toEqual(["Work"]))
    },
  )

  it.each<[string, () => Promise<PlanGraph>, string]>([
    ["an object with a message", () => Promise.reject({ message: "offline" }), "offline"],
    ["an Error with no words", () => Promise.reject(new Error()), "The read failed."],
    ["a blank string", () => Promise.reject("  "), "The read failed."],
    [
      "a throw before any promise",
      () => {
        throw new Error("no session")
      },
      "no session",
    ],
    ["an Error whose message is null", () => Promise.reject(Object.assign(new Error(), { message: null })), "The read failed."],
    ["an Error whose message is a number", () => Promise.reject(Object.assign(new Error(), { message: 42 })), "The read failed."],
    ["an object whose message is a number", () => Promise.reject({ message: 42 }), "The read failed."],
    [
      "a message that cannot be read",
      () =>
        Promise.reject({
          get message(): string {
            throw new Error("no message")
          },
        }),
      "The read failed.",
    ],
    [
      "a message that can be read only once",
      () => {
        let reads = 0
        return Promise.reject(
          Object.defineProperty(new Error(), "message", {
            get: () => {
              if (reads++) throw new Error("read twice")
              return "offline"
            },
          }),
        )
      },
      "offline",
    ],
    [
      "an object whose prototype cannot be read",
      () =>
        Promise.reject(
          new Proxy(
            { message: "offline" },
            {
              getPrototypeOf: () => {
                throw new Error("no prototype")
              },
            },
          ),
        ),
      "offline",
    ],
    ["a function whose message is a number", () => Promise.reject(Object.assign(() => {}, { message: 42 })), "The read failed."],
    ["a function with a message", () => Promise.reject(Object.assign(() => {}, { message: "offline" })), "offline"],
    ["a bare number", () => Promise.reject(500), "500"],
  ])("keeps the map and shows a later read that fails with %s", async (_, fail, shown) => {
    const read = host()
    const { rerender, onController } = await mounted((c) => <ProcessesMap read={read} onController={c} />)
    vi.mocked(read.graph).mockImplementationOnce(fail)
    rerender(<ProcessesMap read={read} onController={onController} revision={1} />)
    expect((await screen.findByRole("alert")).textContent).toContain(shown)
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy()
    expect(document.querySelector("canvas")).toBeTruthy()
  })

  it("does not bring an old error back for a later revision", async () => {
    const read = host()
    vi.mocked(read.graph).mockRejectedValueOnce(new Error("offline"))
    const { rerender } = render(<WorkMap read={read} />)
    await screen.findByRole("alert")
    fireEvent.click(screen.getByRole("button", { name: "Retry" }))
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull())
    vi.mocked(read.graph).mockImplementation(() => new Promise(() => {}))
    rerender(<WorkMap read={read} revision={1} />)
    await waitFor(() => expect(read.graph).toHaveBeenCalledTimes(3))
    expect(screen.queryByRole("alert")).toBeNull()
  })

  it("goes to a start once a later read holds it, and only once", async () => {
    const read = host()
    const { rerender, steer, onController } = await mounted((c) => <ProcessesMap read={read} onController={c} />)
    const newer = structuredClone(GRAPH)
    newer.tickets.push({ key: "LIB-3", title: "Add a second returns box", state: "todo", jobs: ["library/j1"] })
    let arrive!: (graph: PlanGraph) => void
    vi.mocked(read.graph).mockImplementationOnce(() => new Promise((resolve) => (arrive = resolve)))
    const asked = { read, onController, start: "t:LIB-3", startVisit: "filed" }
    rerender(<ProcessesMap {...asked} revision={1} />)
    expect(trail()).toEqual(["Processes"])
    await act(async () => arrive(newer))
    await waitFor(() => expect(trail().at(-1)).toContain("LIB-3"))
    steer((c) => c.travel("j:library/j1"))
    vi.mocked(read.graph).mockResolvedValue(structuredClone(newer))
    rerender(<ProcessesMap {...asked} revision={2} />)
    await waitFor(() => expect(read.graph).toHaveBeenCalledTimes(3))
    await act(async () => {})
    expect(trail()).toEqual(["Processes", "Lending", "Lend and take back books"])
  })

  it("repaints for Night set on a box around it, and not for that box's other classes", async () => {
    const restyle = vi.spyOn(ZoomController.prototype, "restyle")
    const box = document.body.appendChild(document.createElement("div"))
    render(<WorkMap read={host()} />, { container: box })
    await waitFor(() => expect(trail()).toEqual(["Work"]))
    await act(async () => {})
    restyle.mockClear()
    await act(async () => box.classList.add("open"))
    expect(restyle).not.toHaveBeenCalled()
    await act(async () => box.classList.add("dark"))
    expect(restyle).toHaveBeenCalledOnce()
    box.remove()
  })
})

describe("the controller hooks", () => {
  it("starts at a place, points it out, draws a proposed ticket and keeps the host's slot", async () => {
    const { container, onController, unmount } = await mounted((c) => (
      <ProcessesMap
        read={host()}
        onController={c}
        start="j:library/j1"
        startVisit="1"
        mark="j:library/j1"
        proposed={[{ id: "a", place: "j:library/j1", title: "Add a second returns box" }]}
        slot={{ place: "j:library/j1", content: <p>Host card</p> }}
      />
    ))
    expect(trail()).toEqual(["Processes", "Lending", "Lend and take back books"])
    expect(screen.getByText("Host card").closest("[data-zoom-slot]")).toBeTruthy()
    expect(container.querySelector("[data-zoom-mark]")).toBeTruthy()
    expect(screen.getByRole("group", { name: "Legend" }).textContent).toContain('"New": proposed, not filed')
    unmount()
    expect(onController).toHaveBeenLastCalledWith(null)
  })

  it("reads again for a new revision without losing the place", async () => {
    const read = host()
    const { rerender, steer, onController } = await mounted((c) => <ProcessesMap read={read} onController={c} />)
    steer((c) => c.travel("j:library/j1"))
    const newer = structuredClone(GRAPH)
    newer.tickets.push({ key: "LIB-3", title: "Add a second returns box", state: "todo", jobs: ["library/j1"] })
    vi.mocked(read.graph).mockResolvedValue(newer)
    rerender(<ProcessesMap read={read} onController={onController} revision={1} />)
    await waitFor(() => expect(document.querySelector("[data-zoom-status]")!.textContent).toContain("2 tickets"))
    expect(trail()).toEqual(["Processes", "Lending", "Lend and take back books"])
    expect(read.graph).toHaveBeenCalledTimes(2)
  })

  it("asks the host to drop a decision link once the reader picks a time window", async () => {
    const read = host()
    vi.mocked(read.graph).mockResolvedValue({ ...GRAPH, linked: { decision: "d1", row: "LIB-1" } })
    const leave = vi.fn()
    await mounted((c) => <ProcessesMap read={read} onController={c} linked={{ decision: "d1", visit: "1", leave }} />)
    expect(read.graph).toHaveBeenCalledWith("90", "d1")
    await waitFor(() => expect(trail().at(-1)).toContain("LIB-1"))
    fireEvent.click(screen.getByRole("button", { name: "30 Days" }))
    expect(leave).toHaveBeenCalledOnce()
  })
})
