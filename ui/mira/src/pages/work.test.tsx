import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { afterEach, describe, expect, it, vi } from "vitest"

import { WorkEditConflict, registryApi, type RegistryObject, type WorkItem } from "@/lib/api/registry"

import { processMapApi, type MapDetail } from "@/lib/api/process-map"

import { JobField } from "@/components/dashboard/work-job"
import { Relations, WorkEditor, WorkPage } from "./work"

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

function ticket(fields: Partial<WorkItem>): WorkItem {
  return {
    id: "eng-2",
    kind: "work",
    ticket: "ENG-2",
    title: "Child ticket",
    status_group: "progress",
    status_label: "In Progress",
    priority: 2,
    decision_counts: { by_person: 1, by_agent: 0 },
    blocked: false,
    owner: "",
    ...fields,
  } as WorkItem
}

describe("Relations", () => {
  it("shows each related ticket as a Work list row under its relation kind", () => {
    const doc = { id: "doc_1", kind: "document", title: "Spec", ticket: "", source_url: "" } as RegistryObject
    const { container } = render(
      <MemoryRouter>
        <Relations
          groups={[
            { kind: "Parent", items: [] },
            { kind: "Children", items: [ticket({})] },
            { kind: "Blocked by", items: [ticket({ id: "eng-3", ticket: "ENG-3", status_group: "done", status_label: "Done" })] },
            { kind: "Documents", items: [doc] },
          ]}
          onOpen={() => {}}
        />
      </MemoryRouter>,
    )
    const children = container.querySelector('[data-relation-kind="Children"]')!
    expect(children.textContent).toContain("Children")
    const row = children.querySelector('a[data-work-row="eng-2"]')!
    expect(row.getAttribute("href")).toBe("/work/eng-2")
    expect(row.querySelector('[role="img"][aria-label="In Progress"] svg')).toBeTruthy()
    expect(row.textContent).toContain("ENG-2")
    expect(row.textContent).toContain("1 decision")
    const blocked = container.querySelector('[data-relation-kind="Blocked by"]')!
    expect(blocked.querySelector('[aria-label="Done"]')).toBeTruthy()
    expect(container.querySelector('[data-relation-kind="Parent"]')).toBeNull()
    expect(container.querySelector('[data-relation-kind="Documents"]')!.textContent).toContain("Spec")
  })

  it("says so when there is nothing related", () => {
    render(<Relations groups={[{ kind: "Parent", items: [] }]} onOpen={() => {}} />)
    expect(screen.getByText("No parent, blockers or related work.")).toBeTruthy()
  })
})

describe("WorkEditor", () => {
  const props = { workKey: "eng-1", title: "Title", text: "Old", isLinear: true, onCancel: () => {} }

  it("saves the raw markdown against the text it loaded", async () => {
    const save = vi.spyOn(registryApi, "editWorkText").mockResolvedValue({ work: ticket({}) })
    const onSaved = vi.fn()
    render(<WorkEditor {...props} onSaved={onSaved} />)
    fireEvent.change(screen.getByLabelText("Description (markdown)"), { target: { value: "# New" } })
    fireEvent.click(screen.getByRole("button", { name: "Save" }))
    await waitFor(() => expect(onSaved).toHaveBeenCalled())
    expect(save).toHaveBeenCalledWith("eng-1", { title: "Title", text: "# New", base_title: "Title", base_text: "Old" })
  })

  it("keeps the text and shows the error when Linear refuses", async () => {
    vi.spyOn(registryApi, "editWorkText").mockRejectedValue(new Error("Linear refused the edit: Forbidden"))
    const onSaved = vi.fn()
    render(<WorkEditor {...props} onSaved={onSaved} />)
    fireEvent.change(screen.getByLabelText("Description (markdown)"), { target: { value: "Mine" } })
    fireEvent.click(screen.getByRole("button", { name: "Save" }))
    expect(await screen.findByText("Linear refused the edit: Forbidden")).toBeTruthy()
    expect((screen.getByLabelText("Description (markdown)") as HTMLTextAreaElement).value).toBe("Mine")
    expect(onSaved).not.toHaveBeenCalled()
  })

  it("shows both versions when the text changed, and retries over the new text", async () => {
    const save = vi
      .spyOn(registryApi, "editWorkText")
      .mockRejectedValueOnce(new WorkEditConflict("changed", { title: "Title", text: "Theirs" }))
      .mockResolvedValueOnce({ work: ticket({}) })
    const onSaved = vi.fn()
    render(<WorkEditor {...props} onSaved={onSaved} />)
    fireEvent.change(screen.getByLabelText("Description (markdown)"), { target: { value: "Mine" } })
    fireEvent.click(screen.getByRole("button", { name: "Save" }))
    expect(await screen.findByText(/changed in Linear since you opened the editor/)).toBeTruthy()
    expect(screen.getByText("Theirs")).toBeTruthy()
    fireEvent.click(screen.getByRole("button", { name: "Save mine over it" }))
    await waitFor(() => expect(onSaved).toHaveBeenCalled())
    expect(save).toHaveBeenLastCalledWith("eng-1", { title: "Title", text: "Mine", base_title: "Title", base_text: "Theirs" })
  })
})

