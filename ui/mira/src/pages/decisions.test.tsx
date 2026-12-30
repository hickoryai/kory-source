import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { processMapApi, type MapSummary } from "@/lib/api/process-map"
import { registryApi, type DecisionJob, type HeldScope, type RegistryObject } from "@/lib/api/registry"

import { DecisionDetail } from "@/components/dashboard/decision-detail"

import { DecisionsPage } from "./decisions"

const account = vi.hoisted(() => ({ id: 1, admin: true }))
vi.mock("@/lib/auth", () => ({
  useAuth: () => ({ user: { id: account.id, username: "example-user", is_admin: account.admin } }),
}))

afterEach(() => {
  account.id = 1
  account.admin = true
  cleanup()
  vi.restoreAllMocks()
})

// A made-up bakery.
const DECISIONS = [
  { id: "dec_1", kind: "decision", title: "Proof the dough twice", status: "recorded", ticket: "BAK-1", repo: "example/bakery", scope: "personal", created_at: 1, confidence: 0.9, summary: "x", body: "x", anchors: [], concepts: [] },
  { id: "dec_2", kind: "decision", title: "Close at nine", status: "recorded", ticket: "", repo: "example/bakery", scope: "org", created_at: 2, confidence: 0.9, summary: "x", body: "x", anchors: [], concepts: [] },
] as unknown as RegistryObject[]

const JOB: DecisionJob = {
  map: { key: "bakery", name: "Example Bakery" },
  job: { id: "n-j1", ext_id: "j1", title: "Mix the dough" },
  context: [{ kind: "activity", title: "Prepare dough" }, { kind: "process", title: "Baking" }],
  accountable: ["Owner"],
  ticket: "BAK-1",
}

function setup(maps: boolean) {
  const decisions = vi
    .spyOn(registryApi, "decisions")
    .mockResolvedValue({ items: DECISIONS, total: 2 } as never)
  vi.spyOn(registryApi, "decisionCounts").mockResolvedValue({
    by_status: {}, recorded: 2, by_person: 2, by_agent: 0, superseded: 0, open_conflicts: 0, repos: [],
    ...(maps ? { on_job: 1, off_job: 1 } : {}),
  })
  const jobs = vi
    .spyOn(registryApi, "decisionJobs")
    .mockResolvedValue({ dec_1: [JOB], dec_2: [] })
  vi.spyOn(registryApi, "detail").mockResolvedValue({ ...DECISIONS[0], anchors: [] } as never)
  vi.spyOn(registryApi, "chain").mockResolvedValue([])
  vi.spyOn(processMapApi, "list").mockResolvedValue(
    maps ? ([{ key: "bakery", name: "Example Bakery" }] as MapSummary[]) : [],
  )
  const ui = () => (
    <MemoryRouter initialEntries={["/decisions/dec_1"]}>
      <DecisionsPage />
    </MemoryRouter>
  )
  const view = render(ui())
  return { decisions, jobs, view, ui }
}

describe("Show in the zoom view", () => {
  const link = () => screen.queryByRole("link", { name: "Show in the zoom view" })

  it("links a decision with a ticket to the zoom view", async () => {
    setup(true)
    await waitFor(() => expect(link()?.getAttribute("href")).toBe("/map?show=zoom&decision=dec_1"))
  })

  it("links one tied to a ticket only by a link, and not one with no ticket", async () => {
    const show = async (relationships: unknown[]) => {
      vi.spyOn(registryApi, "detail").mockResolvedValue({ ...DECISIONS[1], anchors: [], relationships } as never)
      vi.spyOn(registryApi, "chain").mockResolvedValue([])
      render(<MemoryRouter><DecisionDetail objectId="dec_2" isAdmin={false} onChanged={() => {}} zoomLink /></MemoryRouter>)
      await screen.findByText("Not anchored to code yet.")
    }
    await show([{ type: "records", source_id: "bak-2", target_id: "dec_2", status: "withdrawn" }])
    expect(link()).toBeNull()
    cleanup()
    await show([{ type: "records", source_id: "bak-2", target_id: "dec_2", status: "active" }])
    expect(link()?.getAttribute("href")).toBe("/map?show=zoom&decision=dec_2")
  })

  it("has no link where no map is imported", async () => {
    setup(false)
    await screen.findByText("Not anchored to code yet.")
    expect(link()).toBeNull()
  })
})

