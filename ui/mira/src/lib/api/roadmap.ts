import { fetchJson } from "./http"

// Kory Source roadmap read routes (fork-owned; see FORK.md and docs/roadmap.md).
// Every state, verdict and count comes from the server; the UI only draws them.

export type ItemKind = "checkpoint" | "deliverable"
export type ItemStateName = "to_come" | "briefed" | "building" | "shipped" | "in_use" | "met"
export type SinceChoice = "yesterday" | "friday"
export type FilterName = "all" | "needs" | "behind" | "below" | "no_owner"

export interface Person {
  id: string
  name: string
}

export interface Verdict {
  word: string
  fact: string
}

export interface RoadmapSummary {
  key: string
  name: string
  starts_on: string | null
}

export interface Head {
  roadmap: { key: string; name: string; starts_on: string | null }
  as_of: string
  started: boolean
  people: Person[]
}

export interface Item {
  key: string
  kind: ItemKind
  title: string
  exit: string
  initiative: { key: string; name: string; parent?: string }
  milestone: string | null
  owner: Person | null
  date: string
  plan_date: string
  proposed: boolean
  state: ItemStateName
  word: string
  late_days: number
  unused_days: number
  stale: boolean
  brief: "none" | "waiting" | "new_system" | "approved"
  user_test: "no" | "run" | "pass" | "fail"
  last_proof: string | null
  shipped_on: string | null
  parts_ready: number
  next: { text: string; by: string; tone: string }
}

export interface NeedRow {
  type: string
  title: string
  detail?: string
  age_days: number | null
  owner: Person | null
  item?: string
  item_kind: ItemKind | null
  initiative?: string
  milestone?: string
}

export interface ChangeRow {
  type: string
  title: string
  detail: string
  item?: string
  item_kind?: ItemKind
  state?: ItemStateName
  word?: string
  initiative: string
  initiative_name?: string
  owner: Person | null
}

export interface Changes {
  since: string
  available: boolean
  rows: ChangeRow[]
}

export interface Measure {
  name: string
  unit: string
  source: string
  start: number
  target: number
  value: number | null
  value_on: string | null
  /** Where the value of value_on came from. */
  value_source?: string
  started: boolean
  progress: number | null
  expected: number | null
  expected_progress: number | null
  values?: { on: string; value: number; expected: number | null }[]
}

export interface Step {
  key: string
  state: ItemStateName
  word: string
  date: string
}

export interface Counts {
  total: number
  due: number
  due_in_use: number
  late: number
  states: Record<ItemStateName, number>
}

export interface Initiative {
  key: string
  name: string
  goal: string
  parent: string | null
  owner: Person | null
  track: Verdict
  target: Verdict
  track_rank: number
  target_rank: number
  starts_on: string | null
  ends_on: string | null
  measure: Measure | null
  counts: Counts
  steps: Step[]
  next: Item | null
  changes: ChangeRow[]
  agents_working: number
}

export type Group = Initiative & { initiatives: Initiative[] }

export interface Milestone {
  key: string
  name: string
  summary: string
  date: string | null
  proposed: boolean
  days_left: number | null
  deliverables: number
  in_use: number
  forecast: string | null
  track: Verdict
  target: Verdict
  decision: { question: string; owner: Person | null; result: string | null } | null
  briefs_approved: number
  steps: Step[]
}

export interface Session {
  id: string
  owner: string
  workstation: string
  repo: string
  ticket: string
  pr: string
  task: string
  client: string
  items: string[]
  initiatives?: { name: string }[]
}

export interface Fleet {
  person: Person
  workstations: unknown[]
  sessions: Session[]
  shipped_this_week: { key: string; title: string }[]
  free_capacity: number | null
}

export interface Today extends Head {
  person: Person | null
  needs_you: NeedRow[]
  changes: Changes
  next_7_days: Item[]
  next_7_days_milestones: Milestone[]
  later: Item[]
}

export interface Year {
  from: string
  to: string
  months: { from: string; to: string; due: number; in_use: number | null }[]
  used: { on: string; in_use: number }[]
  planned: { on: string; due: number }[]
  items: number
}

export interface Launch {
  starts_on: string
  days: number
  initiatives_unowned: number
  companies: number
  companies_unsponsored: number
  goals_without_measure: number
  first_milestone: Milestone | null
}