// A made-up bakery with one process and two jobs.
const MAP: MapDetail = {
  map: { key: "bakery", name: "Example Bakery", kind: "business", system: "", updated_at: 1 },
  last_import: null,
  variants: [],
  roles: [],
  groups: [{ name: "Core", note: "", order: 0, processes: ["p1"] }],
  gap_rules: [],
  nodes: [
    { id: "p1", kind: "process", ext_id: "Baking", parent: "", title: "Baking", order: 0, group: "Core", note: "", group_order: 0, said_by: "person", confirmed_by: "", confirmed_at: null, system_state: "", system: "" },
    {
      id: "n-j1", kind: "job", ext_id: "j1", parent: "p1", title: "Prepare dough", order: 0, group: "", note: "", group_order: 0,
      said_by: "person", confirmed_by: "", confirmed_at: null, system_state: "", system: "",
      raci: { standard: [], variants: {} }, open_work: 0, decisions: 0, gaps: 0,
    },
  ],
}
const SUMMARY = { key: "bakery", name: "Example Bakery", kind: "business", system: "", updated_at: 1, jobs: 1, roles: 0, variants: 0, open_work: 0, last_import: null }
const COUNTS = { by_status: { progress: 1, review: 0, todo: 0, backlog: 0, done: 0, canceled: 0 }, to_place: 1, total: 1, teams: [], owners: [], repos: [] }

function mountList(maps: (typeof SUMMARY)[]) {
  vi.spyOn(processMapApi, "list").mockResolvedValue(maps)
  vi.spyOn(processMapApi, "get").mockResolvedValue(MAP)
  vi.spyOn(registryApi, "workCounts").mockResolvedValue(COUNTS)
  const page = vi
    .spyOn(registryApi, "workPage")
    .mockResolvedValue({
      items: [ticket({ id: "bk-1", ticket: "BK-1", title: "Order flour", job: { map: "bakery", state: "suggested", job: "j1", title: "Prepare dough", process: "Baking", reason: "Same step" } })],
      total: 1,
    })
  render(
    <MemoryRouter initialEntries={["/work"]}>
      <WorkPage />
    </MemoryRouter>,
  )
  return page
}

describe("Work by job", () => {
  it("is as before when no map is imported", async () => {
    mountList([])
    await screen.findByText("Order flour")
    expect(screen.queryByRole("button", { name: /To place/ })).toBeNull()
    expect(screen.queryByLabelText("Job")).toBeNull()
    expect(screen.getByText("Status", { selector: "b" })).toBeTruthy()
  })

  it("lists tickets to place with their suggestion, and Confirm places one", async () => {
    const page = mountList([SUMMARY])
    const place = vi.spyOn(processMapApi, "placeWork").mockResolvedValue({ state: "placed" })
    fireEvent.click(await screen.findByRole("button", { name: /To place/ }))
    await waitFor(() => expect(page).toHaveBeenLastCalledWith(expect.objectContaining({ placed: "no", map: "bakery", view: "all" })))
    expect(await screen.findByText(/Baking › Prepare dough/)).toBeTruthy()
    expect(screen.getByText(/Same step/)).toBeTruthy()
    const before = page.mock.calls.length
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }))
    await waitFor(() => expect(place).toHaveBeenCalledWith("bk-1", { map: "bakery", job: "j1", state: "placed" }))
    await waitFor(() => expect(page.mock.calls.length).toBeGreaterThan(before))
  })

  it("says so in words when a placement fails", async () => {
    mountList([SUMMARY])
    vi.spyOn(processMapApi, "placeWork").mockRejectedValue(new Error("API error 403: no"))
    fireEvent.click(await screen.findByRole("button", { name: /To place/ }))
    fireEvent.click(await screen.findByRole("button", { name: "Confirm" }))
    expect((await screen.findByRole("alert")).textContent).toContain("403")
  })
})

