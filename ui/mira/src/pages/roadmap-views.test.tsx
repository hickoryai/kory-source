import { cleanup, fireEvent, render, screen, within } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { afterEach, describe, expect, it, vi } from "vitest"

import { roadmapApi, type Initiative, type Milestone, type Overview } from "@/lib/api/roadmap"
import {
  roadmapViewsApi,
  type CalendarData,
  type GraphData,
  type GraphNode,
  type PersonData,
  type TeamData,
  type TeamPerson,
  type ViewItem,
} from "@/lib/api/roadmap-views"

import { RoadmapPage } from "./roadmap"
import { layout, lines } from "./roadmap-graph-layout"
import { boxRows, isoOf, periodOf } from "./roadmap-views-model"

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

// A made-up library. 2031-04-20 is a Sunday.
const item = (key: string, over: Partial<ViewItem> = {}): ViewItem => ({
  key, kind: "checkpoint", title: key, exit: "", initiative: { key: "desk", name: "Quick front desk" }, milestone: null,
  owner: null, date: "2031-04-25", plan_date: "2031-04-25", proposed: false, state: "to_come", word: "To come",
  late_days: 0, unused_days: 0, stale: false, brief: "none", user_test: "no", last_proof: null, shipped_on: null,
  parts_ready: 0, next: { text: "Assign an owner", by: "Sam", tone: "amber" }, ...over,
})

const CARDS = item("cp-cards", { title: "Cards printed", proposed: true })
const SHELF = item("dl-shelf", { title: "Shared shelf list", kind: "deliverable", milestone: "M1", date: "2031-05-16" })
const DESKS = item("dl-desks", { title: "One desk list", kind: "deliverable", milestone: "M1", date: "2031-05-02" })

const MILESTONE: Milestone = {
  key: "M1", name: "Borrow at any branch", summary: "", date: "2031-05-16", proposed: false, days_left: 26,
  deliverables: 2, in_use: 0, forecast: "2031-05-23",
  track: { word: "Off track", fact: "forecast 7 days past May 16" }, target: { word: "No measure", fact: "none" },
  decision: null, briefs_approved: 0, steps: [],
}

const DESK: Initiative = {
  key: "desk", name: "Quick front desk", goal: "Nobody queues at a desk", parent: null, owner: null,
  track: { word: "Behind", fact: "1 late" }, target: { word: "No measure", fact: "nothing proves the goal" },
  track_rank: 2, target_rank: 3, starts_on: "2031-02-03", ends_on: "2032-01-30", measure: null,
  counts: { total: 1, due: 0, due_in_use: 0, late: 0, states: { to_come: 1, briefed: 0, building: 0, shipped: 0, in_use: 0, met: 0 } },
  steps: [{ key: "cp-cards", state: "to_come", word: "To come", date: "2031-04-25" }],
  next: CARDS, changes: [], agents_working: 0,
}

const PEOPLE = [{ id: "pat", name: "Pat" }, { id: "sam", name: "Sam" }]
const HEAD = { roadmap: { key: "library", name: "River Libraries", starts_on: "2031-02-03" }, as_of: "2031-04-20", started: true, people: PEOPLE }

const OVER = {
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
  timeline: [MILESTONE],
  year: { from: "2031-02-01", to: "2031-09-30", items: 1, months: [], used: [], planned: [] },
  groups: [{ ...DESK, initiatives: [DESK] }],
  fleets: [],
} as Overview

const CALENDAR: CalendarData = {
  ...HEAD, from: "2031-04-01", to: "2031-04-30", milestones: [], items: [CARDS, item("cp-signs", { title: "Signs up" })],
}

const node = (from: ViewItem, over: Partial<GraphNode> = {}): GraphNode => ({ ...from, outside: false, agents: 0, ...over })

const GRAPH: GraphData = {
  ...HEAD,
  milestones: [MILESTONE],
  nodes: [node(DESKS, { agents: 1 }), node(SHELF)],
  edges: [{ from: "dl-desks", to: "dl-shelf", result: "desk names" }],
  critical_path: ["dl-desks", "dl-shelf"],
  left_out: 1,
}

