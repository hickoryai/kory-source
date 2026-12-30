/** The older finished work a reader opens in a zoom view. Pure. */
import { rowId, type PlanGraph, type PlanTicket } from "@/lib/api/plan-graph"

/** The whole graph, and the groups whose older work was asked for. */
export interface Older {
  full: PlanGraph | null
  opened: ReadonlySet<string>
}

const finished = (t: PlanTicket) => t.state === "done" || t.state === "canceled"

/** Tickets of the whole graph that the windowed one does not send. */
function unsent(data: PlanGraph, older?: Older): PlanTicket[] {
  if (!older?.full) return []
  const sent = new Set(data.tickets.map(rowId))
  return older.full.tickets.filter((t) => !sent.has(rowId(t)))
}

/** The finished ones: the older work a reader can open. */
export const olderRows = (data: PlanGraph, older?: Older) => unsent(data, older).filter(finished)

/** The open ones: reopened or filed between the two reads. */
export const lateRows = (data: PlanGraph, older?: Older) => unsent(data, older).filter((t) => !finished(t))

/** The older rows, indexed once for a whole graph build. */
export function olderIndex(data: PlanGraph, older?: Older) {
  const rows = olderRows(data, older)
  const byItem = new Map<string, PlanTicket[]>()
  const byJob = new Map<string, PlanTicket[]>()
  const put = (by: Map<string, PlanTicket[]>, id: string, t: PlanTicket) => {
    const list = by.get(id)
    if (list) list.push(t)
    else by.set(id, [t])
  }
  for (const t of rows) {
    for (const ref of new Set(t.items)) put(byItem, ref, t)
    for (const job of new Set(t.jobs)) put(byJob, job, t)
  }
  return { rows, byItem, byJob }
}

/** One group's older rows, when the reader opened it or a group above it. */
export const openedIn = (older: Older | undefined, ids: string[], rows: PlanTicket[] = []) =>
  ids.some((id) => older?.opened.has(id)) ? rows : []
