import { cleanup, fireEvent, render, screen, within } from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"

import {
  api,
  type ActivityEventModel,
  type ActivityQueuePRModel,
  type ActivityReviewSummaryModel,
} from "@/lib/api"

import { ActivityPage } from "./activity"

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

const now = Date.now() / 1000
const repository = { platform: "github", owner: "example", repo: "service" }
const noFindings = { comments: 0, blockers: 0, warnings: 0, suggestions: 0, categories: [] }

function review(number: number, duration: number): ActivityEventModel {
  return {
    ...repository,
    id: number,
    pr_number: number,
    pr_title: `Reviewed change ${number}`,
    created_at: now - number * 60,
    duration_ms: duration,
    pr_url: "",
    comments_posted: 0,
    blockers: 0,
    warnings: 0,
    suggestions: 0,
    files_reviewed: 0,
    lines_changed: 0,
    tokens_used: 0,
    categories: "",
    author_username: "",
    author_avatar_url: "",
  }
}

function queuePR(number: number, status: ActivityQueuePRModel["status"]): ActivityQueuePRModel {
  return {
    ...repository,
    pr_number: number,
    pr_title: `Queued change ${number}`,
    status,
    last_queued_at: now - number * 60,
    wait_rounds: 0,
    avg_wait_ms: null,
    pr_url: "",
    author_username: "",
    author_avatar_url: "",
    latest_review: null,
  }
}

function renderActivity(
  events: ActivityEventModel[],
  queue_prs: ActivityQueuePRModel[],
  review_summaries: ActivityReviewSummaryModel[] = [],
) {
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    unobserve() {}
    disconnect() {}
  })
  vi.spyOn(api, "getTimeseries").mockResolvedValue([])
  vi.spyOn(api, "listActivity").mockResolvedValue({
    events, queue_prs, review_summaries, repos: ["example/service"],
  })
  render(<ActivityPage />)
}

function tableRows() {
  return within(screen.getByRole("table")).getAllByRole("row").slice(1)
}

it("shows active PRs, keeps one row per PR, and opens an empty detail panel before the first review", async () => {
  renderActivity(
    [review(1, 60_000), { ...review(1, 180_000), id: 10 }],
    [{ ...queuePR(1, "In-Flight"), avg_wait_ms: 1_968_300, wait_rounds: 1 }, queuePR(2, "Waiting")],
  )

  const inFlight = (await screen.findByText("In-Flight")).closest("tr")!
  const waiting = screen.getByText("Waiting").closest("tr")!
  expect(tableRows()).toHaveLength(2)
  expect(within(inFlight).getByText("2m")).toBeTruthy()
  expect(within(inFlight).getByText("33m")).toBeTruthy()
  expect(within(waiting).getByText("0")).toBeTruthy()
  expect(within(waiting).getAllByText("—").length).toBeGreaterThan(0)
  fireEvent.click(waiting)
  expect(screen.getByText("Waiting for its first review.")).toBeTruthy()
})

it.each([false, true])("uses all review rounds and opens the active PR when the feed includes a round: %s", async (hasFeedRound) => {
  const newest = review(1, 300_000)
  const recent = { ...review(2, 420_000), files_reviewed: 2 }
  const older = {
    ...review(2, 60_000),
    id: 3,
    created_at: now - 400,
    files_reviewed: 3,
    comments_posted: 6,
    blockers: 4,
    categories: "older finding",
  }
  const details = vi.spyOn(api, "getActivityDetail").mockResolvedValue({
    ...recent,
    reviews: [recent, older].map((event) => ({ ...event, comments: [], reviewed_paths: [] })),
    replies: [],
  })
  renderActivity(hasFeedRound ? [newest, recent] : [newest], [{
    ...queuePR(2, "Waiting"),
    latest_review: hasFeedRound ? null : recent,
  }], [
    { ...repository, ...noFindings, pr_number: 1, review_count: 1, avg_review_ms: 300_000, last_reviewed_at: newest.created_at },
    {
      ...repository,
      ...noFindings,
      pr_number: 2,
      review_count: 2,
      avg_review_ms: 240_000,
      last_reviewed_at: recent.created_at,
      comments: older.comments_posted,
      blockers: older.blockers,
      categories: [older.categories],
    },
  ])

  const waiting = (await screen.findByText("Waiting")).closest("tr")!
  expect(within(waiting).getByText("2")).toBeTruthy()
  expect(within(waiting).getByText("4m")).toBeTruthy()
  expect(within(waiting).getByText("6", { exact: true })).toBeTruthy()
  expect(within(waiting).getByText("4 blockers")).toBeTruthy()
  expect(within(waiting).getByText("older finding")).toBeTruthy()
  expect(within(waiting).getByText("Reviewed change 2")).toBeTruthy()
  const sort = screen.getByRole("button", { name: "Sort by Avg Review Time" })
  fireEvent.click(sort)
  expect(within(tableRows()[0]).getByText("#1")).toBeTruthy()
  fireEvent.click(sort)
  expect(within(tableRows()[0]).getByText("#2")).toBeTruthy()
  for (const column of ["Comments", "Severity"]) {
    fireEvent.click(screen.getByRole("button", { name: `Sort by ${column}` }))
    expect(within(tableRows()[0]).getByText("#2")).toBeTruthy()
  }

  fireEvent.click(waiting)
  expect(await screen.findByText("Kory reviewed 2 files")).toBeTruthy()
  expect(screen.getByText("Kory reviewed 3 files")).toBeTruthy()
  expect(screen.getByText(/0 tokens · 7m$/)).toBeTruthy()
  expect(screen.getByText(/0 tokens · 1m$/)).toBeTruthy()
  expect(details).toHaveBeenCalledWith("example", "service", 2, "github")
})