const PAT: TeamPerson = {
  person: PEOPLE[0],
  initiatives: [{ key: "desk", name: "Quick front desk", track: DESK.track, target: DESK.target }],
  late: 0, unused: 0, briefs_to_write: 2,
  workstations: [
    { id: "w1", name: "box-1", owner: "pat", status: "online", capacity: { free: 1, total: 2 } },
    { id: "w2", name: "box-2", owner: "pat", status: "inactive", capacity: null },
  ],
  sessions: [
    { id: "s1", owner: "pat", workstation: "box-1", repo: "", ticket: "LIB-1", pr: "7", task: "", client: "", items: ["cp-cards"] },
    { id: "s2", owner: "pat", workstation: "laptop", repo: "", ticket: "", pr: "", task: "tidy up", client: "", items: [] },
  ],
  shipped_this_week: [],
  free_capacity: 1,
}

const TEAM: TeamData = { ...HEAD, people: [PAT], unowned_ready: [SHELF] }

const PERSON: PersonData = {
  ...HEAD, ...PAT,
  needs_you: [], rows: [DESK], history: false,
  items: [CARDS], next_items: [{ ...CARDS, ready: ["ready", "waiting", "missing", "missing", "missing"] }],
}

function mount(url: string) {
  vi.spyOn(roadmapApi, "list").mockResolvedValue([HEAD.roadmap])
  vi.spyOn(roadmapApi, "overview").mockResolvedValue(OVER)
  const calendar = vi.spyOn(roadmapViewsApi, "calendar").mockResolvedValue(CALENDAR)
  vi.spyOn(roadmapViewsApi, "graph").mockResolvedValue(GRAPH)
  vi.spyOn(roadmapViewsApi, "team").mockResolvedValue(TEAM)
  vi.spyOn(roadmapViewsApi, "person").mockResolvedValue(PERSON)
  render(
    <MemoryRouter initialEntries={[url]}>
      <RoadmapPage />
    </MemoryRouter>,
  )
  return { calendar }
}

describe("periods", () => {
  const span = (scale: Parameters<typeof periodOf>[0], off: number) => {
    const p = periodOf(scale, "2031-04-20", off)
    return [isoOf(p.from), isoOf(p.to)]
  }
  it("starts two weeks on a Monday and steps by two weeks", () => {
    expect(span("week", 0)).toEqual(["2031-04-14", "2031-04-27"])
    expect(span("week", 1)).toEqual(["2031-04-28", "2031-05-11"])
  })
  it("crosses a year with months and quarters", () => {
    expect(span("month", -4)).toEqual(["2030-12-01", "2030-12-31"])
    expect(span("quarter", -2)).toEqual(["2030-10-01", "2030-12-31"])
    expect(span("year", 1)).toEqual(["2032-01-01", "2032-12-31"])
  })
})

describe("Calendar", () => {
  it("shows the month of the as-of day, marks a proposed date and opens a day", async () => {
    const { calendar } = mount("/roadmap?view=cal")
    expect(await screen.findByText("April 2031")).toBeTruthy()
    // The heading shows before the request starts.
    await vi.waitFor(() => expect(calendar).toHaveBeenCalledWith("library", "2031-04-01", "2031-04-30"))
    expect(await screen.findByText("Cards printed?")).toBeTruthy()
    fireEvent.click(screen.getByTitle("2 items on Apr 25"))
    const panel = () => screen.getByRole("complementary", { name: "Details" })
    await vi.waitFor(() => expect(within(panel()).getByText("Friday, Apr 25")).toBeTruthy())
    expect(within(panel()).getByText("2 items")).toBeTruthy()
  })

  it("survives a step count no date can hold", async () => {
    mount("/roadmap?view=cal&off=1000000000000")
    expect(await screen.findByRole("button", { name: "Previous" })).toBeTruthy()
  })

  it("stops the arrows where nothing is dated", async () => {
    mount("/roadmap?view=cal&off=-2")
    const previous = await screen.findByRole("button", { name: "Previous" })
    expect((previous as HTMLButtonElement).disabled).toBe(true)
  })

  it("lists every item behind a mark that covers several days", async () => {
    const { calendar } = mount("/roadmap?view=cal&cal=quarter")
    const elsewhere = item("cp-van", { title: "Van booked", date: "2031-04-26", initiative: { key: "rounds", name: "Van rounds" } })
    calendar.mockResolvedValue({ ...CALENDAR, items: [CARDS, item("cp-signs", { title: "Signs up", date: "2031-04-26" }), elsewhere] })
    fireEvent.click(await screen.findByTitle(/Cards printed.*\s+Signs up/))
    const panel = () => screen.getByRole("complementary", { name: "Details" })
    await vi.waitFor(() => expect(within(panel()).getByText("Apr 25 to Apr 26")).toBeTruthy())
    expect(within(panel()).getByText("Signs up")).toBeTruthy()
    expect(within(panel()).getByText("Cards printed?")).toBeTruthy()
    // What the mark counted, and nothing from another row in the same days.
    expect(within(panel()).getByText("2 items")).toBeTruthy()
    expect(within(panel()).queryByText("Van booked")).toBeNull()
  })

  it("does not chain evenly spaced items into one mark", async () => {
    const { calendar } = mount("/roadmap?view=cal&cal=year")
    // Weekly: each is near the next one, but not near the first of the year.
    const weekly = Array.from({ length: 30 }, (_, i) => item(`cp-${i}`, { date: isoOf(periodOf("year", "2031-04-20", 0).from + 7 * i) }))
    calendar.mockResolvedValue({ ...CALENDAR, items: weekly })
    await screen.findByText("Checkpoints")
    expect(document.querySelectorAll(".cr .mk").length).toBeGreaterThan(5)
  })

  it("draws a quarter as one row per milestone and initiative", async () => {
    mount("/roadmap?view=cal&cal=quarter")
    expect(await screen.findByText("April to June 2031")).toBeTruthy()
    expect(await screen.findByText("Checkpoints")).toBeTruthy()
    expect(screen.getByText("Quick front desk")).toBeTruthy()
  })
})

