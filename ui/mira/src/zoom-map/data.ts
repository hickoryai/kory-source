/** What the host reads and passes in: the planning graph, a ticket's text and a roadmap's milestones. */

export interface PlanTicket {
  key: string
  /** The stored work id, sent when `key` alone would not name one row. */
  id?: string
  title: string
  state: "progress" | "review" | "todo" | "backlog" | "done" | "canceled"
  parent?: string
  jobs?: string[]
  items?: string[]
  moved?: number
  age?: number
  pr?: { url: string; state: string }
}

export interface PlanEpic {
  key: string
  id?: string
  title: string
  state: string
  parent?: string
  jobs?: string[]
  items?: string[]
  left_out: number
}

export interface PlanMap {
  key: string
  name: string
  processes: { id: string; title: string; group?: string; left_out: number }[]
  jobs: { id: string; process?: string; activity?: string; title: string; decisions: number; left_out: number }[]
}

export interface PlanRoadmap {
  key: string
  name: string
  initiatives: { key: string; name: string; parent?: string; track?: unknown; target?: unknown; jobs?: string[]; left_out: number }[]
  items: {
    key: string
    initiative: string
    title: string
    kind: string
    state: string
    word: string
    late_days?: number
    /** Work is linked, none of it is open and it is not shipped. */
    idle?: boolean
    /** No work is linked to it yet. */
    unlinked?: boolean
    date: string
    milestone?: string
    jobs?: string[]
    left_out: number
  }[]
}

/** What a decision list shows of one decision. */
export interface PlanDecision {
  plain_title?: string
  plain_title_written?: boolean
  author_kind: string
  author: string
  authority_tier?: string
  agent_attribution?: { owner: string | null; agent: string | null; where: string | null } | null
  created_at: number
  source_created_at?: number
}

export interface PlanGraph {
  window: string
  as_of: number
  tickets: PlanTicket[]
  epics: PlanEpic[]
  maps: PlanMap[]
  roadmaps: PlanRoadmap[]
  decisions: Record<string, string[]>
  decision_rows?: Record<string, PlanDecision>
  /** For a read that names a decision: the row its link opens, or empty. */
  linked?: { decision: string; row: string }
  left_out: { total: number; no_epic: number; no_job: number; no_item: number }
}

/** What `parent` and `decisions` call a ticket or epic row. */
export const rowId = (row: { key: string; id?: string }) => row.id ?? row.key

/** A ticket's own text, for its page at the last zoom level. */
export interface TicketDetail {
  work: {
    body?: string
    goal?: string
    summary?: string
    /** Which of the three above is the description; `body` when left out. */
    description_field?: "body" | "goal" | "summary"
    source_url?: string
    source_system?: string
  }
  /** The wording of the ticket's decisions, by id. */
  decisions?: { id: string; title: string }[]
}

export interface RoadmapMilestone {
  key: string
  name: string
  date: string | null
}

/**
 * Every read the map makes. The host does the fetching; the package makes no request of its own.
 */
export interface MapRead {
  /** `window` is "30", "90", "365" or "all". `decision` asks for the row a decision's link opens. */
  graph: (window?: string, decision?: string) => Promise<PlanGraph>
  work: (id: string) => Promise<TicketDetail>
  milestones: (roadmap: string) => Promise<{ roadmap: { key: string }; milestones: RoadmapMilestone[] }>
}

/** The words of a reject reason: an object's `message` when it is text, or a bare value as a string. */
function words(reason: unknown): string {
  // Reading it can throw: a getter on the host's object, or a value with no string form.
  try {
    if ((typeof reason !== "object" && typeof reason !== "function") || reason === null) return String(reason ?? "")
    const { message } = reason as { message?: unknown }
    return typeof message === "string" ? message : ""
  } catch {
    return ""
  }
}

/** A host may reject with anything. The views show an error's message, so each failure becomes one. */
export function withErrors(read: MapRead): MapRead {
  // A view hides an error with no words, so there are always some.
  const failed = (reason: unknown): never => {
    // Always a new Error: a host's own may answer otherwise the next time it is asked.
    const message = words(reason)
    throw new Error(message.trim() ? message : "The read failed.")
  }
  const guard =
    <A extends unknown[], T>(call: (...args: A) => Promise<T>) =>
    async (...args: A) => {
      try {
        return await call(...args)
      } catch (reason) {
        return failed(reason)
      }
    }
  return {
    graph: guard((...args) => read.graph(...args)),
    work: guard((id) => read.work(id)),
    milestones: guard((roadmap) => read.milestones(roadmap)),
  }
}