export interface Overview extends Head {
  person: Person | null
  answers: {
    goals: { on_target: number; measured: number; below: number; not_started: number; total: number; no_measure: number }
    pace: { on_track: number; behind: number; off_track: number; not_started: number; total: number }
    due_in_use: { in_use: number; due: number; late: number; briefs_to_approve: number; new_this_week: number | null }
    next_milestone: (Milestone & { mine: { total: number; in_use: number } | null }) | null
    launch: Launch | null
  }
  changes: Changes
  timeline: Milestone[]
  year: Year
  groups: Group[]
  fleets: Fleet[]
}

export interface InitiativeList extends Head {
  counts: Record<FilterName, number>
  owners: (Person & { count: number })[]
  groups: Group[]
}

export interface Edge {
  item: string
  kind: ItemKind
  title: string
  state: ItemStateName
  word: string
  date: string
  result: string
  initiative: { key: string; name: string }
}

export interface ProofRecord {
  on: string
  used_by: string
  met: boolean
  source: string
}

export interface Proof {
  check: string
  level: string
  last_seen: string | null
  records: ProofRecord[]
  /** The level a week must reach; null when none is set. */
  brands_needed?: number | null
  uses_needed?: number | null
  /** The roadmap's brands; empty when its file lists none. */
  brands?: string[]
  brands_total?: number | null
  /** The latest week with any use, and the brands seen in it. */
  week?: string | null
  brands_passed?: number
  brands_used?: string[]
}

export interface Ticket {
  ticket: string
  title: string
  status: string
  /** The parent ticket this one counts through, "" when hidden, null for a linked ticket. */
  inherited_from?: string | null
  /** Created after the item was linked to the ticket above it. */
  added_later?: boolean
  /** Its linked pull requests, on the work packet only. */
  pull_requests?: PullRequest[]
}

export interface PullRequest {
  repo: string
  number: number
  url: string
  state: "open" | "merged" | "deployed" | "closed"
}

export type PageItem = Item & {
  moves: { on: string; from: string; to: string }[]
  proof: Proof
  tickets: Ticket[]
  needs: Edge[]
  unblocks: Edge[]
}

export interface InitiativePage extends Head {
  neighbors: { previous: { key: string; name: string }; next: { key: string; name: string } } | null
  milestone_decisions: Milestone[]
  needs_types: string[]
  initiative: Initiative & { sponsor: Person | null; company: { key: string; name: string } | null }
  children: Initiative[]
  items: PageItem[]
  sessions: Session[]
  decisions: string[]
  history: { week: string; track: Verdict; target: Verdict; counts: Counts }[]
}

export interface Packet extends Head {
  item: Item
  moves: { on: string; from: string; to: string }[]
  forecast: string | null
  /** The initiative's verdicts. */
  verdicts: { track: Verdict; target: Verdict }
  needs_types: string[]
  history: HistoryRow[]
  decisions: string[]
  journey_step: { number: number; title: string } | null
  parts: { number: number; name: string; status: string; content: Record<string, unknown> }[]
  needs: Edge[]
  unblocks: Edge[]
}

export interface HistoryRow {
  action: string
  person: Person | null
  via: string
  reason: string
  decision: string
  at: string
}

export interface MilestonePage extends Head {
  milestone: Milestone
  needs_types: string[]
  journey: { title: string; items: (Item & { proof: Proof })[] }[]
  deliverables: (Item & { proof: Proof; agents: number })[]
  critical_path: string[]
}

const base = "/api/registry/roadmaps"
const seg = encodeURIComponent
const query = (params: Record<string, string>) => {
  const found = new URLSearchParams(Object.entries(params).filter(([, v]) => v))
  return found.size ? `?${found}` : ""
}

export const roadmapApi = {
  list: () => fetchJson<RoadmapSummary[]>(base),
  overview: (key: string, person: string) =>
    fetchJson<Overview>(`${base}/${seg(key)}/overview${query({ person })}`),
  today: (key: string, person: string, since: SinceChoice) =>
    fetchJson<Today>(`${base}/${seg(key)}/today${query({ person, since })}`),
  initiatives: (key: string, filter: FilterName, person: string) =>
    fetchJson<InitiativeList>(`${base}/${seg(key)}/initiatives${query({ filter, person })}`),
  initiative: (key: string, initiative: string) =>
    fetchJson<InitiativePage>(`${base}/${seg(key)}/initiatives/${seg(initiative)}`),
  milestones: (key: string) => fetchJson<Head & { milestones: Milestone[] }>(`${base}/${seg(key)}/milestones`),
  milestone: (key: string, milestone: string) =>
    fetchJson<MilestonePage>(`${base}/${seg(key)}/milestones/${seg(milestone)}`),
  packet: (key: string, item: string) =>
    fetchJson<Packet>(`${base}/${seg(key)}/items/${seg(item)}/packet`),
}