describe("Decisions by job", () => {
  it("hides every map control when no map is imported", async () => {
    const { jobs, decisions } = setup(false)
    await screen.findAllByText("Proof the dough twice")
    await waitFor(() => expect(decisions).toHaveBeenCalled())
    expect(screen.queryByText("On a job")).toBeNull()
    expect(screen.queryByText("Not on a job yet")).toBeNull()
    expect(screen.queryByLabelText("Job")).toBeNull()
    expect(screen.queryByText("Where it sits on the map")).toBeNull()
    expect(screen.queryByRole("columnheader", { name: "Job" })).toBeNull()
    expect(jobs).not.toHaveBeenCalled()
    expect(decisions.mock.calls[0][0].job).toBeUndefined()
  })

  it("shows the tiles, the Job column and the panel block when a map exists", async () => {
    setup(true)
    expect(await screen.findByRole("columnheader", { name: "Job" })).toBeTruthy()
    expect(screen.getAllByText("On a job").length).toBeGreaterThan(0)
    expect(screen.getAllByText("Not on a job yet").length).toBeGreaterThan(0)
    expect(screen.getByLabelText("Job")).toBeTruthy()
    expect(await screen.findByText("Where it sits on the map")).toBeTruthy()
    expect(screen.getAllByText("Mix the dough").length).toBeGreaterThan(1)
    expect(screen.getByText("keeps this decision true")).toBeTruthy()
    expect(screen.getByText("Reached through BAK-1.")).toBeTruthy()
    const link = screen.getAllByRole("link", { name: "Mix the dough" })[0]
    expect(link.getAttribute("href")).toBe("/map?map=bakery&job=j1")
  })

  it("filters by job when a tile is chosen", async () => {
    const { decisions } = setup(true)
    await screen.findAllByText("Proof the dough twice")
    fireEvent.click(screen.getByRole("button", { name: /^1On a job$/ }))
    await waitFor(() => expect(decisions.mock.calls.at(-1)![0].job).toBe("on"))
    fireEvent.click(screen.getByRole("button", { name: /^1Not on a job yet$/ }))
    await waitFor(() => expect(decisions.mock.calls.at(-1)![0].job).toBe("off"))
  })

  it("shows a failed job lookup instead of a loading mark", async () => {
    const { jobs } = setup(true)
    jobs.mockReset()
    cleanup()
    jobs.mockRejectedValue(new Error("jobs failed"))
    render(
      <MemoryRouter initialEntries={["/decisions/dec_1"]}>
        <DecisionsPage />
      </MemoryRouter>,
    )
    expect((await screen.findAllByText("jobs failed")).length).toBeGreaterThan(0)
    expect(screen.queryByText("Loading…")).toBeNull()
  })

  it("reads an id the map omits as not on a job yet", async () => {
    const { jobs } = setup(true)
    jobs.mockReset()
    cleanup()
    jobs.mockResolvedValue({ dec_1: [JOB] })
    render(
      <MemoryRouter initialEntries={["/decisions/dec_1"]}>
        <DecisionsPage />
      </MemoryRouter>,
    )
    await screen.findAllByText("Mix the dough")
    await waitFor(() => expect(screen.getAllByText("Not on a job yet").length).toBeGreaterThan(2))
    expect(screen.queryByText("…")).toBeNull()
  })

  it("drops another account's placements when the signed-in account changes", async () => {
    const { jobs, view, ui } = setup(true)
    await screen.findAllByText("Mix the dough")
    jobs.mockResolvedValue({ dec_1: [], dec_2: [] })
    account.id = 2
    view.rerender(ui())
    await waitFor(() => expect(jobs.mock.calls.length).toBeGreaterThan(1))
    await waitFor(() => expect(screen.queryAllByText("Mix the dough").length).toBe(0))
    expect(jobs.mock.calls.length).toBeGreaterThan(1)
  })

  it("clears the chosen job when the signed-in account changes", async () => {
    const { decisions, view, ui } = setup(true)
    await screen.findAllByText("Proof the dough twice")
    fireEvent.click(screen.getByRole("button", { name: /^1On a job$/ }))
    await waitFor(() => expect(decisions.mock.calls.at(-1)![0].job).toBe("on"))
    const before = decisions.mock.calls.length
    account.id = 2
    view.rerender(ui())
    await waitFor(() => expect(decisions.mock.calls.length).toBeGreaterThan(before))
    // No request for the new account carries the old account's job.
    expect(decisions.mock.calls.slice(before).every(([q]) => q.job === undefined)).toBe(true)
    expect(screen.getByLabelText("Job").textContent).toBe("Any job")
  })
})

