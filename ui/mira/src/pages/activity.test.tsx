import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { afterEach, beforeEach, expect, it, vi } from "vitest"

import {
  api,
  type ActivityEventModel,
  type ActivityQueuePRModel,
  type ActivityResponse,
  type ActivityReviewSummaryModel,
} from "@/lib/api"

import { ActivityPage } from "./activity"

beforeEach(() => {
  window.sessionStorage.clear()
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    unobserve() {}
    disconnect() {}
  })
  vi.spyOn(api, "getTimeseries").mockResolvedValue([])
})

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
    latest_review: null,
  }
}

function summary(number: number, values: Partial<ActivityReviewSummaryModel> = {}): ActivityReviewSummaryModel {
  return {
    ...repository,
    ...noFindings,
    pr_number: number,
    review_count: 1,
    avg_review_ms: 60_000,
    last_reviewed_at: now - number * 60,
    ...values,
  }
}

function response(values: Partial<ActivityResponse>): ActivityResponse {
  const queue_prs = values.queue_prs ?? []
  return {
    total: queue_prs.length,
    events: [],
    queue_prs,
    review_summaries: [],
    repos: ["example/service"],
    ...values,
  }
}

function renderActivity(values: Partial<ActivityResponse>) {
  const list = vi.spyOn(api, "listActivity").mockResolvedValue(response(values))
  render(<ActivityPage />)
  return list
}

function tableRows() {
  return within(screen.getByRole("table")).getAllByRole("row").slice(1)
}

function rowNumbers() {
  return tableRows().map((row) => within(row).getByText(/^#\d+$/).textContent)
}

it("keeps the server's order and shows each PR's totals for the dates", async () => {
  renderActivity({
    events: [review(1, 60_000), review(3, 60_000)],
    queue_prs: [
      queuePR(3, "Completed"),
      queuePR(2, "Waiting"),
      { ...queuePR(1, "In-Flight"), avg_wait_ms: 1_968_300, wait_rounds: 1 },
    ],
    review_summaries: [
      summary(1, { review_count: 4, avg_review_ms: 120_000, comments: 6, blockers: 5, categories: ["bug"] }),
      summary(3),
    ],
  })

  const inFlight = (await screen.findByText("In-Flight")).closest("tr")!
  expect(rowNumbers()).toEqual(["#3", "#2", "#1"])
  for (const text of ["Reviewed change 1", "4", "2m", "33m", "6", "5 blockers", "bug"]) {
    expect(within(inFlight).getByText(text)).toBeTruthy()
  }
  const waiting = screen.getByText("Waiting").closest("tr")!
  expect(within(waiting).getByText("Queued change 2")).toBeTruthy()
  expect(within(waiting).getByText("0")).toBeTruthy()
})

it("opens the full history of a queued PR whose reviews are all outside the dates", async () => {
  const older = { ...review(2, 60_000), created_at: now - 90 * 86400, files_reviewed: 3 }
  const details = vi.spyOn(api, "getActivityDetail").mockResolvedValue({
    ...older,
    reviews: [{ ...older, comments: [], reviewed_paths: [] }],
    replies: [],
  })
  renderActivity({ queue_prs: [{ ...queuePR(2, "Waiting"), latest_review: older }] })

  const row = (await screen.findByText("Waiting")).closest("tr")!
  expect(within(row).getByText("Reviewed change 2")).toBeTruthy()
  expect(within(row).getByText("0")).toBeTruthy()
  fireEvent.click(row)
  expect(await screen.findByText("Kory reviewed 3 files")).toBeTruthy()
  expect(details).toHaveBeenCalledWith("example", "service", 2, "github")
})

it.each([
  ['API error 404: {"detail":"No reviews for this PR"}', "No completed reviews yet."],
  ["API error 500: broken", "Couldn't load the timeline: API error 500: broken"],
])("tells a PR with no reviews apart from a failed read: %s", async (message, shown) => {
  vi.spyOn(api, "getActivityDetail").mockRejectedValue(new Error(message))
  renderActivity({ queue_prs: [queuePR(1, "Waiting")] })
  fireEvent.click((await screen.findByText("Waiting")).closest("tr")!)
  expect(await screen.findByText(shown)).toBeTruthy()
})

it("asks the server for each page and sort, and shows the true total", async () => {
  const list = renderActivity({ total: 1234, queue_prs: [queuePR(1, "Completed")] })
  await screen.findByText("1–1 of 1234 PRs")
  const dateWindow = list.mock.lastCall![0].dateWindow
  expect(list).toHaveBeenLastCalledWith({
    dateWindow, page: 1, limit: 20, sort: "last_queued", direction: "desc", q: undefined, repo: undefined,
  })
  expect(api.getTimeseries).toHaveBeenLastCalledWith("day", dateWindow)

  fireEvent.click(screen.getByRole("button", { name: "Next page" }))
  expect(await screen.findByText("21–21 of 1234 PRs")).toBeTruthy()
  expect(list).toHaveBeenLastCalledWith(expect.objectContaining({ dateWindow, page: 2 }))

  const sort = screen.getByRole("button", { name: "Sort by Avg Wait Time" })
  fireEvent.click(sort)
  expect(list).toHaveBeenLastCalledWith(
    expect.objectContaining({ page: 1, sort: "avg_wait", direction: "desc" }),
  )
  fireEvent.click(sort)
  expect(list).toHaveBeenLastCalledWith(
    expect.objectContaining({ page: 1, sort: "avg_wait", direction: "asc" }),
  )

  fireEvent.change(screen.getByLabelText("Search activity"), { target: { value: "parser" } })
  await waitFor(() =>
    expect(list).toHaveBeenLastCalledWith(expect.objectContaining({ page: 1, q: "parser" })),
  )
})

it("moves back to the last page when the list shrinks", async () => {
  const list = renderActivity({ total: 45, queue_prs: [queuePR(1, "Completed")] })
  await screen.findByText("Page 1 / 3")
  fireEvent.click(screen.getByRole("button", { name: "Next page" }))
  fireEvent.click(screen.getByRole("button", { name: "Next page" }))
  await screen.findByText("41–41 of 45 PRs")

  list.mockImplementation(async ({ page }) =>
    response({ total: 25, queue_prs: page > 2 ? [] : [queuePR(1, "Completed")] }),
  )
  fireEvent.click(screen.getByRole("button", { name: "Refresh activity" }))
  expect(await screen.findByText("21–21 of 25 PRs")).toBeTruthy()
  expect(screen.getByText("Page 2 / 2")).toBeTruthy()
})

it("uses the dates saved by the other page, and hides old rows when new dates fail to load", async () => {
  const saved = { preset: "custom", from: "2026-03-01", to: "2026-03-02" }
  window.sessionStorage.setItem("kory.date-window", JSON.stringify(saved))
  const list = renderActivity({ queue_prs: [queuePR(1, "Completed")] })
  await screen.findByRole("table")
  expect(list.mock.lastCall![0].dateWindow).toMatchObject({
    start: new Date(2026, 2, 1).getTime() / 1000,
    end: new Date(2026, 2, 3).getTime() / 1000,
  })

  list.mockRejectedValue(new Error("list down"))
  vi.mocked(api.getTimeseries).mockRejectedValue(new Error("series down"))
  fireEvent.change(screen.getByLabelText("End date"), { target: { value: "2026-03-05" } })
  fireEvent.click(screen.getByRole("button", { name: "Apply" }))
  expect(await screen.findByText("Couldn't load activity: list down")).toBeTruthy()
  expect(await screen.findByText("Couldn't load the chart: series down")).toBeTruthy()
  expect(screen.queryByRole("table")).toBeNull()
})
