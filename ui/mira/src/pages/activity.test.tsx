import { cleanup, fireEvent, render, screen, within } from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"

import { api, type ActivityEventModel, type ActivityQueuePRModel } from "@/lib/api"

import { ActivityPage } from "./activity"

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

const now = Date.now() / 1000
const repository = { platform: "github", owner: "example", repo: "service" }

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
  }
}

function renderActivity(events: ActivityEventModel[], queue_prs: ActivityQueuePRModel[]) {
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    unobserve() {}
    disconnect() {}
  })
  vi.spyOn(api, "getTimeseries").mockResolvedValue([])
  vi.spyOn(api, "listActivity").mockResolvedValue({ events, queue_prs, repos: ["example/service"] })
  render(<ActivityPage />)
}

function tableRows() {
  return within(screen.getByRole("table")).getAllByRole("row").slice(1)
}

it("shows active PRs, keeps one row per PR, and opens an empty detail panel before the first review", async () => {
  renderActivity(
    [review(1, 1000), { ...review(1, 3000), id: 10 }],
    [queuePR(1, "In-Flight"), queuePR(2, "Waiting")],
  )

  const inFlight = (await screen.findByText("In-Flight")).closest("tr")!
  const waiting = screen.getByText("Waiting").closest("tr")!
  expect(tableRows()).toHaveLength(2)
  expect(within(inFlight).getByText("2.0s")).toBeTruthy()
  expect(within(waiting).getByText("0")).toBeTruthy()
  expect(within(waiting).getAllByText("—").length).toBeGreaterThan(0)
  fireEvent.click(waiting)
  expect(screen.getByText("No completed reviews yet.")).toBeTruthy()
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
