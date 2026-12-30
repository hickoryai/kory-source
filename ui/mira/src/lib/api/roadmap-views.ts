import type {
  Changes,
  Head,
  Initiative,
  Item,
  Milestone,
  NeedRow,
  Person,
  Session,
  Verdict,
} from "./roadmap"
import { fetchJson } from "./http"

// Calendar, Graph and Team read routes of the Roadmap (fork-owned; see docs/roadmap.md).

export interface NextAction {
  text: string
  by: string
  tone: string
}

export type ViewItem = Item & { next: NextAction }

export interface CalendarData extends Head {
  from: string
  to: string
  items: ViewItem[]
  milestones: Milestone[]
}

export type GraphNode = ViewItem & { outside: boolean; agents: number }

export interface GraphData extends Head {
  milestones: Milestone[]
  nodes: GraphNode[]
  edges: { from: string; to: string; result: string }[]
  critical_path: string[]
  left_out: number
}

export interface Box {
  id: string
  name: string
  owner: string
  status: string
  capacity: { free: number; total: number } | null
}

/** `workstation_id` is the registered box the session proved it runs on, or "". */
export type TeamSession = Session & { workstation_id?: string }

export interface TeamPerson {
  person: Person
  initiatives: { key: string; name: string; parent?: string; track: Verdict; target: Verdict }[]
  late: number
  unused: number
  briefs_to_write: number
  workstations: Box[]
  sessions: TeamSession[]
  shipped_this_week: { key: string; title: string }[]
  free_capacity: number | null
}

/** `people` here are cards, in place of the plain list every other view carries. */
export type TeamData = Omit<Head, "people"> & {
  people: TeamPerson[]
  unowned_ready: ViewItem[]
}

export type PersonData = Head &
  TeamPerson & {
    needs_you: NeedRow[]
    rows: Initiative[]
    next_items: (ViewItem & { ready: string[] })[]
    items: ViewItem[]
    history: Changes["available"]
  }

const base = "/api/registry/roadmaps"
const seg = encodeURIComponent
const query = (params: Record<string, string>) => {
  const found = new URLSearchParams(Object.entries(params).filter(([, v]) => v))
  return found.size ? `?${found}` : ""
}

export const roadmapViewsApi = {
  calendar: (key: string, start: string, end: string) =>
    fetchJson<CalendarData>(`${base}/${seg(key)}/calendar${query({ start, end })}`),
  graph: (key: string, milestone: string) =>
    fetchJson<GraphData>(`${base}/${seg(key)}/graph${query({ milestone })}`),
  team: (key: string) => fetchJson<TeamData>(`${base}/${seg(key)}/team`),
  person: (key: string, person: string) => fetchJson<PersonData>(`${base}/${seg(key)}/people/${seg(person)}`),
}
