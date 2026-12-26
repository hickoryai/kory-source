import { afterEach, describe, expect, it, vi } from "vitest"

import { decisionDate } from "./decision-format"
import { localDate, localDateTime, localShortDate } from "./local-time"
import { dueDate } from "./work-format"

// 6:30 PM on Dec 11 in Denver, 8:30 PM in New York, and already Dec 12 in UTC and Kolkata.
const EVENING = Date.UTC(2026, 11, 12, 1, 30) / 1000

afterEach(() => vi.unstubAllEnvs())

describe("local time", () => {
  it.each([
    ["America/Denver", "Dec 11, 2026", "Dec 11, 2026, 6:30 PM MST"],
    ["Asia/Kolkata", "Dec 12, 2026", "Dec 12, 2026, 7:00 AM GMT+5:30"],
    ["UTC", "Dec 12, 2026", "Dec 12, 2026, 1:30 AM UTC"],
  ])("shows a moment on the viewer's own day in %s", (zone, day, time) => {
    vi.stubEnv("TZ", zone)
    expect(localDate(EVENING)).toBe(day)
    expect(localDate(new Date(EVENING * 1000).toISOString())).toBe(day)
    expect(localShortDate(EVENING)).toBe(day.replace(", 2026", ""))
    expect(decisionDate(EVENING)).toBe(day)
    expect(localDateTime(EVENING).replace(/\u202f/g, " ")).toBe(time)
  })

  it("shows a due date as written in every zone", () => {
    for (const zone of ["America/Denver", "Pacific/Auckland"]) {
      vi.stubEnv("TZ", zone)
      expect(dueDate("2026-12-12", true)).toBe("Dec 12, 2026")
    }
  })

  it("shows nothing for a missing or unreadable time", () => {
    for (const value of [null, undefined, 0, "", "not a time"]) expect(localDate(value)).toBe("")
    expect(decisionDate(0)).toBe("Unknown date")
  })
})
