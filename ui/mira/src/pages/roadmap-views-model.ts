// Dates and data loading shared by the Calendar, Graph and Team views.

import type { Box, TeamSession as Session } from "@/lib/api/roadmap-views"
import { useAsync } from "@/lib/hooks"

import { dayNumber, fmt, weekday } from "./roadmap-model"

const DAY = 86_400_000

export const isoOf = (day: number) => new Date(day * DAY).toISOString().slice(0, 10)

/** Monday is 0. */
export const weekdayIndex = (day: number) => (new Date(day * DAY).getUTCDay() + 6) % 7

/** The first day of a month; `month` counts from January of `year` and may run over. */
export const monthStart = (year: number, month: number) => Date.UTC(year, month, 1) / DAY

export const yearOf = (day: number) => new Date(day * DAY).getUTCFullYear()

export const monthOf = (day: number) => new Date(day * DAY).getUTCMonth()

export type Scale = "week" | "month" | "quarter" | "year"

export interface Period {
  from: number
  to: number
}

/** The period `off` steps from the one holding `asOf`. A step of two weeks starts on a Monday. */
export function periodOf(scale: Scale, asOf: string, off: number): Period {
  const today = dayNumber(asOf)
  if (scale === "week") {
    const from = today - weekdayIndex(today) + 14 * off
    return { from, to: from + 13 }
  }
  const year = yearOf(today)
  if (scale === "month") {
    const month = monthOf(today) + off
    return { from: monthStart(year, month), to: monthStart(year, month + 1) - 1 }
  }
  if (scale === "quarter") {
    const month = (Math.floor(monthOf(today) / 3) + off) * 3
    return { from: monthStart(year, month), to: monthStart(year, month + 3) - 1 }
  }
  return { from: monthStart(year + off, 0), to: monthStart(year + off + 1, 0) - 1 }
}

/** What `fetch` returns for `stamp`, and nothing left over from the one before. */
export function useStamped<T>(stamp: string, fetch: () => Promise<T>) {
  const found = useAsync(() => fetch().then((value) => ({ stamp, value })), [stamp])
  return { value: found.data?.stamp === stamp ? found.data.value : null, failed: !!found.error }
}

export const SCALES: [Scale, string][] = [
  ["week", "Two weeks"],
  ["month", "Month"],
  ["quarter", "Quarter"],
  ["year", "Year"],
]

export const dayTitle = (iso: string, asOf: string) => `${weekday(iso)}, ${fmt(iso, asOf)}`

export const same = (a: string, b: string) => a.toLowerCase() === b.toLowerCase()

export interface BoxRow {
  id: string
  /** Shown on a box's first row only. */
  label: string
  session: Session | null
  status: string
}

/** A session that proved its box is matched by it; otherwise by the name it reports. */
export const onBox = (session: Session, box: Box) =>
  session.workstation_id ? session.workstation_id === box.id : same(session.workstation, box.name) || session.workstation === box.id

/** One row per live session on each box, and one for each box with none. */
export function boxRows(boxes: Box[], sessions: Session[]): BoxRow[] {
  const rows: BoxRow[] = []
  const placed = new Set<string>()
  for (const box of boxes) {
    const on = sessions.filter((s) => onBox(s, box))
    on.forEach((s) => placed.add(s.id))
    if (!on.length) rows.push({ id: box.id, label: box.name, session: null, status: box.status })
    on.forEach((s, i) => rows.push({ id: s.id, label: i ? "" : box.name, session: s, status: box.status }))
  }
  // A session can name a machine that is not registered as a workstation.
  for (const s of sessions.filter((s) => !placed.has(s.id)))
    rows.push({ id: s.id, label: s.workstation || "No box", session: s, status: "" })
  return rows
}
