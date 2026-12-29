import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { afterEach, describe, expect, it, vi } from "vitest"

import { processMapApi, type JobDetail, type MapDetail, type MapJobNode } from "@/lib/api/process-map"

import { MapPage, Letters } from "./map"
import { differingRoles, flowOf, jobRaci, lettersFor } from "./map-model"

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

function job(id: string, parent: string, title: string, over: Partial<MapJobNode> = {}): MapJobNode {
  return {
    id: `n-${id}`, kind: "job", ext_id: id, parent, title, order: 0, group: "", note: "", group_order: 0,
    said_by: "person", confirmed_by: "", confirmed_at: null, system_state: "live", system: "",
    raci: { standard: [{ role: "Baker", letter: "R" }, { role: "Owner", letter: "A" }], variants: {} },
    open_work: 0, decisions: 0, gaps: 0, ...over,
  }
}

// A made-up bakery.
const MAP: MapDetail = {
  map: { key: "bakery", name: "Example Bakery", kind: "business", system: "BakeOS", updated_at: 1 },
  last_import: { actor: "admin", at: 1, counts: {}, file_sha256: "x" },
  variants: ["North", "South"],
  roles: [
    { id: "r1", name: "Owner", group: "Management", people: 1 },
    { id: "r2", name: "Baker", group: "Kitchen", people: 4 },
  ],
  groups: [{ name: "Make", note: "Turn flour into bread", order: 0, processes: ["p1"] }],
  nodes: [
    { id: "p1", kind: "process", ext_id: "p1", parent: "", title: "Baking", order: 0, group: "Make", note: "", group_order: 0, said_by: "person", confirmed_by: "", confirmed_at: null, system_state: "", system: "" },
    { id: "a1", kind: "activity", ext_id: "a1", parent: "p1", title: "Prepare dough", order: 0, group: "", note: "", group_order: 0, said_by: "person", confirmed_by: "", confirmed_at: null, system_state: "", system: "" },
    job("j1", "a1", "Mix the dough", {
      open_work: 4, decisions: 2,
      raci: { standard: [{ role: "Baker", letter: "R" }, { role: "Owner", letter: "A" }], variants: { North: [{ role: "Baker", letter: "-" }, { role: "Owner", letter: "R" }] } },
    }),
    job("j2", "a1", "Proof the dough", { said_by: "agent", gaps: 1, raci: { standard: [], variants: {} } }),
  ],
  gap_rules: [{ rule: "no_roles", label: "A job with no RACI line" }],
}

const DETAIL: JobDetail = {
  map: { key: "bakery", name: "Example Bakery" },
  job: { ...(MAP.nodes[3] as MapJobNode), context: [{ kind: "activity", title: "Prepare dough" }, { kind: "process", title: "Baking" }] },
  raci: { standard: [], variants: {}, differs: [] },
  gaps: [{ rule: "no_roles", variant: "" }],
  work: [{ id: "w1", ticket: "BK-1", title: "Buy flour", status: "open" }],
  work_total: 1,
  work_truncated: false,
  decisions: [],
  decisions_total: 0,
  decisions_truncated: false,
  refs: [],
  agent_brief: "job: Proof the dough",
}

function mount(url = "/map?show=map") {
  vi.spyOn(processMapApi, "list").mockResolvedValue([
    { key: "bakery", name: "Example Bakery", kind: "business", system: "BakeOS", updated_at: 1, jobs: 2, roles: 2, variants: 2, open_work: 4, last_import: null },
  ])
  vi.spyOn(processMapApi, "get").mockResolvedValue(MAP)
  vi.spyOn(processMapApi, "job").mockResolvedValue(DETAIL)
  vi.spyOn(processMapApi, "gaps").mockResolvedValue({
    map: { key: "bakery", name: "Example Bakery" },
    rules: [{ rule: "no_roles", label: "A job with no RACI line", jobs: 1 }],
    jobs_with_gaps: 1,
    work_on_no_job: { total: 3, items: [], truncated: false },
    decisions_on_no_job: { total: 0, items: [], truncated: false },
  })
  return render(<MemoryRouter initialEntries={[url]}><MapPage /></MemoryRouter>)
}

