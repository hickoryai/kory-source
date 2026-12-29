import { cleanup, fireEvent, render, screen, within, waitFor } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { afterEach, describe, expect, it, vi } from "vitest"

import { navGroups } from "@/components/dashboard/nav"
import {
  roadmapApi,
  type Group,
  type Initiative,
  type Item,
  type Milestone,
  type MilestonePage,
  type Overview,
  type Packet,
  type Today,
} from "@/lib/api/roadmap"

import { RoadmapPage } from "./roadmap"
import { chatText, STEER, type Subject } from "./roadmap-chat"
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
  next: { text: "Assign an owner", by: "Sam", tone: "amber" },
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

const MILESTONE: Milestone = {
  key: "M1", name: "Borrow at any branch", summary: "", date: "2031-05-16", proposed: false, days_left: 26,
  deliverables: 1, in_use: 0, briefs_approved: 0, forecast: "2031-05-23",
  steps: [{ key: "dl-shelf", state: "to_come", word: "To come", date: "2031-05-16" }],
  track: { word: "Off track", fact: "forecast 7 days past May 16" }, target: { word: "No measure", fact: "none" },
  decision: { question: "Keep the paper slips?", owner: { id: "pat", name: "Pat" }, result: null },
}

const SHELF: Item = { ...ITEM, key: "dl-shelf", kind: "deliverable", title: "Shared shelf list", milestone: "M1", date: "2031-05-16" }
const PROOF = { check: "", level: "", last_seen: null, records: [] }

const MILESTONE_PAGE: MilestonePage = {
  ...HEAD,
  milestone: MILESTONE,
  needs_types: ["Decision due"],
  journey: [{ title: "A book is found", items: [{ ...SHELF, proof: PROOF }] }],
  deliverables: [{ ...SHELF, proof: PROOF, agents: 0 }],
  critical_path: [],
}

const PART_CONTENT: Record<string, unknown>[] = [
  { conversations: [{ role: "desk lead", who: "Lee", topic: "Shelf order", answer: "", planned_on: "2031-04-22", held_on: null }] },
  {},
  { status: "none", note: "Name the branches" },
  {},
  {},
  { tickets: [], sessions: [] },
  { tests: [] },
  { records: [] },
]

const PACKET: Packet = {
  ...HEAD,
  item: SHELF,
  moves: [],
  forecast: null,
  journey_step: null,
  verdicts: { track: DESK.track, target: DESK.target },
  needs_types: ["Brief to approve"],
  parts: PART_CONTENT.map((content, i) => ({ number: i + 1, name: `Part ${i + 1}`, status: i ? "missing" : "waiting", content })),
  history: [{ action: "edit part 1", person: { id: "pat", name: "Pat" }, via: "agent", reason: "after the call", decision: "", at: "2031-04-19T10:00+00:00" }],
  decisions: [],
  needs: [],
  unblocks: [],
}

