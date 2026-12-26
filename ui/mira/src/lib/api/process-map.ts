import { fetchJson, postJson, putJson } from "./http"

// Kory Source process map read routes (fork-owned; see FORK.md).

export type RaciLetter = "R" | "A" | "C" | "I"

/** The storage marker for "this variant removes the standard line". */
export const NO_LINE = "-"

export interface MapSummary {
  key: string
  name: string
  kind: string
  system: string
  updated_at: number
  jobs: number
  roles: number
  variants: number
  open_work: number
  last_import: MapImport | null
}

export interface MapImport {
  actor: string
  at: number
  counts: Record<string, unknown>
  file_sha256: string
}

export interface RaciLine {
  role: string
  letter: string
  /** Every letter the role holds, A,R,C,I order; [] when letter is '-'. */
  letters?: string[]
}

export interface MapNode {
  id: string
  kind: "process" | "activity" | "job"
  ext_id: string
  parent: string
  title: string
  order: number
  group: string
  note: string
  group_order: number
  said_by: "person" | "agent"
  confirmed_by: string
  confirmed_at: number | null
  system_state: string
  system: string
}

export interface MapJobNode extends MapNode {
  kind: "job"
  raci: { standard: RaciLine[]; variants: Record<string, RaciLine[]> }
  open_work: number
  decisions: number
  gaps: number
}

export interface MapRole {
  id: string
  name: string
  group: string
  people: number
}

export interface MapGroup {
  name: string
  note: string
  order: number
  processes: string[]
}

export interface MapDetail {
  map: { key: string; name: string; kind: string; system: string; updated_at: number }
  last_import: MapImport | null
  variants: string[]
  roles: MapRole[]
  groups: MapGroup[]
  nodes: (MapNode | MapJobNode)[]
  gap_rules: { rule: string; label: string }[]
}

export interface JobGap {
  rule: string
  variant: string
}

export interface JobDetail {
  map: { key: string; name: string }
  job: MapNode & { context: { kind: string; title: string }[] }
  raci: { standard: RaciLine[]; variants: Record<string, RaciLine[]>; differs: string[] }
  gaps: (JobGap | string)[]
  work: { id: string; ticket: string; title: string; status: string }[]
  /** Every ticket on the job; `work` stops at the list cap. */
  work_total: number
  work_truncated: boolean
  decisions: { id: string; title: string; ticket: string; status: string }[]
  /** Every live decision on the job; `decisions` stops at the list cap. */
  decisions_total: number
  decisions_truncated: boolean
  refs: { kind: string; title: string; url: string }[]
  agent_brief: unknown
}

export interface MapGaps {
  map: { key: string; name: string }
  rules: { rule: string; label: string; jobs: number }[]
  jobs_with_gaps: number
  work_on_no_job: { total: number; items: unknown[]; truncated: boolean }
  decisions_on_no_job: { total: number; items: unknown[]; truncated: boolean }
}

// encodeURIComponent leaves "." and ".." alone, and a browser resolves them
// out of the path, so such an id would call another route.
const seg = (id: string) => {
  if (id === "" || /^\.+$/.test(id)) throw new Error("Invalid map or job identifier")
  return encodeURIComponent(id)
}
const base = (key: string) => `/api/registry/maps/${seg(key)}`

// A bad id must reject the returned promise, so useAsync records the error
// instead of the call throwing synchronously outside it.
const guarded =
  <A extends unknown[], R>(fn: (...a: A) => Promise<R>) =>
  (...a: A): Promise<R> => {
    try {
      return fn(...a)
    } catch (e) {
      return Promise.reject(e)
    }
  }

/** What a person can say about where a ticket sits. `suggested` is for agents. */
export interface PlaceWorkBody {
  map: string
  job?: string
  state: "placed" | "none"
}

export const processMapApi = {
  /** The one path that places a ticket: a job, or "serves no job". */
  placeWork: guarded((workKey: string, body: PlaceWorkBody) =>
    putJson<{ state: string; changed?: boolean }>(
      `/api/registry/work/${seg(workKey)}/job`,
      { ...body, reason: "" },
    ),
  ),
  list: () => fetchJson<MapSummary[]>("/api/registry/maps"),
  get: guarded((key: string) => fetchJson<MapDetail>(base(key))),
  job: guarded((key: string, jobId: string) =>
    fetchJson<JobDetail>(`${base(key)}/jobs/${seg(jobId)}`),
  ),
  gaps: guarded((key: string) => fetchJson<MapGaps>(`${base(key)}/gaps`)),
  confirmJob: guarded((key: string, jobId: string) =>
    postJson<{ confirmed: boolean; changed: boolean }>(
      `${base(key)}/jobs/${seg(jobId)}/confirm`,
      {},
    ),
  ),
}