describe("Graph", () => {
  it("names what decides the date and what it shows", async () => {
    mount("/roadmap?view=graph")
    expect(await screen.findByText("What decides M1")).toBeTruthy()
    expect(screen.getByText("Shows 2 of 2 deliverables")).toBeTruthy()
    expect(screen.getByRole("button", { name: "All 2" }).getAttribute("aria-pressed")).toBe("true")
  })

  it("counts only deliverables in what it shows", async () => {
    mount("/roadmap?view=graph")
    const needed = node(item("cp-needed", { title: "Counter built" }))
    vi.mocked(roadmapViewsApi.graph).mockResolvedValue({
      ...GRAPH, nodes: [...GRAPH.nodes, needed], edges: [...GRAPH.edges, { from: "cp-needed", to: "dl-desks", result: "" }],
    })
    expect(await screen.findByText("Shows 2 of 2 deliverables and 1 more item they need")).toBeTruthy()
  })

  it("keeps an outside item that only needs ours out of the drawing", () => {
    const after = node(item("other/dl-after", { kind: "deliverable" }), { outside: true })
    const before = node(item("other/dl-before", { kind: "deliverable" }), { outside: true })
    const data = {
      ...GRAPH,
      nodes: [...GRAPH.nodes, after, before],
      edges: [...GRAPH.edges, { from: "dl-shelf", to: "other/dl-after", result: "" }, { from: "other/dl-before", to: "dl-desks", result: "" }],
    }
    const made = layout(data, "", [], 900)
    expect([...made.places.keys()].sort()).toEqual(["dl-desks", "dl-shelf", "other/dl-before"])
  })

  it("names every step of a chosen milestone's path, also one only its own answer carries", async () => {
    mount("/roadmap?view=graph&gf=M1")
    const first = node(item("cp-first", { title: "Wall painted" }))
    vi.mocked(roadmapViewsApi.graph).mockImplementation((_, milestone) =>
      Promise.resolve(
        milestone
          ? { ...GRAPH, nodes: [...GRAPH.nodes, first], edges: [...GRAPH.edges, { from: "cp-first", to: "dl-desks", result: "" }], critical_path: ["cp-first", "dl-desks", "dl-shelf"] }
          : GRAPH,
      ),
    )
    expect((await screen.findAllByText("Wall painted")).length).toBe(2)
  })

  it("does not call a milestone shipped while its path loads", async () => {
    mount("/roadmap?view=graph&gf=M1")
    vi.mocked(roadmapViewsApi.graph).mockImplementation((_, milestone) =>
      milestone ? new Promise(() => {}) : Promise.resolve(GRAPH),
    )
    expect(await screen.findByText("What decides M1")).toBeTruthy()
    expect(screen.queryByText(/Every deliverable is shipped/)).toBeNull()
  })

  it("puts a box right of what it needs inside one milestone, and survives a need both ways", () => {
    const made = layout(GRAPH, "M1", GRAPH.critical_path, 900)
    expect(made.places.get("dl-shelf")!.x).toBeGreaterThan(made.places.get("dl-desks")!.x)
    expect(lines(GRAPH, made, GRAPH.critical_path)).toMatchObject([{ deciding: true, far: false }])
    const loop = { ...GRAPH, edges: [...GRAPH.edges, { from: "dl-shelf", to: "dl-desks", result: "" }] }
    expect(layout(loop, "M1", [], 900).places.size).toBe(2)
  })

  it("leaves out what only needs the chosen milestone", () => {
    const later = node(item("dl-later", { kind: "deliverable", milestone: "M2" }))
    const data = { ...GRAPH, nodes: [...GRAPH.nodes, later], edges: [...GRAPH.edges, { from: "dl-shelf", to: "dl-later", result: "" }] }
    expect([...layout(data, "M1", [], 900).places.keys()].sort()).toEqual(["dl-desks", "dl-shelf"])
  })
})

