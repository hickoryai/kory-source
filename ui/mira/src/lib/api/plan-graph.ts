import { useState } from "react"

import type { RegistryObject } from "@/lib/api/registry"
import { useAsync } from "@/lib/hooks"

import { fetchJson } from "./http"

// Kory Source planning graph read (fork-owned; see FORK.md). The shape is
// docs/plan-graph.md. Empty fields are left out of rows.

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
export type PlanDecision = Pick<
  RegistryObject,
  "plain_title" | "plain_title_written" | "author_kind" | "author" | "authority_tier" | "agent_attribution" | "created_at" | "source_created_at"
>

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

export const planGraphApi = {
  graph: (window = "90", decision = "") =>
    fetchJson<PlanGraph>(`/api/registry/plan/graph?${new URLSearchParams({ window, ...(decision ? { decision } : {}) })}`),
}

/**
 * The one place the planning views read their data. `retry` reads the same window again.
 * The failure it answers stays in `error` while it runs, so its button stays on screen.
 */
export function usePlanGraph(window?: string, decision?: string) {
  const [attempt, setAttempt] = useState(0)
  const read = useAsync(() => (decision ? planGraphApi.graph(window, decision) : planGraphApi.graph(window)), [window, decision, attempt])
  const [failed, setFailed] = useState<{ read: string; error: string } | null>(null)
  const reading = `${window} ${decision ?? ""}`
  // Forget it for another read, so that coming back does not show it again.
  if (failed && failed.read !== reading) setFailed(null)
  const retrying = read.loading && failed !== null && failed.read === reading
  const retry = () => {
    if (read.error === null) return
    setFailed({ read: reading, error: read.error })
    setAttempt((n) => n + 1)
  }
  return { ...read, error: retrying ? failed.error : read.error, retrying, retry }
}
