import type { WorkItem, WorkJob } from "@/lib/api/registry"
import type { JobDetail, MapDetail, RaciLine } from "@/lib/api/process-map"
import { flowOf } from "@/pages/map-model"

// Group and label work by the map job it serves (fork-owned; see FORK.md).

export const NOT_PLACED = "Not placed"

export interface JobOption {
  value: string
  label: string
  process: string
}

/** Every job of a map as a pick list, in flow order, labelled "Process › Job". */
export function jobOptions(map: MapDetail | null | undefined): JobOption[] {
  if (!map) return []
  return flowOf(map).flatMap((g) =>
    g.processes.flatMap((p) =>
      p.activities.flatMap((a) =>
        a.jobs.map((j) => ({
          value: j.ext_id,
          label: [p.node.title, a.name, j.title].filter(Boolean).join(" › "),
          process: p.node.title,
        })),
      ),
    ),
  )
}

export interface JobBucket {
  key: string
  title: string
  activity: string
  state: WorkJob["state"]
  rows: WorkItem[]
}
export interface ProcessBucket {
  /** Stable identity: the process id, or a fixed id for the two unplaced sections. */
  id: string
  title: string
  jobs: JobBucket[]
}

/**
 * Process, then job, then tickets. Rows arrive ordered by the server, so each
 * process and job is one run of rows; tickets with no placed job end the list
 * under "Not placed".
 */
export function groupByJob(items: WorkItem[]): ProcessBucket[] {
  const out: ProcessBucket[] = []
  for (const item of items) {
    const state = item.job?.state
    const placed = state === "placed" && !!item.job?.job
    const none = state === "none"
    const id = placed ? `process:${item.job?.process_id || item.job?.process || ""}` : none ? "none" : "unplaced"
    const process = placed ? item.job?.process || "No process" : none ? "Serves no job" : NOT_PLACED
    const key = placed ? (item.job?.job as string) : none ? "none" : "-"
    let p = out[out.length - 1]
    if (!p || p.id !== id) out.push((p = { id, title: process, jobs: [] }))
    let j = p.jobs[p.jobs.length - 1]
    if (!j || j.key !== key) {
      p.jobs.push(
        (j = {
          key,
          title: placed ? (item.job?.title ?? key) : "",
          activity: placed ? (item.job?.activity ?? "") : "",
          state: item.job?.state ?? "unplaced",
          rows: [],
        }),
      )
    }
    j.rows.push(item)
  }
  return out
}

const NAMES: Record<WorkJob["state"], string> = {
  placed: "Placed",
  suggested: "Suggested",
  none: "Serves no job",
  unplaced: "Not placed",
}
export const stateName = (state: WorkJob["state"]) => NAMES[state]

/** "Process › Activity › Job" for a placed job. */
export function jobPath(job: WorkJob): string {
  return [job.process, job.activity, job.title].filter(Boolean).join(" › ")
}

/** The roles holding a letter on a job's standard RACI. */
export function rolesWith(raci: JobDetail["raci"] | undefined, letter: string): string[] {
  const holds = (l: RaciLine) => (l.letters ?? [l.letter]).includes(letter)
  return (raci?.standard ?? []).filter(holds).map((l) => l.role)
}