it("keeps a recently requeued PR in the time window and handles an empty detail response", async () => {
  const prior = { ...review(1, 3000), created_at: now - 7200 }
  vi.spyOn(api, "getActivityDetail").mockResolvedValue({ ...prior, reviews: [], replies: [] })
  renderActivity([prior, { ...review(2, 5000), created_at: now - 7200 }], [queuePR(1, "Waiting")])
  await screen.findByText("Waiting")
  const scrollIntoView = Element.prototype.scrollIntoView
  Element.prototype.scrollIntoView = vi.fn()
  try {
    fireEvent.keyDown(screen.getByRole("combobox", { name: "Activity time window" }), { key: "ArrowDown" })
    fireEvent.click(await screen.findByRole("option", { name: "Last hour" }))
  } finally {
    Element.prototype.scrollIntoView = scrollIntoView
  }
  expect(tableRows()).toHaveLength(1)
  fireEvent.click(tableRows()[0])
  expect(await screen.findByText("No timeline recorded.")).toBeTruthy()
})

it("shows the author and link of a PR on its first review", async () => {
  renderActivity([], [{
    ...queuePR(4, "In-Flight"),
    pr_url: "https://git.example/pr/4",
    author_username: "dev-one",
  }])

  const row = (await screen.findByText("In-Flight")).closest("tr")!
  expect(within(row).getByText("dev-one")).toBeTruthy()
  fireEvent.click(row)
  expect(screen.getByText(/First review in progress/)).toBeTruthy()
  expect(document.querySelector('a[href="https://git.example/pr/4"]')).toBeTruthy()
})

it("does not call a finished PR without a review waiting", async () => {
  renderActivity([], [queuePR(5, "Completed")])
  fireEvent.click((await screen.findByText("Completed")).closest("tr")!)
  expect(screen.getByText("No completed reviews yet.")).toBeTruthy()
})

it.each([
  ["In-Flight", ["#1"]],
  ["Waiting", ["#2"]],
  ["Completed", ["#3"]],
])("filters by status %s", async (label, expected) => {
  renderActivity([review(3, 60_000)], [
    queuePR(1, "In-Flight"), queuePR(2, "Waiting"), queuePR(3, "Completed"),
  ])
  await screen.findByRole("table")
  const scrollIntoView = Element.prototype.scrollIntoView
  Element.prototype.scrollIntoView = vi.fn()
  try {
    fireEvent.keyDown(screen.getByRole("combobox", { name: "Review status" }), { key: "ArrowDown" })
    fireEvent.click(await screen.findByRole("option", { name: label }))
  } finally {
    Element.prototype.scrollIntoView = scrollIntoView
  }
  expect(tableRows().map((row) => within(row).getByText(/^#\d+$/).textContent)).toEqual(expected)
})

it("opens with the most recently queued PR first", async () => {
  renderActivity(
    [review(1, 60_000), review(2, 60_000), review(3, 60_000)],
    [
      { ...queuePR(1, "Completed"), last_queued_at: now - 900 },
      { ...queuePR(2, "Completed"), last_queued_at: now - 300 },
      { ...queuePR(3, "Completed"), last_queued_at: now - 600 },
    ],
  )
  await screen.findByRole("table")

  expect(tableRows().map((row) => within(row).getByText(/^#\d+$/).textContent)).toEqual(["#2", "#3", "#1"])
})

it("sorts all three timing columns before paging and keeps missing values last in either direction", async () => {
  const events = Array.from({ length: 21 }, (_, index) => review(index + 1, (index + 1) * 1000))
  const queue = events.map(({ pr_number }) => ({
    ...queuePR(pr_number, "Completed"),
    avg_wait_ms: pr_number * 2000,
    wait_rounds: 1,
  }))
  renderActivity(events, [...queue, queuePR(22, "Waiting")])
  await screen.findByRole("table")

  for (const [heading, descending, ascending] of [
    ["Avg Wait Time", "#21", "#1"],
    ["Avg Review Time", "#21", "#1"],
    ["Last Queued At", "#1", "#22"],
  ]) {
    const sort = screen.getByRole("button", { name: `Sort by ${heading}` })
    fireEvent.click(sort)
    expect(within(tableRows()[0]).getByText(descending)).toBeTruthy()
    fireEvent.click(sort)
    expect(within(tableRows()[0]).getByText(ascending)).toBeTruthy()
  }

  for (const heading of ["Avg Wait Time", "Avg Review Time"]) {
    const sort = screen.getByRole("button", { name: `Sort by ${heading}` })
    for (let direction = 0; direction < 2; direction++) {
      fireEvent.click(sort)
      fireEvent.click(screen.getByRole("button", { name: "Next page" }))
      expect(within(tableRows().at(-1)!).getByText("Waiting")).toBeTruthy()
    }
  }
})
