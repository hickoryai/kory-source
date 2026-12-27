import { useState } from "react"

import type { DateWindow } from "@/lib/api"

// The dates chosen on the Dashboard and Activity pages. Both pages read the
// same saved choice, so it survives page changes and a reload of the tab.

export const DATE_PRESETS = [
  { value: "1h", label: "Last hour" },
  { value: "12h", label: "Last 12 hours" },
  { value: "24h", label: "Last 24 hours" },
  { value: "today", label: "Today" },
  { value: "7d", label: "1 week" },
  { value: "30d", label: "30 days" },
  { value: "90d", label: "90 days" },
] as const

type DatePreset = (typeof DATE_PRESETS)[number]["value"]

/** A named range, or two local calendar days ("YYYY-MM-DD"), both included. */
export type DateSelection =
  | { preset: DatePreset }
  | { preset: "custom"; from: string; to: string }

const DEFAULT_SELECTION: DateSelection = { preset: "7d" }
const STORAGE_KEY = "kory.date-window"
const EARLIEST_DAY = "2000-01-01"

const HOURS: Partial<Record<DatePreset, number>> = { "1h": 1, "12h": 12, "24h": 24 }
const DAYS: Partial<Record<DatePreset, number>> = { today: 1, "7d": 7, "30d": 30, "90d": 90 }

/** The local calendar day as "YYYY-MM-DD". */
export function localDay(date: Date): string {
  const month = String(date.getMonth() + 1).padStart(2, "0")
  const day = String(date.getDate()).padStart(2, "0")
  return `${date.getFullYear()}-${month}-${day}`
}

/** Local midnight of a "YYYY-MM-DD" day, moved by whole calendar days. */
function dayStart(day: string, offset = 0): number {
  const [year, month, date] = day.split("-").map(Number)
  return Math.floor(new Date(year, month - 1, date + offset).getTime() / 1000)
}

function isDay(value: unknown): value is string {
  return (
    typeof value === "string" &&
    /^\d{4}-\d{2}-\d{2}$/.test(value) &&
    value >= EARLIEST_DAY &&
    localDay(new Date(dayStart(value) * 1000)) === value
  )
}

/** Why a custom range cannot be used, or null when it can. */
export function customRangeError(from: string, to: string): string | null {
  if (!isDay(from) || !isDay(to)) return "Enter a start and an end date."
  if (from > to) return "The start date must not be after the end date."
  return null
}

/** The exact times a selection covers at `now`. The end is not included. */
export function resolveDateWindow(selection: DateSelection, now = new Date()): DateWindow {
  const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone
  if (selection.preset === "custom") {
    return { start: dayStart(selection.from), end: dayStart(selection.to, 1), timezone }
  }
  // One second past now, so a review saved this second is counted.
  const end = Math.floor(now.getTime() / 1000) + 1
  const hours = HOURS[selection.preset]
  const start = hours
    ? end - hours * 3600
    : // Whole calendar days, so a daylight saving change does not move midnight.
      dayStart(localDay(now), 1 - (DAYS[selection.preset] ?? 7))
  return { start, end, timezone }
}

function loadSelection(): DateSelection {
  try {
    const saved = JSON.parse(window.sessionStorage.getItem(STORAGE_KEY) ?? "null")
    if (saved?.preset === "custom" && customRangeError(saved.from, saved.to) === null) {
      return { preset: "custom", from: saved.from, to: saved.to }
    }
    const preset = DATE_PRESETS.find((p) => p.value === saved?.preset)
    if (preset) return { preset: preset.value }
  } catch {
    // Unreadable or blocked storage: open on the default.
  }
  return DEFAULT_SELECTION
}

/**
 * The shared date choice and the times it covers. `dateWindow` keeps its
 * identity until the choice changes or `refresh` moves it up to the current
 * time, so every read on a page can depend on it and cover the same times.
 */
export function useDateWindow() {
  const [state, setState] = useState(() => {
    const selection = loadSelection()
    return { selection, dateWindow: resolveDateWindow(selection) }
  })

  const select = (selection: DateSelection) => {
    try {
      window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(selection))
    } catch {
      // Blocked storage: the choice still applies to this page.
    }
    setState({ selection, dateWindow: resolveDateWindow(selection) })
  }

  const refresh = () =>
    setState(({ selection }) => ({ selection, dateWindow: resolveDateWindow(selection) }))

  return { ...state, select, refresh }
}