function mount(url = "/roadmap", roadmaps = [{ key: "library", name: "River Libraries", starts_on: "2031-02-03" }], overview = () => Promise.resolve(OVER)) {
  vi.spyOn(roadmapApi, "list").mockResolvedValue(roadmaps)
  vi.spyOn(roadmapApi, "overview").mockImplementation(overview)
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
  it("is the first entry of the Plan group, above Processes", () => {
    const plan = navGroups.find((g) => g.label === "Plan")
    expect(plan?.items.slice(0, 2).map((i) => i.label)).toEqual(["Roadmap", "Processes"])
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

describe("Milestones and the work packet", () => {
  it("waits for the overview before it shows a work packet", async () => {
    const packet = vi.spyOn(roadmapApi, "packet").mockResolvedValue(PACKET)
    const pending = vi.fn(() => new Promise<typeof OVER>(() => {}))
    mount("/roadmap?packet=dl-shelf", undefined, pending)
    await waitFor(() => expect(pending).toHaveBeenCalled())
    expect(screen.getByText("Loading…")).toBeTruthy()
    expect(packet).not.toHaveBeenCalled()
  })

  it.each(["/roadmap?packet=dl-shelf", "/roadmap?view=ms"])("says when the overview fails on %s", async (url) => {
    vi.spyOn(roadmapApi, "packet").mockResolvedValue(PACKET)
    vi.spyOn(roadmapApi, "milestones").mockResolvedValue({ ...HEAD, milestones: [MILESTONE] })
    mount(url, undefined, () => Promise.reject(new Error("down")))
    expect(await screen.findByText("This roadmap could not be loaded")).toBeTruthy()
  })

  it("shows each milestone, its journey and its open decision", async () => {
    vi.spyOn(roadmapApi, "milestones").mockResolvedValue({ ...HEAD, milestones: [MILESTONE] })
    vi.spyOn(roadmapApi, "milestone").mockResolvedValue(MILESTONE_PAGE)
    mount("/roadmap?view=ms")
    expect(await screen.findByText("0 of 1 deliverable in use")).toBeTruthy()
    expect(await screen.findByText("1. A book is found")).toBeTruthy()
    expect(screen.getByText("Keep the paper slips?")).toBeTruthy()
    expect(screen.getByText("Not recorded yet")).toBeTruthy()
  })

  it("shows the eight parts, the history, and no form to change them", async () => {
    vi.spyOn(roadmapApi, "packet").mockResolvedValue(PACKET)
    mount("/roadmap?view=ms&packet=dl-shelf")
    expect(await screen.findByText("Ready for agents: 0 of 5 parts")).toBeTruthy()
    expect(screen.getAllByRole("region")).toHaveLength(8)
    expect(screen.getByText("Name the branches")).toBeTruthy()
    expect(screen.getByText("edit part 1: Pat, through an agent. after the call")).toBeTruthy()
    expect(document.querySelector("input, textarea, select")).toBeNull()
  })

  it("keeps the passing records when a newer week is below the level", async () => {
    const content = {
      week: "2031-04-14",
      brands_needed: 2,
      uses_needed: 5,
      brands_passed: 1,
      records: [{ on: "2031-04-13", used_by: "2 brands", met: true, source: "log" }],
    }
    const parts = PACKET.parts.map((p) => (p.number === 8 ? { ...p, content } : p))
    vi.spyOn(roadmapApi, "packet").mockResolvedValue({ ...PACKET, parts })
    mount("/roadmap?packet=dl-shelf")
    expect(await screen.findByText(/1 brand reached 5 uses/)).toBeTruthy()
    expect(screen.getByText(/2 brands \(level passed\)/)).toBeTruthy()
  })

  it("claims no level where none is set", async () => {
    const parts = PACKET.parts.map((p) => (p.number === 8 ? { ...p, content: { records: [], brands_used: ["North"] } } : p))
    const item = { ...SHELF, shipped_on: "2031-04-01", last_proof: null }
    vi.spyOn(roadmapApi, "packet").mockResolvedValue({ ...PACKET, item, parts })
    mount("/roadmap?packet=dl-shelf")
    expect(await screen.findByText("Seen, no level set")).toBeTruthy()
    expect(screen.queryByText(/below the level/)).toBeNull()
  })

  it("marks inherited and added-later tickets and counts them", async () => {
    const tickets = [
      { ticket: "LIB-1", title: "Shelf list", status: "done", inherited_from: null, added_later: false },
      { ticket: "LIB-10", title: "Sort returns", status: "todo", inherited_from: "LIB-1", added_later: true },
      { ticket: "LIB-11", title: "Label shelves", status: "todo", inherited_from: "", added_later: false },
    ]
    const content = { tickets, counts: { done: 1, open: 2 }, sessions: [] }
    vi.spyOn(roadmapApi, "packet").mockResolvedValue({
      ...PACKET,
      parts: PACKET.parts.map((p) => (p.number === 6 ? { ...p, content } : p)),
    })
    mount("/roadmap?packet=dl-shelf")
    expect(await screen.findByText("Tickets: 1 done · 2 open")).toBeTruthy()
    const small = [...document.querySelectorAll(".sp1 small")].map((e) => e.textContent)
    expect(small).toEqual([
      "LIB-1",
      "LIB-10 · Inherited from LIB-1 · Added later",
      "LIB-11 · Inherited from a parent ticket",
    ])
  })

  it("shows pull requests under their ticket and on their own", async () => {
    const pull = (number: number, state: string) => ({ repo: "example/library", number, url: `https://github.com/example/library/pull/${number}`, state })
    const tickets = [{ ticket: "LIB-1", title: "Shelf list", status: "done", pull_requests: [pull(7, "deployed")] }]
    const content = { tickets, pull_requests: [pull(9, "merged")], sessions: [] }
    vi.spyOn(roadmapApi, "packet").mockResolvedValue({
      ...PACKET,
      parts: PACKET.parts.map((p) => (p.number === 6 ? { ...p, content } : p)),
    })
    mount("/roadmap?packet=dl-shelf")
    const link = await screen.findByRole("link", { name: "example/library #7" })
    expect(link.getAttribute("href")).toBe("https://github.com/example/library/pull/7")
    expect(link.parentElement?.textContent).toBe("example/library #7 · Released")
    expect(screen.getByRole("link", { name: "example/library #9" })).toBeTruthy()
    expect(screen.getByText("Merged, not released")).toBeTruthy()
  })

  it("only shows the chat an action would start, and copies it", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } })
    vi.spyOn(roadmapApi, "packet").mockResolvedValue(PACKET)
    mount("/roadmap?packet=dl-shelf")
    fireEvent.click(await screen.findByRole("button", { name: "Approve brief" }))
    const chat = screen.getByRole("dialog", { name: "Chat to start in Kory Code" })
    expect(within(chat).getByText(/I approve this brief/).textContent).toContain('roadmap "library", item "dl-shelf"')
    fireEvent.click(within(chat).getByRole("button", { name: "Copy message" }))
    expect(await within(chat).findByText("Copied")).toBeTruthy()
    expect(writeText).toHaveBeenCalledWith(expect.stringContaining("Item: Shared shelf list"))
    vi.unstubAllGlobals()
  })

  it("writes the facts and the owner into the message", () => {
    const subject: Subject = {
      name: "Shared shelf list", kind: "deliverable of M1", reference: "r", role: "Owner", owner: "", asOf: "Apr 20",
      facts: ["To come."], types: [],
    }
    expect(chatText(STEER, subject)).toContain("Owner: nobody yet\nFacts on Apr 20: To come.")
  })
})
