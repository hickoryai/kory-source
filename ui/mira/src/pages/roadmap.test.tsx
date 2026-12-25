import { cleanup, fireEvent, render, screen, within } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { afterEach, describe, expect, it, vi } from "vitest"

import { navGroups } from "@/components/dashboard/nav"
import { roadmapApi, type Group, type Initiative, type Item, type Overview, type Today } from "@/lib/api/roadmap"

import { RoadmapPage } from "./roadmap"
import { amount, needCount, shortDay, weekLines } from "./roadmap-model"

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

// A made-up library.
const ITEM: Item = {
  key: "cp-cards", kind: "checkpoint", title: "Cards printed", exit: "", initiative: { key: "desk", name: "Quick front desk" },
  milestone: null, owner: null, date: "2031-04-25", plan_date: "2031-04-25", proposed: true, state: "to_come", word: "To come",
  late_days: 0, unused_days: 0, stale: false, brief: "none", user_test: "no", last_proof: null, shipped_on: null, parts_ready: 2,
}

const DESK: Initiative = {
  key: "desk", name: "Quick front desk", goal: "Nobody queues at a desk", parent: "lending", owner: null,
  track: { word: "Behind", fact: "1 late, 3 days" }, target: { word: "No measure", fact: "nothing proves the goal" },
  track_rank: 2, target_rank: 3, starts_on: "2031-02-03", ends_on: "2032-01-30", measure: null,
  counts: { total: 1, due: 0, due_in_use: 0, late: 0, states: { to_come: 1, briefed: 0, building: 0, shipped: 0, in_use: 0, met: 0 } },
  steps: [{ key: "cp-cards", state: "to_come", word: "To come", date: "2031-04-25" }],
  next: ITEM, changes: [], agents_working: 0,
}

const GROUP: Group = { ...DESK, key: "lending", name: "Easy borrowing", parent: null, initiatives: [DESK] }

const HEAD = {
  roadmap: { key: "library", name: "River Libraries", starts_on: "2031-02-03" },
  as_of: "2031-04-20",
  started: true,
  people: [{ id: "pat", name: "Pat" }],
}

const OVER: Overview = {
  ...HEAD,
  person: null,
  answers: {
    goals: { on_target: 0, measured: 0, below: 0, not_started: 0, total: 1, no_measure: 1 },
    pace: { on_track: 0, behind: 1, off_track: 0, not_started: 0, total: 1 },
    due_in_use: { in_use: 0, due: 0, late: 0, briefs_to_approve: 0, new_this_week: null },
    next_milestone: null,
    launch: null,
  },
  changes: { since: "2031-04-18", available: false, rows: [] },
  timeline: [],
  year: {
    from: "2031-02-01", to: "2031-09-30", items: 1,
    months: [{ from: "2031-04-01", to: "2031-04-30", due: 1, in_use: 0 }],
    used: [{ on: "2031-04-20", in_use: 0 }],
    planned: [{ on: "2031-04-20", due: 0 }],
  },
  groups: [GROUP],
  fleets: [],
}

const TODAY: Today = {
  ...HEAD,
  person: null,
  needs_you: [
    { type: "No owner", title: "Quick front desk", detail: "nobody is accountable", age_days: 76, owner: null, item_kind: null, initiative: "desk" },
  ],
  changes: OVER.changes,
  next_7_days: [ITEM],
  next_7_days_milestones: [],
  later: [],
}

function mount(url = "/roadmap", roadmaps = [{ key: "library", name: "River Libraries", starts_on: "2031-02-03" }]) {
  vi.spyOn(roadmapApi, "list").mockResolvedValue(roadmaps)
  vi.spyOn(roadmapApi, "overview").mockResolvedValue(OVER)
  const today = vi.spyOn(roadmapApi, "today").mockResolvedValue(TODAY)
  const list = vi.spyOn(roadmapApi, "initiatives").mockResolvedValue({
    ...HEAD,
    counts: { all: 1, needs: 1, behind: 1, below: 0, no_owner: 1 },
    owners: [{ id: "pat", name: "Pat", count: 0 }],
    groups: [GROUP],
  })
  render(
    <MemoryRouter initialEntries={[url]}>
      <RoadmapPage />
    </MemoryRouter>,
  )
  return { today, list }
}