describe("map model", () => {
  it("holds letters as a list and applies a brand's differences", () => {
    expect(lettersFor([{ role: "A", letter: "R" }, { role: "A", letter: "A" }]).get("A")).toEqual(["A", "R"])
    const raci = MAP.nodes[2] as MapJobNode
    expect(jobRaci(raci.raci, "").get("Baker")).toEqual(["R"])
    const north = jobRaci(raci.raci, "North")
    expect(north.has("Baker")).toBe(false)
    expect(north.get("Owner")).toEqual(["R"])
  })
  it("reads `letters` when the API sends them and falls back to `letter`", () => {
    const both = { role: "Owner", letter: "A", letters: ["R", "A"] }
    expect(lettersFor([both, { role: "Baker", letter: "-", letters: [] }]).get("Owner")).toEqual(["A", "R"])
    expect(lettersFor([{ role: "Baker", letter: "-", letters: [] }]).has("Baker")).toBe(false)
    const raci = { standard: [{ role: "Baker", letter: "R" }], variants: { North: [both, { role: "Baker", letter: "-", letters: [] }] } }
    const north = jobRaci(raci, "North")
    expect(north.get("Owner")).toEqual(["A", "R"])
    expect(north.has("Baker")).toBe(false)
  })
  it("treats a brand named like an inherited property as the standard", () => {
    const raci = MAP.nodes[2] as MapJobNode
    expect(jobRaci(raci.raci, "constructor").get("Baker")).toEqual(["R"])
    expect(differingRoles(raci.raci, "toString").size).toBe(0)
  })
  it("keeps same-title activities apart and keeps job order", () => {
    const m: MapDetail = {
      ...MAP,
      nodes: [
        MAP.nodes[0],
        { ...(MAP.nodes[1] as object), id: "a1", title: "Prep" } as MapDetail["nodes"][number],
        { ...(MAP.nodes[1] as object), id: "a2", title: "Prep" } as MapDetail["nodes"][number],
        job("x1", "a1", "One"), job("x2", "a2", "Two"), job("x3", "a1", "Three"),
      ],
    }
    const acts = flowOf(m)[0].processes[0].activities
    expect(acts.map((a) => a.jobs.map((j) => j.ext_id))).toEqual([["x1", "x3"], ["x2"]])
  })
  it("rejects dot-only ids before building a URL", async () => {
    await expect(processMapApi.get("..")).rejects.toThrow()
    await expect(processMapApi.job("bakery", ".")).rejects.toThrow()
    await expect(processMapApi.gaps("..")).rejects.toThrow()
    await expect(processMapApi.confirmJob("bakery", "..")).rejects.toThrow()
  })
  it("renders several letters in one cell", () => {
    const { container } = render(<Letters letters={["A", "R"]} />)
    expect(container.querySelector('[data-letters="AR"]')!.children).toHaveLength(2)
  })
})

