import { afterEach, beforeEach, expect, it, vi } from "vitest"

import { customRangeError, resolveDateWindow } from "./date-window"

beforeEach(() => vi.stubEnv("TZ", "America/Denver"))
afterEach(() => vi.unstubAllEnvs())

const seconds = (iso: string) => Date.parse(iso) / 1000

it("covers today plus the six local days before for 1 week", () => {
  // 9 pm on 10 June in Denver is already 11 June in UTC.
  expect(resolveDateWindow({ preset: "7d" }, new Date("2026-06-10T21:00:00-06:00"))).toEqual({
    start: seconds("2026-06-04T00:00:00-06:00"),
    end: seconds("2026-06-10T21:00:01-06:00"),
    timezone: "America/Denver",
  })
})

it.each([
  ["1h", 3600],
  ["12h", 12 * 3600],
  ["24h", 24 * 3600],
] as const)("covers exact hours for %s", (preset, length) => {
  const { start, end } = resolveDateWindow({ preset }, new Date("2026-03-08T12:00:00-06:00"))
  expect(end - start).toBe(length)
})

it.each([
  ["2026-03-08", 23],
  ["2026-11-01", 25],
])("covers the whole daylight saving day %s", (day, hours) => {
  const { start, end } = resolveDateWindow({ preset: "custom", from: day, to: day })
  expect((end - start) / 3600).toBe(hours)
})

it("starts at local midnight across a daylight saving change", () => {
  const { start } = resolveDateWindow({ preset: "7d" }, new Date("2026-03-10T12:00:00-06:00"))
  expect(start).toBe(seconds("2026-03-04T00:00:00-07:00"))
})

it("uses a half-hour offset", () => {
  vi.stubEnv("TZ", "Asia/Kolkata")
  expect(resolveDateWindow({ preset: "today" }, new Date("2026-06-10T03:00:00+05:30"))).toMatchObject({
    start: seconds("2026-06-10T00:00:00+05:30"),
    timezone: expect.stringMatching(/^Asia\/(Kolkata|Calcutta)$/),
  })
})

it("rejects missing, impossible and reversed custom dates", () => {
  expect(customRangeError("2026-02-01", "2026-02-28")).toBeNull()
  expect(customRangeError("", "2026-02-28")).toMatch(/Enter/)
  expect(customRangeError("2026-02-01", "2026-02-30")).toMatch(/Enter/)
  expect(customRangeError("0026-02-01", "2026-02-28")).toMatch(/Enter/)
  expect(customRangeError("2026-03-01", "2026-02-28")).toMatch(/after/)
})