describe("Roadmap words", () => {
  it("writes counts, days and amounts as the views show them", () => {
    expect(needCount("Late", 1)).toBe("1 late")
    expect(needCount("Decision due", 1)).toBe("1 decision due")
    expect(needCount("No proof", 1)).toBe("1 without proof")
    expect(shortDay("2031-04-20", "2031-04-20")).toBe("Today")
    expect(shortDay("2031-04-25", "2031-04-20")).toBe("Fri Apr 25")
    expect(amount(1.25, "$k")).toBe("$1.3k")
    expect(weekLines([])).toEqual([])
  })
})

describe("Roadmap", () => {
  it("is the first entry of the Plan group, above the Map", () => {
    const plan = navGroups.find((g) => g.label === "Plan")
    expect(plan?.items.slice(0, 2).map((i) => i.label)).toEqual(["Roadmap", "Map"])
  })

  it("says so when no roadmap is loaded", async () => {
    mount("/roadmap", [])
    expect(await screen.findByText("No roadmap is loaded yet")).toBeTruthy()
  })

  it("shows Today, the table and plain words for what is missing", async () => {
    mount()
    expect(await screen.findByText("Needs you today")).toBeTruthy()
    expect(screen.getByText("One company initiative")).toBeTruthy()
    expect(screen.getAllByText("No owner").length).toBeGreaterThan(0)
    expect(screen.getByText("No goal measured yet")).toBeTruthy()
    expect(screen.getByText("There is no earlier snapshot to compare with yet.")).toBeTruthy()
    expect(screen.getByText("No history yet")).toBeTruthy()
    // Nothing is open until something is selected.
    expect(screen.queryByRole("complementary", { name: "Details" })).toBeNull()
  })

  it("asks for one person's day", async () => {
    const { today } = mount()
    const who = await screen.findByRole("group", { name: "Whose day" })
    fireEvent.click(within(who).getByRole("button", { name: "Pat" }))
    await vi.waitFor(() => expect(today).toHaveBeenLastCalledWith("library", "pat", "yesterday"))
  })

  it("filters the initiatives", async () => {
    const { list } = mount("/roadmap?view=init")
    fireEvent.click(await screen.findByRole("button", { name: /^No owner/ }))
    await vi.waitFor(() => expect(list).toHaveBeenLastCalledWith("library", "no_owner", ""))
  })

  it("leaves the later views as plain placeholders", async () => {
    mount("/roadmap?view=ms")
    expect(await screen.findByText("Milestones is not built yet")).toBeTruthy()
  })

  it("shows no rows of one period under the other", async () => {
    const { today } = mount()
    const moved = { type: "Late", title: "Shelf list agreed", detail: "", owner: null, initiative: "desk", state: "to_come" as const, word: "To come", initiative_name: "Quick front desk" }
    today.mockResolvedValueOnce({ ...TODAY, changes: { since: "2031-04-19", available: true, rows: [moved] } })
    today.mockRejectedValue(new Error("down"))
    expect(await screen.findByText("Shelf list agreed")).toBeTruthy()
    fireEvent.click(screen.getByRole("button", { name: "Since last Friday" }))
    expect(await screen.findByText("These changes could not be loaded.")).toBeTruthy()
    expect(screen.queryByText("Shelf list agreed")).toBeNull()
  })

  it("loads the company panel unfiltered, whoever is picked", async () => {
    mount("/roadmap?person=pat&pick=grp:lending")
    // The loading panel is replaced by the loaded one, so look the panel up each time.
    const panel = () => screen.getByRole("complementary", { name: "Details" })
    await vi.waitFor(() => expect(within(panel()).getByText("Easy borrowing")).toBeTruthy())
    expect(roadmapApi.overview).toHaveBeenCalledWith("library", "")
  })
})