describe("MapPage", () => {
  it("shows the empty state when no map is imported", async () => {
    vi.spyOn(processMapApi, "list").mockResolvedValue([])
    render(<MemoryRouter initialEntries={["/map?show=map"]}><MapPage /></MemoryRouter>)
    expect(await screen.findByText("No map imported yet")).toBeTruthy()
  })

  it("shows cards by flow and opens a process", async () => {
    const { container } = mount()
    const card = await screen.findByRole("button", { name: /Baking/ })
    expect(card.textContent).toContain("2")
    fireEvent.click(card)
    expect(await screen.findByText("Prepare dough")).toBeTruthy()
    expect(container.querySelector('[data-job="j1"]')).toBeTruthy()
  })

  it("opens the job panel, with the confirm button for an agent's job", async () => {
    mount("/map?open=p1")
    fireEvent.click(await screen.findByText("Proof the dough"))
    const panel = await waitFor(() => {
      const el = document.querySelector('[data-job-panel="j2"]')
      if (!el) throw new Error("no panel yet")
      return el
    })
    expect(within(panel as HTMLElement).getByText("Confirm as mine")).toBeTruthy()
    expect(within(panel as HTMLElement).getByText("A job with no RACI line")).toBeTruthy()
    expect(within(panel as HTMLElement).getByText("BK-1")).toBeTruthy()
  })

  it("confirms a job through the API", async () => {
    const confirm = vi.spyOn(processMapApi, "confirmJob").mockResolvedValue({ confirmed: true, changed: true })
    mount("/map?job=j2")
    fireEvent.click(await screen.findByText("Confirm as mine"))
    await waitFor(() => expect(confirm).toHaveBeenCalledWith("bakery", "j2"))
  })

  it("shows the RACI grid and switches brand", async () => {
    const { container } = mount("/map?view=grid")
    await screen.findByText("Mix the dough")
    const cell = () => container.querySelector('tr[data-job="j1"] td[data-role="Baker"]')!
    expect(cell().querySelector('[data-letters="R"]')).toBeTruthy()
    fireEvent.change(screen.getByLabelText("Brand"), { target: { value: "North" } })
    await waitFor(() => expect(cell().querySelector("[data-letters]")).toBeNull())
    expect(container.querySelector('tr[data-job="j1"] td[data-role="Owner"] [data-letters="R"]')).toBeTruthy()
  })

  it("leaves the grid when the arrangement changes, not on a re-click", async () => {
    const { container } = mount("/map?view=grid")
    await screen.findByText("Mix the dough")
    fireEvent.click(screen.getByRole("button", { name: "By flow" }))
    expect(container.querySelector("[data-raci-grid]")).toBeTruthy()
    fireEvent.click(screen.getByRole("button", { name: "By role" }))
    await waitFor(() => expect(container.querySelector("[data-raci-grid]")).toBeNull())
  })

  it("shows an agent-said job's title in its grid row, beside the marker", async () => {
    const { container } = mount("/map?view=grid")
    const row = (await screen.findByText("Proof the dough")).closest("tr")!
    expect(row.getAttribute("data-job")).toBe("j2")
    expect(row.querySelector('[title="Said by an agent"]')).toBeTruthy()
    expect(row.querySelector("td")!.textContent).toBe("Proof the dough")
    expect(container.querySelector("tr[data-job=j2] td button")!.className).not.toMatch(/truncate/)
  })

  it("shows the color selector only over flow cards", async () => {
    mount("/map?view=grid")
    await screen.findByText("Mix the dough")
    expect(screen.queryByLabelText("Color the map by")).toBeNull()
    cleanup()
    mount()
    expect(await screen.findByLabelText("Color the map by")).toBeTruthy()
  })

  it("shows gap coloring on flow cards from the gaps panel, even from the grid", async () => {
    mount("/map?view=grid&panel=gaps")
    fireEvent.click(await screen.findByText("A job with no RACI line"))
    const sel = (await screen.findByLabelText("Color the map by")) as HTMLSelectElement
    expect(sel.value).toBe("gap")
  })

  it("applies the job search to role cards", async () => {
    const { container } = mount("/map?by=role&q=zzz")
    expect(await screen.findByText("No job matches this search.")).toBeTruthy()
    expect(container.querySelector("[data-role-card]")).toBeNull()
  })

  it("opens the first map for a link to a map that is not listed", async () => {
    mount("/map?map=gone")
    await screen.findByText("Example Bakery", { exact: false })
    expect(processMapApi.get).toHaveBeenCalledWith("bakery")
    expect(processMapApi.get).not.toHaveBeenCalledWith("gone")
  })

  it("shows the true totals of a job whose lists are cut", async () => {
    mount("/map?job=j2")
    vi.spyOn(processMapApi, "job").mockResolvedValue({ ...DETAIL, work_total: 1234, work_truncated: true })
    expect((await screen.findByRole("heading", { name: /^Work/ })).textContent).toBe("Work 1,234 · showing 1")
    expect(screen.getByRole("heading", { name: /^Decisions/ }).textContent).toBe("Decisions 0")
  })

  it("does not confirm twice while the job reloads", async () => {
    const confirm = vi.spyOn(processMapApi, "confirmJob").mockResolvedValue({ confirmed: true, changed: true })
    mount("/map?job=j2")
    const btn = await screen.findByText("Confirm as mine")
    fireEvent.click(btn)
    await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1))
    fireEvent.click(btn)
    expect(confirm).toHaveBeenCalledTimes(1)
  })

  it("lists roles by group and colors the map by a chosen role", async () => {
    const { container } = mount("/map?by=role")
    fireEvent.click(await screen.findByRole("button", { name: /Baker/ }))
    await screen.findByText("Baker ✕")
    expect(container.querySelector("[data-role-card]")).toBeNull()
  })

  it("offers four colorings and the gaps panel", async () => {
    mount()
    const sel = (await screen.findByLabelText("Color the map by")) as HTMLSelectElement
    expect([...sel.options].map((o) => o.value)).toEqual(["work", "dec", "gap", "sys"])
    fireEvent.click(screen.getByRole("button", { name: /1 jobs with a gap/ }))
    expect(await screen.findByText("Decisions that reach no job")).toBeTruthy()
    expect(screen.getByText("Work on no job of this map")).toBeTruthy()
  })
})
