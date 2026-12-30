/** The older finished work a reader opens in a zoom view. Pure. */
import { rowId, type PlanGraph, type PlanTicket } from "@/lib/api/plan-graph"

/** The whole graph, and the groups whose older work was asked for. */
export interface Older {
  full: PlanGraph | null
  opened: ReadonlySet<string>
}

/** Finished tickets of the whole graph that the windowed one does not send. */
export function olderRows(data: PlanGraph, older?: Older): PlanTicket[] {
  if (!older?.full) return []
  const sent = new Set(data.tickets.map(rowId))
  return older.full.tickets.filter((t) => !sent.has(rowId(t)) && (t.state === "done" || t.state === "canceled"))
}

/** The older rows of one group, when the reader opened it or a group above it. */
export const openedIn = (data: PlanGraph, older: Older | undefined, ids: string[], belongs: (t: PlanTicket) => boolean) =>
  ids.some((id) => older?.opened.has(id)) ? olderRows(data, older).filter(belongs) : []
