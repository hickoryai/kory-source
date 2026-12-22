import { expect, it } from "vitest"

import { formatMinutes } from "./duration-format"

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
