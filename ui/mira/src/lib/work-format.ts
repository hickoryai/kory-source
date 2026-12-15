import type { RegistryObject, WorkStatus } from "@/lib/api/registry"

// Names, dates and tones of the Work page's rows (fork-owned; see FORK.md).

export const STATUS_NAMES: Record<WorkStatus, string> = {
  progress: "In Progress",
  review: "In Review",
  todo: "Todo",
  backlog: "Backlog",
  done: "Done",
  canceled: "Canceled",
}

// Linear's priority numbers: 0 none, 1 urgent, 2 high, 3 medium, 4 low.
export const PRIORITY_NAMES = ["No priority", "Urgent", "High", "Medium", "Low"]

export function priorityName(item: Pick<RegistryObject, "priority" | "priority_label">): string {
  const p = item.priority ?? 0
  return item.priority_label || PRIORITY_NAMES[p] || PRIORITY_NAMES[0]
}

const SHORT = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", timeZone: "UTC" })
const LONG = new Intl.DateTimeFormat("en-US", {
  month: "short",
  day: "numeric",
  year: "numeric",
  timeZone: "UTC",
})
const EASTERN = new Intl.DateTimeFormat("en-US", {
  month: "short",
  day: "numeric",
  timeZone: "America/New_York",
})

/** A due date is a calendar date (``2026-12-12``), shown as written. */
export function dueDate(iso: string | undefined, long = false): string {
  if (!iso) return ""
  const d = new Date(`${iso.slice(0, 10)}T00:00:00Z`)
  return Number.isNaN(d.getTime()) ? iso : (long ? LONG : SHORT).format(d)
}

export function eventDate(epoch: number | undefined): string {
  return epoch && epoch > 0 ? EASTERN.format(new Date(epoch * 1000)) : ""
}

export const PILL = "inline-flex items-center whitespace-nowrap rounded-full px-2 py-px text-[11px]"
export const TONES = {
  neutral: "border text-muted-foreground",
  ok: "bg-green-100 text-green-700 dark:bg-green-950 dark:text-green-400",
  agent: "bg-yellow-100 text-yellow-700 dark:bg-yellow-950 dark:text-yellow-400",
  bad: "bg-red-100 text-red-700 dark:bg-red-950 dark:text-red-400",
}