describe("Retire", () => {
  it.each([true, false])("follows the server's answer for a person who is no admin: %s", async (mine) => {
    account.admin = false
    setup(false)
    vi.spyOn(registryApi, "detail").mockResolvedValue({
      ...DECISIONS[0],
      can_retire: mine,
    } as never)
    const batch = vi
      .spyOn(registryApi, "batchDecision")
      .mockResolvedValue({ results: [{ id: "dec_1", ok: true }], succeeded: 1, failed: 0 } as never)
    await screen.findByText("Not anchored to code yet.")
    expect(screen.queryByRole("button", { name: "Confirm as mine" })).toBeNull()
    const retire = screen.queryByRole("button", { name: "Retire" })
    if (!mine) {
      expect(retire).toBeNull()
      return
    }
    fireEvent.click(retire!)
    await waitFor(() => expect(batch).toHaveBeenCalledWith(["dec_1"], "retire"))
  })
})

describe("Decision scope", () => {
  // jsdom has no layout, and the open list scrolls its choice into view.
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn()
  })

  const choose = async (label: string, option: string) => {
    fireEvent.keyDown(screen.getByLabelText(label), { key: "Enter" })
    fireEvent.click(await screen.findByRole("option", { name: option }))
  }

  it("labels each decision and filters by scope", async () => {
    const { decisions } = setup(false)
    await screen.findAllByText("Proof the dough twice")
    expect(screen.getByRole("columnheader", { name: "Scope" })).toBeTruthy()
    // Both list layouts and the open panel.
    expect(screen.getAllByText("Personal")).toHaveLength(3)
    expect(screen.getAllByText("Organization")).toHaveLength(2)
    await choose("Scope", "Personal")
    await waitFor(() => expect(decisions.mock.calls.at(-1)![0].scope).toBe("personal"))
    await choose("Scope", "Any scope")
    await waitFor(() => expect(decisions.mock.calls.at(-1)![0].scope).toBeUndefined())
  })

  it("corrects a scope only on the button, and only for those who may", async () => {
    const { decisions } = setup(false)
    await screen.findByText("Not anchored to code yet.")
    expect(screen.queryByLabelText("Decision scope")).toBeNull()
    cleanup()
    vi.mocked(registryApi.detail).mockResolvedValue({ ...DECISIONS[0], can_set_scope: true } as never)
    const setScope = vi.spyOn(registryApi, "setScope").mockResolvedValue(DECISIONS[0])
    render(
      <MemoryRouter initialEntries={["/decisions/dec_1"]}>
        <DecisionsPage />
      </MemoryRouter>,
    )
    await screen.findByLabelText("Decision scope")
    const save = screen.getByRole("button", { name: "Change scope" })
    expect(save).toHaveProperty("disabled", true)
    await choose("Decision scope", "Organization")
    expect(setScope).not.toHaveBeenCalled()
    const reads = decisions.mock.calls.length
    fireEvent.click(save)
    await waitFor(() => expect(setScope).toHaveBeenCalledWith("dec_1", "org"))
    await waitFor(() => expect(decisions.mock.calls.length).toBeGreaterThan(reads))
  })

  it("forgets an unsaved choice when another decision or a new saved scope is shown", async () => {
    // The row's own fields keep the control on screen while the next record loads.
    const may = (row: RegistryObject) => ({ ...row, can_set_scope: true }) as RegistryObject
    const [mine, ours] = DECISIONS.map(may)
    const detail = vi.spyOn(registryApi, "detail").mockResolvedValue(mine as never)
    vi.spyOn(registryApi, "chain").mockResolvedValue([])
    const panel = (obj: RegistryObject) => (
      <MemoryRouter>
        <DecisionDetail objectId={obj.id} preview={{ userId: 1, obj }} isAdmin onChanged={() => {}} />
      </MemoryRouter>
    )
    const { rerender } = render(panel(mine))
    await screen.findByText("Not anchored to code yet.")
    await choose("Decision scope", "Organization")
    expect(screen.getByRole("button", { name: "Change scope" })).toHaveProperty("disabled", false)

    const other = { ...mine, id: "dec_3" }
    detail.mockResolvedValue(other as never)
    rerender(panel(other))
    expect(screen.getByLabelText("Decision scope").textContent).toBe("Personal")
    expect(screen.getByRole("button", { name: "Change scope" })).toHaveProperty("disabled", true)

    // The record arrives with another saved scope than the row showed.
    detail.mockResolvedValue({ ...ours, id: "dec_4" } as never)
    rerender(panel({ ...mine, id: "dec_4" }))
    await screen.findByText("Not anchored to code yet.")
    expect(screen.getByLabelText("Decision scope").textContent).toBe("Organization")
    expect(screen.getByRole("button", { name: "Change scope" })).toHaveProperty("disabled", true)
  })

  it("does not show an answered scope question when returning to a decision", async () => {
    const mine = { ...DECISIONS[0], can_set_scope: true }
    const other = DECISIONS[1]
    const held: HeldScope = { id: "chl_example", scope: "org", challenge: "ask_person", changes: [] }
    vi.spyOn(registryApi, "detail").mockImplementation(async (id) => ({
      ...(id === mine.id ? mine : other),
      anchors: [],
      concepts: [],
      relationships: [],
    }))
    vi.spyOn(registryApi, "chain").mockResolvedValue([])
    const lookup = vi.spyOn(registryApi, "scopeQuestion").mockResolvedValue({ held: null })
    vi.spyOn(registryApi, "setScope").mockResolvedValue({ held })
    const answer = vi.spyOn(registryApi, "answerScopeQuestion").mockResolvedValue({ saved: false })
    const onChanged = vi.fn()
    const panel = (obj: RegistryObject) => (
      <MemoryRouter>
        <DecisionDetail objectId={obj.id} preview={{ userId: 1, obj }} isAdmin onChanged={onChanged} />
      </MemoryRouter>
    )
    const { rerender } = render(panel(mine))
    await screen.findByText("Not anchored to code yet.")
    lookup.mockResolvedValue({ held })
    await choose("Decision scope", "Organization")
    fireEvent.click(screen.getByRole("button", { name: "Change scope" }))
    fireEvent.click(await screen.findByRole("button", { name: "Keep it Personal" }))
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1))
    expect(answer).toHaveBeenCalledWith(mine.id, held.id, "keep")

    lookup.mockImplementation(() => new Promise(() => {}))
    rerender(panel(other))
    rerender(panel(mine))
    await screen.findByText("Not anchored to code yet.")
    expect(screen.queryByRole("button", { name: "Keep it Personal" })).toBeNull()
    expect(screen.queryByText(/Not shared\./)).toBeNull()
  })

  it("does not offer Repository for a decision with no repository", async () => {
    setup(false)
    cleanup()
    vi.mocked(registryApi.detail).mockResolvedValue({ ...DECISIONS[0], repo: "", can_set_scope: true } as never)
    render(
      <MemoryRouter initialEntries={["/decisions/dec_1"]}>
        <DecisionsPage />
      </MemoryRouter>,
    )
    fireEvent.keyDown(await screen.findByLabelText("Decision scope"), { key: "Enter" })
    const option = await screen.findByRole("option", { name: "Repository" })
    expect(option.getAttribute("aria-disabled")).toBe("true")
  })
})
