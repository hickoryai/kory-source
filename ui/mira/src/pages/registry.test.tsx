import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { afterEach, beforeEach, expect, it, vi } from "vitest"

import { registryApi, type AnchorGroup } from "@/lib/api/registry"

import { RegistryPage } from "./registry"

vi.mock("@/lib/auth", () => ({ useAuth: () => ({ user: null }) }))

const group = (n: number): AnchorGroup => ({
  repo_platform: "github", repo: "example/widget", path: `src/${n}.py`, qualified_name: "run",
  symbol_kind: "function", anchor_id: "", resolution_status: "",
  objects: [{ id: `dec_${n}`, title: `Choice ${n}`, status: "recorded", kind: "decision" }],
})

beforeEach(() => {
  vi.spyOn(registryApi, "queue").mockResolvedValue([])
  vi.spyOn(registryApi, "concepts").mockResolvedValue([])
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

/** The route over `list`, which a test may change between two clicks. */
const serve = (list: AnchorGroup[]) =>
  vi.spyOn(registryApi, "anchors").mockImplementation(async (limit, offset) => ({
    items: list.slice(offset, offset + limit),
    total: list.length,
  }))
const groups = (from: number, to: number) => Array.from({ length: to - from }, (_, n) => group(from + n))
const shown = () => screen.queryAllByText(/^dec_/).map((row) => Number(row.textContent!.match(/^dec_(-?\d+)/)![1]))
const range = (from: number, to: number) => Array.from({ length: to - from }, (_, n) => from + n)
/** Clicks and waits for the read to end. */
const turn = async (name: "Next" | "Previous") => {
  fireEvent.click(screen.getByRole("button", { name }))
  await vi.waitFor(() => expect(screen.queryByText("Loading...")).toBeNull())
}

const openTab = () => fireEvent.mouseDown(screen.getByRole("tab", { name: "Anchors" }), { button: 0 })

it("reads anchors only once their tab is open, a page at a time", async () => {
  const anchors = serve(groups(0, 250))
  render(<RegistryPage />)
  await screen.findByText("No open conflicts.")
  expect(anchors).not.toHaveBeenCalled()

  openTab()
  expect(await screen.findByText(/Choice 0$/)).toBeTruthy()
  expect(screen.getByText("1–100 of 250 records")).toBeTruthy()
  expect(anchors.mock.calls).toEqual([[100, 0]])

  fireEvent.click(screen.getByRole("button", { name: "Next" }))
  expect(await screen.findByText(/Choice 100$/)).toBeTruthy()
  // One record more than a page: the last one on screen, to see that the list did not move.
  expect(anchors.mock.calls.at(-1)).toEqual([101, 99])
  fireEvent.click(screen.getByRole("button", { name: "Next" }))
  expect(await screen.findByText("201–250 of 250 records")).toBeTruthy()
  expect(screen.getByRole("button", { name: "Next" }).hasAttribute("disabled")).toBe(true)
})

it("shows a failed first read as an error, and Retry reads it again", async () => {
  const anchors = vi
    .spyOn(registryApi, "anchors")
    .mockResolvedValue({ items: [group(0)], total: 1 })
    .mockRejectedValueOnce(new Error("Database unavailable"))
  render(<RegistryPage />)
  openTab()
  expect(await screen.findByText("Database unavailable")).toBeTruthy()
  expect(screen.queryByText("No anchors yet.")).toBeNull()

  fireEvent.click(screen.getByRole("button", { name: "Retry" }))
  expect(await screen.findByText(/Choice 0/)).toBeTruthy()
  expect(screen.queryByText("Database unavailable")).toBeNull()
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull()
  expect(anchors.mock.calls).toEqual([[100, 0], [100, 0]])
})

it("asks for no earlier page once the tab is closed", async () => {
  let answer: (page: { items: AnchorGroup[]; total: number }) => void = () => {}
  const anchors = vi
    .spyOn(registryApi, "anchors")
    .mockResolvedValueOnce({ items: [group(0)], total: 101 })
    .mockReturnValueOnce(new Promise((resolve) => (answer = resolve)))
  render(<RegistryPage />)
  openTab()
  await screen.findByText("1–100 of 101 records")
  fireEvent.click(screen.getByRole("button", { name: "Next" }))
  fireEvent.mouseDown(screen.getByRole("tab", { name: "Concepts" }), { button: 0 })
  await vi.waitFor(() => expect(screen.queryByText(/Choice 0/)).toBeNull())

  answer({ items: [], total: 100 })
  await new Promise((resolve) => setTimeout(resolve, 0))
  expect(anchors).toHaveBeenCalledTimes(2)
})

it("keeps rows, range and buttons on the page that loaded when the next one fails", async () => {
  const anchors = serve(groups(0, 250))
  render(<RegistryPage />)
  openTab()
  await screen.findByText("1–100 of 250 records")

  anchors.mockRejectedValueOnce(new Error("Database unavailable"))
  fireEvent.click(screen.getByRole("button", { name: "Next" }))
  expect(await screen.findByText("Database unavailable")).toBeTruthy()
  expect(await screen.findByText("1–100 of 250 records")).toBeTruthy()
  expect(shown()).toEqual(range(0, 100))
  expect(screen.getByRole("button", { name: "Previous" }).hasAttribute("disabled")).toBe(true)

  fireEvent.click(screen.getByRole("button", { name: "Next" }))
  expect(await screen.findByText("101–200 of 250 records")).toBeTruthy()
  expect(shown()).toEqual(range(100, 200))
  expect(screen.queryByText("Database unavailable")).toBeNull()
  expect(anchors.mock.calls.map(([, offset]) => offset)).toEqual([0, 99, 99])
})

it.each([
  { left: 100, offsets: [0, 99, 0], text: /Choice 0$/ },
  { left: 0, offsets: [0, 99], text: "No anchors yet." },
])("goes back to the last page when the list shrinks to $left records", async ({ left, offsets, text }) => {
  const list = groups(0, 101)
  const anchors = serve(list)
  render(<RegistryPage />)
  openTab()
  await screen.findByText("1–100 of 101 records")

  list.splice(left)
  fireEvent.click(screen.getByRole("button", { name: "Next" }))
  await vi.waitFor(() => expect(anchors.mock.calls.map(([, offset]) => offset)).toEqual(offsets))
  expect(await screen.findByText(text)).toBeTruthy()
  expect(screen.queryByRole("button", { name: "Next" })).toBeNull()
})

it("says that the first page is loading, also after Retry", async () => {
  let settle: { resolve: (page: { items: AnchorGroup[]; total: number }) => void; reject: (e: Error) => void }
  const anchors = vi
    .spyOn(registryApi, "anchors")
    .mockImplementation(() => new Promise((resolve, reject) => (settle = { resolve, reject })))
  render(<RegistryPage />)
  openTab()
  expect(await screen.findByText("Loading...")).toBeTruthy()

  settle!.reject(new Error("Database unavailable"))
  fireEvent.click(await screen.findByRole("button", { name: "Retry" }))
  expect(await screen.findByText("Loading...")).toBeTruthy()
  await vi.waitFor(() => expect(anchors).toHaveBeenCalledTimes(2))

  settle!.resolve({ items: [group(0)], total: 1 })
  expect(await screen.findByText(/Choice 0/)).toBeTruthy()
  expect(screen.queryByText("Loading...")).toBeNull()
})

it("keeps apart anchors that differ only by platform", async () => {
  const errors = vi.spyOn(console, "error").mockImplementation(() => {})
  const on = (platform: string, n: number): AnchorGroup => ({
    ...group(n), path: "src/same.py", repo_platform: platform,
  })
  serve([on("github", 1), on("gitlab", 2), ...groups(3, 101), on("gitlab", 2)])
  render(<RegistryPage />)
  openTab()
  expect(await screen.findByText(/Choice 1$/)).toBeTruthy()
  expect(screen.getByText(/Choice 2$/)).toBeTruthy()

  fireEvent.click(screen.getByRole("button", { name: "Next" }))
  await screen.findByText("101–101 of 101 records")
  expect(shown()).toEqual([2])
  expect(errors).not.toHaveBeenCalled()
})

// Records -200 to -1 sort before record 0. Each case changes the list between the two clicks.
it.each<{ name: string; change: (list: AnchorGroup[]) => void; next: number[]; reads: number }>([
  { name: "nothing changed", change: () => {}, next: range(100, 200), reads: 1 },
  { name: "one was added before", change: (l) => l.unshift(group(-1)), next: range(100, 200), reads: 2 },
  { name: "one was removed before", change: (l) => l.splice(5, 1), next: range(100, 200), reads: 3 },
  // Check the adjacent window for the old edge before settling on the nearest surviving row.
  { name: "the last one shown was removed", change: (l) => l.splice(99, 1), next: range(100, 200), reads: 4 },
  { name: "the last 30 shown were removed", change: (l) => l.splice(70, 30), next: range(100, 200), reads: 4 },
  {
    name: "one was added and another removed, so the count is the same",
    change: (l) => { l.splice(5, 1); l.push(group(400)) },
    next: range(100, 200), reads: 3,
  },
  { name: "one was added right after the page", change: (l) => l.splice(100, 0, group(999)), next: [999, ...range(100, 199)], reads: 1 },
  { name: "150 were added before", change: (l) => l.unshift(...groups(-150, 0)), next: range(100, 200), reads: 4 },
  { name: "200 were added before", change: (l) => l.unshift(...groups(-200, 0)), next: range(100, 200), reads: 4 },
])("Next repeats and skips nothing when $name", async ({ change, next, reads }) => {
  const list = groups(0, 400)
  const anchors = serve(list)
  render(<RegistryPage />)
  openTab()
  await screen.findByText("1–100 of 400 records")
  expect(shown()).toEqual(range(0, 100))

  change(list)
  anchors.mockClear()
  await turn("Next")
  expect(shown()).toEqual(next)
  expect(anchors.mock.calls.length).toBeLessThanOrEqual(reads)
  const first = list.findIndex((g) => g.objects[0].id === `dec_${next[0]}`)
  expect(screen.getByText(`${first + 1}–${first + 100} of ${list.length} records`)).toBeTruthy()
})

it.each<{ name: string; change: (list: AnchorGroup[]) => void; previous: number[] }>([
  { name: "nothing changed", change: () => {}, previous: range(100, 200) },
  { name: "one was added before", change: (l) => l.unshift(group(-1)), previous: range(100, 200) },
  { name: "one was removed before", change: (l) => l.splice(5, 1), previous: range(100, 200) },
  { name: "the first one shown was removed", change: (l) => l.splice(200, 1), previous: range(100, 200) },
])("Previous repeats and skips nothing when $name", async ({ change, previous }) => {
  const list = groups(0, 400)
  serve(list)
  render(<RegistryPage />)
  openTab()
  await screen.findByText("1–100 of 400 records")
  await turn("Next")
  await turn("Next")
  expect(shown()).toEqual(range(200, 300))

  change(list)
  await turn("Previous")
  expect(shown()).toEqual(previous)
})

it("Previous reaches the start of the list when fewer than a page are before", async () => {
  const list = groups(0, 250)
  serve(list)
  render(<RegistryPage />)
  openTab()
  await screen.findByText("1–100 of 250 records")
  list.splice(0, 40)
  await turn("Next")
  expect(shown()).toEqual(range(100, 200))

  await turn("Previous")
  expect(shown()).toEqual(range(40, 140))
  expect(screen.getByRole("button", { name: "Previous" }).hasAttribute("disabled")).toBe(true)
})

it("cuts an anchor with many records at the record", async () => {
  // One file holds records 50 to 249.
  const records = range(0, 300).map((n) => ({ n, path: n >= 50 && n < 250 ? "src/busy.py" : `src/${n}.py` }))
  vi.spyOn(registryApi, "anchors").mockImplementation(async (limit, offset) => {
    const items: AnchorGroup[] = []
    for (const { n, path } of records.slice(offset, offset + limit)) {
      if (items.at(-1)?.path === path) items.at(-1)!.objects.push(...group(n).objects)
      else items.push({ ...group(n), path })
    }
    return { items, total: records.length }
  })
  render(<RegistryPage />)
  openTab()
  await screen.findByText("1–100 of 300 records")
  records.splice(60, 1)
  await turn("Next")
  expect(shown()).toEqual(range(100, 200))
  expect(screen.getAllByText(/busy\.py/)).toHaveLength(1)
})

it("knows the last record shown again after its file was renamed", async () => {
  const list = groups(0, 400).map((g, n) => ({ ...g, anchor_id: `sym-${n}` }))
  serve(list)
  render(<RegistryPage />)
  openTab()
  await screen.findByText("1–100 of 400 records")
  list[99] = { ...list[99], path: "src/renamed.py", resolution_status: "renamed" }
  list.unshift(group(-1))
  await turn("Next")
  expect(shown()).toEqual(range(100, 200))
})

it("Next goes on from the last record shown when 101 were added just before it", async () => {
  const list = groups(0, 400)
  const anchors = serve(list)
  render(<RegistryPage />)
  openTab()
  await screen.findByText("1–100 of 400 records")
  list.splice(99, 0, ...groups(1000, 1101))
  anchors.mockClear()
  await turn("Next")
  expect(shown()).toEqual(range(100, 200))
  expect(anchors.mock.calls.length).toBeLessThanOrEqual(3)
})

it("Previous goes on from the first record shown when 101 were added right after it", async () => {
  const list = groups(0, 400)
  serve(list)
  render(<RegistryPage />)
  openTab()
  await screen.findByText("1–100 of 400 records")
  await turn("Next")
  await turn("Next")
  list.splice(201, 0, ...groups(1000, 1101))
  await turn("Previous")
  expect(shown()).toEqual(range(100, 200))
})

// Two stored paths of one record that resolve to one symbol look the same in an answer.
const twin = (): AnchorGroup => ({ ...group(5000), anchor_id: "sym-twin", path: "src/new.py" })

it.each([
  { gap: 1, removed: 2 },
  { gap: 5, removed: 1 },
  { gap: 5, removed: 6 },
])("Next takes no lookalike $gap records on for the last one shown, after $removed left", async ({ gap, removed }) => {
  const list = groups(0, 400)
  list[99] = twin()
  list[100 + gap] = twin()
  const after = list.slice(100, 200).map((g) => Number(g.objects[0].id.slice(4)))
  serve(list)
  render(<RegistryPage />)
  openTab()
  await screen.findByText("1–100 of 400 records")
  list.splice(3, removed)
  await turn("Next")
  expect(shown()).toEqual(after)
})

it.each([
  { gap: 1, added: 2 },
  { gap: 5, added: 6 },
])("Previous takes no lookalike $gap records back for the first one shown, after $added came", async ({ gap, added }) => {
  const list = groups(0, 400)
  list[200] = twin()
  list[199 - gap] = twin()
  const before = list.slice(100, 200).map((g) => Number(g.objects[0].id.slice(4)))
  serve(list)
  render(<RegistryPage />)
  openTab()
  await screen.findByText("1–100 of 400 records")
  await turn("Next")
  await turn("Next")
  list.unshift(...groups(1000, 1000 + added))
  await turn("Previous")
  expect(shown()).toEqual(before)
})

it.each<{ name: string; move: (list: AnchorGroup[], call: number) => void }>([
  { name: "grows", move: (l, call) => l.unshift(group(-call)) },
  { name: "shrinks", move: (l) => l.splice(0, 60) },
  { name: "is replaced and shrinks", move: (l, call) => l.splice(0, l.length, ...groups(call * 1000, call * 1000 + 300 - call * 40)) },
])("reads at most six times for one click when the list $name before each answer", async ({ move }) => {
  const list = groups(0, 400)
  const anchors = serve(list)
  render(<RegistryPage />)
  openTab()
  await screen.findByText("1–100 of 400 records")
  let calls = 0
  anchors.mockImplementation(async (limit, offset) => {
    calls += 1
    move(list, calls)
    return { items: list.slice(offset, offset + limit), total: list.length }
  })
  await turn("Next")
  expect(calls).toBeLessThanOrEqual(6)
  expect(shown().length).toBeGreaterThan(0)
  expect(screen.queryByText(/Try again/)).toBeNull()
})

it("asks to try again when the list keeps shrinking away from the page", async () => {
  const list = groups(0, 400)
  const anchors = serve(list)
  render(<RegistryPage />)
  openTab()
  await screen.findByText("1–100 of 400 records")
  // Each answer ends just before the place that was asked for.
  anchors.mockClear()
  anchors.mockImplementation(async (_limit, offset) => ({ items: [], total: Math.max(1, offset) }))
  await turn("Next")
  expect(await screen.findByText(/Try again/)).toBeTruthy()
  expect(anchors.mock.calls.length).toBeLessThanOrEqual(6)
  expect(shown()).toEqual(range(0, 100))
})

it("pages by position when no record it showed is left, and reads no range twice", async () => {
  const list = groups(0, 400)
  const anchors = serve(list)
  render(<RegistryPage />)
  openTab()
  await screen.findByText("1–100 of 400 records")
  list.splice(0, 400, ...groups(1000, 1400))
  anchors.mockClear()
  await turn("Next")
  expect(shown()).toEqual(range(1100, 1200))
  expect(anchors.mock.calls).toEqual([[101, 99], [200, 0], [200, 100]])
})

/** Opens the tab and turns to the page that starts at `offset`. */
const openAt = async (offset: number, total: number) => {
  render(<RegistryPage />)
  openTab()
  await screen.findByText(`1–100 of ${total} records`)
  for (let at = 0; at < offset; at += 100) await turn("Next")
}
const ids = (list: AnchorGroup[]) => list.map((g) => Number(g.objects[0].id.slice(4)))

it("Previous shows all that is left when the list ends before the page", async () => {
  const list = groups(0, 400)
  serve(list)
  await openAt(200, 400)
  list.splice(80)
  await turn("Previous")
  expect(shown()).toEqual(range(0, 80))
  expect(screen.queryByText(/Try again/)).toBeNull()
})

it.each([{ indexed: true }, { indexed: false }])(
  "Next uses no place from an older answer (index ids: $indexed)",
  async ({ indexed }) => {
    const list = groups(0, 400).map((g, n) => (indexed ? { ...g, anchor_id: `sym-${n}` } : g))
    const longer = [...groups(1000, 1100), ...list]
    const anchors = serve(list)
    await openAt(0, 400)
    // The records come back out right after the first answer that holds the edge.
    let found = false
    anchors.mockImplementation(async (limit, offset) => {
      const now = found ? list : longer
      found ||= offset <= 199 && offset + limit > 199
      return { items: now.slice(offset, offset + limit), total: now.length }
    })
    await turn("Next")
    expect(shown()).toEqual(range(100, 200))
  },
)

it("Next repeats nothing when a lookalike came just before the last one shown", async () => {
  const list = groups(0, 400)
  list[99] = twin()
  serve(list)
  await openAt(0, 400)
  list.splice(3, 1)
  list.splice(98, 0, twin())
  await turn("Next")
  expect(shown()).toEqual(range(100, 200))
})

// Records 40 to 99 and a block that looks the same, as after the rename of a file with many records.
it.each([{ removed: 0 }, { removed: 1 }])("Next does not jump past a block of lookalikes, $removed removed", async ({ removed }) => {
  const list = groups(0, 400).map((g, n) => ({ ...g, anchor_id: `sym-${n}` }))
  list.splice(105, 60, ...list.slice(40, 100))
  const after = ids(list.slice(100, 200))
  serve(list)
  await openAt(0, 400)
  list.splice(70, removed)
  await turn("Next")
  expect(shown()).toEqual(after)
})

it.each([{ removed: 0 }, { removed: 1 }])("Previous does not jump past a block of lookalikes, $removed removed", async ({ removed }) => {
  const list = groups(0, 400).map((g, n) => ({ ...g, anchor_id: `sym-${n}` }))
  list.splice(135, 60, ...list.slice(200, 260))
  const before = ids(list.slice(100, 200))
  serve(list)
  await openAt(200, 400)
  list.splice(230, removed)
  await turn("Previous")
  expect(shown()).toEqual(before)
})

it("Next takes no lookalike for the last one shown after that one was removed", async () => {
  const list = groups(0, 400)
  list[99] = twin()
  list[105] = twin()
  serve(list)
  await openAt(0, 400)
  list.splice(99, 1)
  await turn("Next")
  expect(shown()).toEqual(ids(list.slice(99, 199)))
})

it("Previous takes no lookalike for the first one shown after that one was removed", async () => {
  const list = groups(0, 400)
  list[200] = twin()
  list[194] = twin()
  serve(list)
  await openAt(200, 400)
  list.splice(200, 1)
  await turn("Previous")
  expect(shown()).toEqual(ids(list.slice(100, 200)))
})

const indexed = (n: number): AnchorGroup => ({ ...group(n), anchor_id: `sym-${n}` })

it("Next misses no new record in front of several lookalikes of removed ones", async () => {
  const list = groups(0, 400)
  list.splice(98, 2, indexed(98), indexed(99))
  serve(list)
  await openAt(0, 400)
  const copies = list.splice(98, 2)
  list.splice(99, 0, ...copies)
  await turn("Next")
  expect(shown()).toEqual([100, 98, 99, ...range(101, 198)])
})

it("Previous misses no new record behind several lookalikes of removed ones", async () => {
  const list = groups(0, 400)
  list.splice(200, 2, indexed(200), indexed(201))
  serve(list)
  await openAt(200, 400)
  const copies = list.splice(200, 2)
  list.splice(199, 0, ...copies)
  await turn("Previous")
  expect(shown()).toEqual([...range(102, 199), 200, 201, 199])
})

it("Next prefers the first record shown to a lone lookalike of the last one", async () => {
  const list = groups(0, 400)
  list[99] = indexed(99)
  serve(list)
  await openAt(0, 400)
  list.splice(1, 99, ...groups(1000, 1099))
  list.splice(250, 0, indexed(99))
  list.push(...groups(2000, 2249))
  await turn("Next")
  expect(shown()).toEqual([...range(1000, 1099), 100])
})

it.each([1, 5, 50, 95, 99])("Next repeats nothing when one was added at %i among records with index ids", async (at) => {
  const list = range(0, 400).map(indexed)
  serve(list)
  await openAt(0, 400)
  list.splice(at, 0, indexed(1000))
  await turn("Next")
  expect(shown()).toEqual(range(100, 200))
})

it.each([201, 205, 250, 299])("Previous repeats nothing when one was added at %i among records with index ids", async (at) => {
  const list = range(0, 400).map(indexed)
  serve(list)
  await openAt(200, 400)
  list.splice(at, 0, indexed(1000))
  await turn("Previous")
  expect(shown()).toEqual(range(100, 200))
})

// The lookalikes are far more than the records left, but the count does not put the edge there.
it.each([1, 20])("Next stops at a new record in front of a long block of lookalikes, %i left", async (left) => {
  const list = range(0, 400).map(indexed)
  serve(list)
  await openAt(0, 400)
  list.splice(left, 0, indexed(1000))
  list.pop()
  await turn("Next")
  expect(shown()).toEqual([1000, ...range(left, left + 99)])
})

it.each([1, 20])("Previous stops at a new record behind a long block of lookalikes, %i left", async (left) => {
  const list = range(0, 400).map(indexed)
  serve(list)
  await openAt(200, 400)
  list.splice(300 - left, 0, indexed(1000))
  list.shift()
  await turn("Previous")
  expect(shown()).toEqual([...range(201 - left, 300 - left), 1000])
})

it("Next sees a new record that is far in front of the lookalikes of removed ones", async () => {
  // Every other record has an index id. The last 60 shown were removed, and those with one came back.
  const list = groups(0, 400).map((g, n) => (n % 2 ? g : indexed(n)))
  serve(list)
  await openAt(0, 400)
  const back = list.splice(40, 60).filter((g) => g.anchor_id)
  list.splice(41, 0, ...back)
  await turn("Next")
  expect(shown()[0]).toBe(100)
})

it("Previous sees a new record that is far behind the lookalikes of removed ones", async () => {
  const list = groups(0, 400).map((g, n) => (n % 2 ? indexed(n) : g))
  serve(list)
  await openAt(200, 400)
  const back = list.splice(200, 60).filter((g) => g.anchor_id)
  list.splice(199, 0, ...back)
  await turn("Previous")
  expect(shown().at(-1)).toBe(199)
})

it.each([2, 3, 30])("Next stops at a new record between one record left and %i lookalikes", async (many) => {
  const list = range(0, 400).map(indexed)
  serve(list)
  await openAt(0, 400)
  list.splice(0, 100, indexed(1), indexed(1000), ...range(100 - many, 100).map(indexed))
  list.pop() // Else the count puts the edge at the last lookalike, as after a plain insert.
  await turn("Next")
  expect(shown()[0]).toBe(1000)
})

it.each([2, 3, 30])("Previous stops at a new record between one record left and %i lookalikes", async (many) => {
  const list = range(0, 400).map(indexed)
  serve(list)
  await openAt(200, 400)
  list.splice(200, 100, ...range(200, 200 + many).map(indexed), indexed(1000), indexed(298))
  list.shift()
  await turn("Previous")
  expect(shown().at(-1)).toBe(1000)
})

it("Next keeps a new row before a partial run that includes a twin of the first match", async () => {
  const list = range(0, 400).map(indexed)
  serve(list)
  await openAt(0, 400)
  list.splice(0, 100, indexed(1), indexed(1000), indexed(1), indexed(98), indexed(99))
  list.pop()
  await turn("Next")
  expect(shown()[0]).toBe(1000)
})

it("Next keeps a new row inside the displayed sequence before a complete duplicate page", async () => {
  const list = [...range(0, 100), ...range(0, 100), ...range(200, 400)].map(indexed)
  serve(list)
  await openAt(0, 400)
  list.splice(99, 1)
  list.splice(1, 0, indexed(1000))
  await turn("Next")
  expect(shown()[0]).toBe(1000)
})

it("Next keeps the earlier boundary when an adjacent probe only finds two lookalikes", async () => {
  const list = range(0, 400).map(indexed)
  list.splice(200, 2, indexed(98), indexed(99))
  serve(list)
  await openAt(0, 400)
  list.splice(1, 99, ...range(1000, 1099).map(indexed))
  await turn("Next")
  expect(shown()[0]).toBe(1000)
})

it.each([
  { end: 50, removed: 1, repeated: false },
  { end: 50, removed: 1, repeated: true },
  { end: 49, removed: 49, repeated: true },
])("Next uses the edge two reads confirm after $removed displayed rows are deleted (repeated key: $repeated)", async ({ end, removed, repeated }) => {
  const list = range(0, 500).map(indexed)
  if (repeated) list[end] = indexed(0)
  const anchors = serve(list)
  await openAt(0, 500)
  list.splice(end - removed + 1, removed)
  list.unshift(indexed(0), ...range(1000, 1199).map(indexed))
  list.splice(500)
  anchors.mockClear()
  await turn("Next")
  expect(shown()[0]).toBe(100)
  expect(anchors.mock.calls.length).toBeLessThanOrEqual(6)
})

it("Next skips isolated lookalikes before the intact page", async () => {
  const list = range(0, 400).map(indexed)
  serve(list)
  await openAt(0, 400)
  list.unshift(indexed(0), indexed(1000), indexed(1), indexed(1001))
  list.splice(104, 0, indexed(1002))
  await turn("Next")
  expect(shown()[0]).toBe(1002)
})

it.each([
  { from: 0, to: 2, total: 400 },
  { from: 98, to: 100, total: 400 },
  { from: 98, to: 100, total: 402 },
  { from: 97, to: 100, total: 400 },
  { from: 20, to: 80, total: 400 },
])("Next finds the intact page after lookalikes for rows $from to $to ($total rows)", async ({ from, to, total }) => {
  const list = range(0, 400).map(indexed)
  const anchors = serve(list)
  await openAt(0, 400)
  list.unshift(...range(from, to).map(indexed), indexed(1000))
  list.splice(total)
  anchors.mockClear()
  await turn("Next")
  expect(shown()).toEqual(range(100, 200))
  expect(anchors.mock.calls.length).toBeLessThanOrEqual(6)
})

it.each([400, 399])("Next searches an adjacent window when the only match ends before the edge (%i rows)", async (total) => {
  const list = groups(0, 400)
  const anchors = serve(list)
  await openAt(0, 400)
  list.splice(99, 0, ...groups(1000, 1101))
  list.splice(total)
  anchors.mockClear()
  await turn("Next")
  expect(shown()).toEqual(range(100, 200))
  expect(anchors.mock.calls.length).toBeLessThanOrEqual(6)
})

it("Next keeps the surviving edge before a complete duplicate of the displayed rows", async () => {
  const list = range(0, 400).map(indexed)
  const anchors = serve(list)
  await openAt(0, 400)
  list.shift()
  list.splice(99, 0, indexed(1000), ...range(0, 100).map(indexed))
  list.splice(400)
  anchors.mockClear()
  await turn("Next")
  expect(shown()[0]).toBe(1000)
  expect(anchors.mock.calls.length).toBeLessThanOrEqual(6)
})

it.each([
  { name: "before a single surviving edge", prefix: [...range(1, 61), 1000, 99], next: [1000, 99, ...range(0, 98)] },
  { name: "after a surviving suffix", prefix: [...range(60, 100), 1000], next: [1000, ...range(0, 99)] },
])("Next keeps the new row $name when a complete duplicate follows", async ({ prefix, next }) => {
  const list = range(0, 400).map(indexed)
  const anchors = serve(list)
  await openAt(0, 400)
  list.splice(0, 100, ...[...prefix, ...range(0, 100)].map(indexed))
  list.splice(400)
  anchors.mockClear()
  await turn("Next")
  expect(shown()).toEqual(next)
  expect(anchors.mock.calls.length).toBeLessThanOrEqual(6)
})

it.each([
  { name: "a new row comes before a complete copy", removed: 97, skip: 0, insert: true, removeTail: true, append: false, next: [1000, ...range(0, 99)] },
  { name: "the count points to a complete copy after a new row", removed: 97, skip: 0, insert: true, removeTail: true, append: true, next: [1000, ...range(0, 99)] },
  { name: "a complete copy follows directly", removed: 97, skip: 0, insert: false, removeTail: true, append: true, next: range(0, 100) },
  { name: "the count points to an incomplete copy", removed: 97, skip: 1, insert: true, removeTail: false, append: false, next: [1000, ...range(1, 100)] },
  { name: "only the exact-path edge survives", removed: 99, skip: 0, insert: true, removeTail: false, append: false, next: [1000, ...range(0, 99)] },
])("Next keeps the surviving edge when $name", async ({ removed, skip, insert, removeTail, append, next }) => {
  const list = range(0, 150).map(indexed)
  const anchors = serve(list)
  await openAt(0, 150)
  const copies = list.slice(skip, 100).map((row) => ({ ...row, path: `copy/${row.path}` }))
  list.splice(0, removed)
  if (removeTail) list.pop()
  const added = insert ? [indexed(1000), ...copies] : copies
  list.splice(100 - removed, 0, ...added)
  if (append) list.push(indexed(1001))
  anchors.mockClear()
  await turn("Next")
  expect(shown()).toEqual(next)
  expect(anchors.mock.calls.length).toBeLessThanOrEqual(6)
})

it("Next uses the intact page when an earlier suffix has different paths", async () => {
  const list = range(0, 150).map(indexed)
  const anchors = serve(list)
  await openAt(0, 150)
  const copies = list.slice(1, 100).map((row) => ({ ...row, path: `copy/${row.path}` }))
  list.unshift(...copies, indexed(1000))
  list.push(indexed(1001))
  anchors.mockClear()
  await turn("Next")
  expect(shown()).toEqual([...range(100, 150), 1001])
  expect(anchors.mock.calls.length).toBeLessThanOrEqual(6)
})

it("Next includes the different-path copy immediately beside a surviving edge", async () => {
  const list = range(0, 150).map(indexed)
  const anchors = serve(list)
  await openAt(0, 150)
  const copies = list.slice(0, 100).map((row) => ({ ...row, path: `copy/${row.path}` }))
  const adjacent = { ...list[99], path: "copy/adjacent.py" }
  list.splice(0, 99)
  list.splice(1, 0, adjacent, indexed(1000), ...copies)
  anchors.mockClear()
  await turn("Next")
  expect(screen.queryAllByText(/^example\/widget /)[0].textContent).toContain(adjacent.path)
  expect(shown()).toEqual([99, 1000, ...range(0, 98)])
  expect(anchors.mock.calls.length).toBeLessThanOrEqual(6)
})

it("Next rechecks the stored path if the surviving edge moves between reads", async () => {
  const list = range(0, 150).map(indexed)
  const anchors = serve(list)
  await openAt(0, 150)
  const edge = list[99]
  const adjacent = { ...edge, path: "copy/adjacent.py" }
  const replacement = { ...edge, path: "copy/replacement.py" }
  const copies = list.slice(80, 100).map((row) => ({ ...row, path: `copy/${row.path}` }))
  list.splice(0, 100, ...range(2000, 2120).map(indexed), edge, adjacent, indexed(1000),
    ...range(3000, 3008).map(indexed), ...copies)
  anchors.mockClear()
  anchors.mockImplementation(async (limit, offset) => {
    if (anchors.mock.calls.length === 2) list.splice(119, 2, edge, replacement)
    return { items: list.slice(offset, offset + limit), total: list.length }
  })
  await turn("Next")
  const paths = screen.queryAllByText(/^example\/widget /).slice(0, 2).map((row) => row.textContent)
  expect(paths[0]).toContain(replacement.path)
  expect(paths[1]).toContain(adjacent.path)
  expect(shown().slice(0, 3)).toEqual([99, 99, 1000])
  expect(anchors.mock.calls.length).toBeLessThanOrEqual(6)
})

it.each([false, true])("Previous rechecks a cached boundary after its path changes (rename: %s)", async (rename) => {
  const list = range(0, 250).map(indexed)
  const anchors = serve(list)
  await openAt(200, 250)
  const edge = list[200]
  const copies = list.slice(200).map((row) => ({ ...row, path: rename ? row.path : `copy/${row.path}` }))
  const adjacent = { ...edge, path: "copy/adjacent.py" }
  list.splice(0, 60)
  list.splice(150, 1)
  list.splice(140, 0, ...copies, indexed(1000))
  anchors.mockClear()
  anchors.mockImplementation(async (limit, offset) => {
    if (anchors.mock.calls.length === 2) list.splice(191, rename ? 1 : 0, adjacent)
    return { items: list.slice(offset, offset + limit), total: list.length }
  })
  await turn("Previous")
  if (rename) {
    expect(shown().at(-1)).toBe(1000)
  } else {
    expect(screen.queryAllByText(/^example\/widget /).at(-1)?.textContent).toContain(adjacent.path)
    expect(shown().slice(-2)).toEqual([1000, 200])
  }
  expect(anchors.mock.calls.length).toBeLessThanOrEqual(6)
})

it.each([
  { name: "an anchor group is renamed", grouped: true, siblings: 1, adjacentRenames: false, change: "rename", last: 1000 },
  { name: "different symbols in a file are renamed", grouped: false, siblings: 1, adjacentRenames: false, change: "rename", last: 1000 },
  { name: "other symbols keep their stored paths", grouped: false, siblings: 2, adjacentRenames: false, change: "rename-edge", last: 1000 },
  { name: "a distant displayed row also renames", grouped: false, siblings: 2, adjacentRenames: false, change: "rename-distant", last: 1000 },
  { name: "an off-page copy also renames", grouped: false, siblings: 2, adjacentRenames: false, change: "rename-off-page", last: 1000 },
  { name: "an off-page copy in displayed order at another path also moves", grouped: false, siblings: 2, adjacentRenames: false, change: "rename-ordered-copy", last: 1000 },
  { name: "all immediate neighbors are renamed", grouped: true, siblings: 2, adjacentRenames: true, change: "rename", last: 1000 },
  { name: "a renamed copy precedes the surviving group", grouped: true, siblings: 2, adjacentRenames: false, change: "insert", last: 1001 },
  { name: "a copy replaces the edge and its siblings stay put", grouped: true, siblings: 2, adjacentRenames: false, change: "replace", last: 1001 },
  { name: "new rows interrupt other symbols", grouped: false, siblings: 2, adjacentRenames: false, change: "replace", last: 1001 },
  { name: "new rows follow a neighbor that was renamed earlier", grouped: false, siblings: 2, adjacentRenames: false, change: "replace-after-rename", last: 1001 },
])("Previous keeps the right boundary when $name between reads", async ({ grouped, siblings, adjacentRenames, change, last }) => {
  const list = range(0, 250).map(indexed)
  const edge = list[200]
  for (let index = 201; index <= 200 + siblings; index++) {
    list[index] = { ...list[index], path: edge.path, anchor_id: grouped ? edge.anchor_id : list[index].anchor_id }
  }
  if (change === "rename-off-page") list[249] = { ...list[249], path: edge.path }
  let renameOnFollowUp = false
  const anchors = vi.spyOn(registryApi, "anchors").mockImplementation(async (limit, offset) => {
    if (renameOnFollowUp && anchors.mock.calls.length === 2) {
      const first = adjacentRenames ? 190 : 191
      const end = 192 + siblings
      const renamed = list.slice(first, end).map((row) => ({ ...row, path: "src/renamed.py" }))
      if (change === "insert") list.splice(first, 0, ...renamed, indexed(1001))
      else if (change === "rename-edge") list[first] = renamed[0]
      else if (change === "rename-distant" || change === "rename-off-page" || change === "rename-ordered-copy") {
        list[first] = renamed[0]
        const other = change === "rename-distant" ? 210 : list.length - 1
        list[other] = { ...list[other], path: "src/other-rename.py" }
      } else if (change === "replace" || change === "replace-after-rename") {
        list[first] = renamed[0]
        list[end] = indexed(1001)
      } else list.splice(first, renamed.length, ...renamed)
    }
    const items: AnchorGroup[] = []
    for (const row of list.slice(offset, offset + limit)) {
      const prior = items.at(-1)
      if (prior?.anchor_id === row.anchor_id && prior.path === row.path) prior.objects.push(...row.objects)
      else items.push({ ...row, objects: [...row.objects] })
    }
    return { items, total: list.length }
  })
  await openAt(200, 250)
  const copies = list.slice(200)
  list.splice(0, 60)
  list.splice(150, 1)
  const adjacent = indexed(1000)
  list.splice(140, 0, ...copies, adjacentRenames ? { ...edge, objects: adjacent.objects } : adjacent)
  if (change === "rename-off-page") list.push(list[list.length - 1])
  // The displayed record is gone, and a copy of it in the edge's file follows the page.
  if (change === "rename-ordered-copy") list.push({ ...list.pop()!, path: edge.path })
  if (change === "replace-after-rename") list[192] = { ...list[192], path: "src/renamed-earlier.py" }
  anchors.mockClear()
  renameOnFollowUp = true
  await turn("Previous")
  expect(shown().at(-1)).toBe(last)
  expect(anchors.mock.calls.length).toBeLessThanOrEqual(6)
})

it("Previous keeps a surviving path as context when another path of the same record is gone", async () => {
  const list = [...range(0, 204).map(indexed), { ...indexed(203), path: "src/203-other.py" }]
  const anchors = serve(list)
  await openAt(200, 205)
  const [edge, near, far, , survivor] = list.slice(200)
  list.splice(203, 1)
  const copies = [edge, near, far, indexed(203), survivor].map((row) => ({ ...row, path: `copy/${row.path}` }))
  list.splice(200, 0, ...copies, indexed(1000))
  list.splice(0, 20)
  const boundary = 186
  expect(list[boundary]).toBe(edge)
  anchors.mockClear()
  anchors.mockImplementation(async (limit, offset) => {
    if (anchors.mock.calls.length === 2) {
      // Lookalikes and a new record take the saved places, and the renamed edge moves behind them.
      const renamed = { ...edge, path: "src/renamed.py" }
      list.splice(boundary, 1, renamed, near, far, indexed(1001), renamed)
    }
    return { items: list.slice(offset, offset + limit), total: list.length }
  })
  await turn("Previous")
  expect(anchors.mock.calls.length).toBeGreaterThan(1)
  expect(shown().at(-1)).toBe(1001)
  expect(anchors.mock.calls.length).toBeLessThanOrEqual(6)
})

it("Next keeps a new row after most of the displayed rows and before a complete duplicate", async () => {
  const list = [...range(0, 100), ...range(0, 100), ...range(200, 400)].map(indexed)
  const anchors = serve(list)
  await openAt(0, 400)
  list.splice(98, 2, indexed(1000))
  anchors.mockClear()
  await turn("Next")
  expect(shown()[0]).toBe(1000)
  expect(anchors.mock.calls.length).toBeLessThanOrEqual(6)
})

it("Previous finds a moved gap again after the list changes once during the click", async () => {
  const list = range(0, 203).map(indexed)
  const anchors = serve(list)
  await openAt(200, 203)
  list.splice(149, 7, ...[200, 201, 202, 200, 201, 1000, 202].map(indexed))
  list.splice(200, 3, ...range(2000, 2003).map(indexed))
  const before = ids(list.slice(55, 155))
  anchors.mockClear()
  anchors.mockImplementation(async (limit, offset) => {
    if (anchors.mock.calls.length === 2) list.shift()
    return { items: list.slice(offset, offset + limit), total: list.length }
  })
  await turn("Previous")
  expect(shown()).toEqual(before)
  expect(anchors.mock.calls.length).toBeLessThanOrEqual(6)
  expect(screen.queryByText(/Try again/)).toBeNull()
})

it.each([2, 1])("Next keeps the first inserted row when two survivors precede a complete duplicate (second key: %i)", async (second) => {
  const page = [0, 1, second, ...range(3, 100)]
  const list = [...page, ...page, ...range(200, 400)].map(indexed)
  serve(list)
  await openAt(0, 400)
  list.splice(1, 99, ...[1000, 1, 1001, second].map(indexed))
  list.push(...range(2000, 2095).map(indexed))
  await turn("Next")
  expect(shown()[0]).toBe(1000)
})

it.each([
  { name: "Next", at: 0, change: (l: AnchorGroup[]) => l.unshift(...groups(1000, 1200)), page: range(100, 200) },
  { name: "Next", at: 0, change: (l: AnchorGroup[]) => l.unshift(...groups(1000, 1130)), page: range(100, 200) },
  { name: "Previous", at: 200, change: (l: AnchorGroup[]) => l.unshift(...groups(1000, 1150)), page: range(100, 200) },
  { name: "Previous", at: 300, change: (l: AnchorGroup[]) => l.splice(0, 150), page: range(200, 300) },
] as const)("$name finds the page again when the records moved far and the count did not change ($at, $page.0)", async ({ name, at, change, page }) => {
  const list = groups(0, 600)
  const anchors = serve(list)
  await openAt(at, 600)
  change(list)
  if (list.length > 600) list.splice(600)
  else list.push(...groups(2000, 2600 - list.length))
  anchors.mockClear()
  await turn(name)
  expect(shown()).toEqual(page)
  expect(anchors.mock.calls.length).toBeLessThanOrEqual(6)
})

it("Next goes past a lone lookalike in front of the page on screen", async () => {
  const list = range(0, 400).map(indexed)
  list[97] = indexed(150)
  serve(list)
  await openAt(100, 400)
  list.unshift(...range(1000, 1005).map(indexed))
  list.splice(400)
  await turn("Next")
  expect(shown()).toEqual(range(200, 300))
})

it.each([2, 200])("Next recovers the first page after %i prepended rows with a lookalike", async (count) => {
  const list = range(0, 600).map(indexed)
  const anchors = serve(list)
  await openAt(0, 600)
  const inserted = range(1000, 1000 + count).map(indexed)
  inserted[Math.min(50, count - 2)] = indexed(50)
  list.unshift(...inserted)
  list.splice(600)
  anchors.mockClear()
  await turn("Next")
  expect(shown()).toEqual(range(100, 200))
  expect(anchors.mock.calls.length).toBeLessThanOrEqual(6)
})

it("Previous goes past a lone lookalike behind the page on screen", async () => {
  const list = range(0, 400).map(indexed)
  list[302] = indexed(250)
  serve(list)
  await openAt(200, 400)
  list.splice(0, 5)
  list.push(...range(1000, 1005).map(indexed))
  await turn("Previous")
  expect(shown()).toEqual(range(100, 200))
})

it.each([
  { name: "Next", twin: 460, of: 350, change: (l: AnchorGroup[]) => l.push(...l.splice(0, 150).map((_, n) => indexed(1000 + n))), page: range(400, 500) },
  { name: "Previous", twin: 240, of: 350, change: (l: AnchorGroup[]) => l.unshift(...l.splice(450).map((_, n) => indexed(1000 + n))), page: range(200, 300) },
] as const)("$name looks a page to each side when only a lookalike is near", async ({ name, twin, of, change, page }) => {
  const list = range(0, 600).map(indexed)
  list[twin] = indexed(of)
  const anchors = serve(list)
  await openAt(300, 600)
  change(list)
  anchors.mockClear()
  await turn(name)
  expect(shown()).toEqual(page.map((n) => (n === twin ? of : n)))
  expect(anchors.mock.calls.length).toBeLessThanOrEqual(6)
})