describe("Job field", () => {
  it("shows the job with who answers for it, and nothing without a map", async () => {
    vi.spyOn(processMapApi, "job").mockResolvedValue({
      map: { key: "bakery", name: "Example Bakery" },
      job: {} as never,
      raci: { standard: [{ role: "Owner", letter: "A", letters: ["A"] }, { role: "Baker", letter: "R", letters: ["R"] }], variants: {}, differs: [] },
      gaps: [], work: [], work_total: 0, work_truncated: false, decisions: [], decisions_total: 0, decisions_truncated: false, refs: [], agent_brief: null,
    })
    const placed = ticket({ placements: [{ map: "bakery", state: "placed", job: "j1", title: "Prepare dough", process: "Baking", activity: "Dough" }] })
    const { container } = render(<dl><JobField item={placed} onChanged={() => {}} /></dl>)
    expect(await screen.findByText(/Accountable: Owner/)).toBeTruthy()
    expect(container.textContent).toContain("Baking › Dough › Prepare dough")
    expect(container.textContent).toContain("Responsible: Baker")
    cleanup()
    const none = render(<dl><JobField item={ticket({})} onChanged={() => {}} /></dl>)
    expect(none.container.textContent).toBe("")
  })

  it("shows a map read failure beside the job and retries it", async () => {
    const get = vi.spyOn(processMapApi, "get").mockRejectedValueOnce(new Error("map down"))
    vi.spyOn(processMapApi, "job").mockResolvedValue(null as never)
    const unplaced = ticket({ placements: [{ map: "bakery", state: "unplaced" }] })
    render(<dl><JobField item={unplaced} onChanged={() => {}} /></dl>)
    expect((await screen.findByRole("alert")).textContent).toContain("map down")
    get.mockResolvedValue({ nodes: [], groups: [] } as unknown as MapDetail)
    fireEvent.click(screen.getByRole("button", { name: "Retry" }))
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull())
  })

  it("shows a failed role load and retries it", async () => {
    const job = vi.spyOn(processMapApi, "job").mockRejectedValueOnce(new Error("roles down"))
    vi.spyOn(processMapApi, "get").mockResolvedValue({ nodes: [], groups: [] } as unknown as MapDetail)
    const placed = ticket({ placements: [{ map: "bakery", state: "placed", job: "j1", title: "Prepare dough", process: "Baking", activity: "Dough" }] })
    render(<dl><JobField item={placed} onChanged={() => {}} /></dl>)
    expect((await screen.findByRole("alert")).textContent).toContain("roles down")
    job.mockResolvedValue(null as never)
    fireEvent.click(screen.getByRole("button", { name: "Retry" }))
    await waitFor(() => expect(job).toHaveBeenCalledTimes(2))
  })

  it("sends one placement while one is in flight and keeps Change disabled", async () => {
    vi.spyOn(processMapApi, "job").mockResolvedValue(null as never)
    vi.spyOn(processMapApi, "get").mockResolvedValue({ nodes: [], groups: [] } as unknown as MapDetail)
    let finish: () => void = () => {}
    const place = vi.spyOn(processMapApi, "placeWork").mockReturnValue(new Promise((r) => (finish = () => r({} as never))))
    const placed = ticket({ placements: [{ map: "bakery", state: "placed", job: "j1", title: "Prepare dough", process: "Baking", activity: "Dough" }] })
    render(<dl><JobField item={placed} onChanged={() => {}} /></dl>)
    const none = await screen.findByRole("button", { name: "Serves no job" })
    fireEvent.click(none)
    fireEvent.click(none)
    expect(place).toHaveBeenCalledTimes(1)
    expect((screen.getByRole("button", { name: "Change" }) as HTMLButtonElement).disabled).toBe(true)
    finish()
  })
})
