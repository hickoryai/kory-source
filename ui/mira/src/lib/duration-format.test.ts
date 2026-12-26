import { expect, it } from "vitest"

import { formatMinutes, formatMinuteTick } from "./duration-format"

it.each([
  [3_268_800, "54m"],
  [1_968_300, "33m"],
  [5_700_000, "95m"],
  [60_000, "1m"],
  [59_999, "<1m"],
  [0, "<1m"],
  [null, "—"],
  [undefined, "—"],
  [Number.NaN, "—"],
  [-1, "—"],
])("shows %s ms as %s", (ms, text) => {
  expect(formatMinutes(ms)).toBe(text)
})

it.each([
  [7_500_000, "125m"],
  [10_000_000, "167m"],
  [6_000_000, "100m"],
  [2_500_000, "42m"],
  [30_000, "0.5m"],
])("labels the %s ms gridline as %s", (ms, text) => {
  expect(formatMinuteTick(ms)).toBe(text)
})