describe("Team and fleets", () => {
  it("shows each box, and says when a session has no item", async () => {
    mount("/roadmap?view=team")
    expect(await screen.findByText("Cards printed")).toBeTruthy()
    expect(screen.getByText("No agent work linked")).toBeTruthy()
    expect(screen.getByText("Offline")).toBeTruthy()
    expect(screen.getByText("No owner")).toBeTruthy()
  })

  it("opens one person's section with their next items and how ready they are", async () => {
    mount("/roadmap?view=team")
    fireEvent.click(await screen.findByTitle("Open Pat's section"))
    expect(await screen.findByText("Pat's section")).toBeTruthy()
    expect(screen.getByTitle("1 of 5 parts are ready")).toBeTruthy()
    expect(screen.getByText("Assign an owner")).toBeTruthy()
  })

  it("shows a section's session on an item someone else owns", async () => {
    mount("/roadmap?view=team&who=pat@example.com")
    const other = { ...PERSON, items: [], next_items: [] }
    vi.mocked(roadmapViewsApi.person).mockResolvedValue(other)
    expect(await screen.findByText("Cards printed")).toBeTruthy()
  })

  it("shows a box with another person's agent on it, and whose it is", async () => {
    mount("/roadmap?view=team")
    const guest = { ...PAT.sessions[0], id: "s3", owner: "sam", workstation: "box-2", workstation_id: "w2" }
    vi.mocked(roadmapViewsApi.team).mockResolvedValue({ ...TEAM, people: [{ ...PAT, sessions: [...PAT.sessions, guest] }] })
    expect(await screen.findByText("Sam · Quick front desk · pull request open")).toBeTruthy()
    expect(screen.queryByText("Offline")).toBeNull()
  })

  it("names another person's agent in the box owner's panel", async () => {
    mount("/roadmap?view=team&pick=who:pat")
    const guest = { ...PAT.sessions[0], id: "s3", owner: "sam", workstation: "box-2", workstation_id: "w2" }
    vi.mocked(roadmapViewsApi.person).mockResolvedValue({ ...PERSON, sessions: [...PAT.sessions, guest] })
    const panel = () => screen.getByRole("complementary", { name: "Details" })
    await vi.waitFor(() => expect(within(panel()).getByText("Sam · box-2")).toBeTruthy())
  })

  it("keeps linked work in the person panel when its items cannot load", async () => {
    const { calendar } = mount("/roadmap?view=team&pick=who:pat")
    calendar.mockRejectedValue(new Error("down"))
    const panel = () => screen.getByRole("complementary", { name: "Details" })
    await vi.waitFor(() => expect(within(panel()).getByText("Linked work")).toBeTruthy())
    expect(within(panel()).queryByText("No agent work linked.")).toBeNull()
  })

  it("keeps one row for a box with no session and one for a machine that is not registered", () => {
    expect(boxRows(PAT.workstations, PAT.sessions).map((r) => [r.label, r.session?.id ?? null])).toEqual([
      ["box-1", "s1"],
      ["box-2", null],
      ["laptop", "s2"],
    ])
  })
})
