import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { MemoryRouter, Route, Routes } from "react-router"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { DashboardLayout } from "@/components/dashboard/layout"
import { TooltipProvider } from "@/components/ui/tooltip"
import { api, type OrgStatsModel, type VulnerabilitySummary } from "@/lib/api"

import { DashboardPage } from "./dashboard"

vi.mock("@/lib/auth", () => ({
  useAuth: () => ({
    user: { id: 1, username: "example-user", is_admin: true, theme: "dark" },
    loading: false,
    login: vi.fn(),
    loginWithGoogle: vi.fn(),
    logout: vi.fn(),
  }),
}))

vi.mock("@/components/theme-provider", () => ({
  useTheme: () => ({ theme: "dark", setTheme: vi.fn() }),
}))

type QueueStats = Awaited<ReturnType<typeof api.getReviewQueueStats>>

function mockQueue(result: Promise<QueueStats>) {
  return vi.spyOn(api, "getReviewQueueStats").mockReturnValue(result)
}

const orgStats: OrgStatsModel = {
  total_repos: 4,
  total_files: 120,
  total_edges: 9,
  total_groups: 0,
  review_stats: {
    total_reviews: 12,
    total_comments: 30,
    total_blockers: 2,
    total_warnings: 5,
    total_suggestions: 23,
    total_files_reviewed: 40,
    total_lines_changed: 2500,
    total_tokens: 90000,
    avg_comments_per_pr: 2.5,
    avg_duration_ms: 3_268_800,
    categories: {},
  },
}

const vulnSummary: VulnerabilitySummary = {
  total: 3,
  critical: 1,
  high: 2,
  moderate: 0,
  low: 0,
  unknown: 0,
}

class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}

beforeEach(() => {
  window.sessionStorage.clear()
  vi.stubGlobal("ResizeObserver", ResizeObserverStub)
  vi.spyOn(api, "getOrgStats").mockResolvedValue(orgStats)
  vi.spyOn(api, "getTimeseries").mockResolvedValue([])
  vi.spyOn(api, "getIndexingStatus").mockResolvedValue([])
  vi.spyOn(api, "getVulnerabilitiesSummary").mockResolvedValue(vulnSummary)
  vi.spyOn(api, "listLearnedRules").mockResolvedValue([]) as never
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

function renderDashboard() {
  return render(
    <MemoryRouter>
      <DashboardPage />
    </MemoryRouter>,
  )
}

function statCards() {
  const grid = document.querySelector(".md\\:grid-cols-3")
  expect(grid).not.toBeNull()
  return Array.from(grid!.children) as HTMLElement[]
}

describe("DashboardPage stat cards", () => {
  it("shows exactly three cards in order with review queue stats", async () => {
    mockQueue(Promise.resolve({ awaiting: 7, in_flight: 2, avg_wait_ms_24h: 95_000 }))
    renderDashboard()

    await screen.findByText("2 being reviewed now")

    const cards = statCards()
    expect(cards).toHaveLength(3)
    expect(within(cards[0]).getByText("PRs Awaiting Review · now")).toBeTruthy()
    expect(within(cards[0]).getByText("7")).toBeTruthy()
    expect(within(cards[0]).getByText("2m avg review wait time")).toBeTruthy()
    expect(within(cards[1]).getByText("Avg Review Time")).toBeTruthy()
    expect(within(cards[1]).getByText("54m")).toBeTruthy()
    expect(within(cards[2]).getByText("Security Alerts · now")).toBeTruthy()
    await waitFor(() => expect(within(cards[2]).getByText("3")).toBeTruthy())

    for (const removed of ["Repositories", "PRs Reviewed", "Issues Found"]) {
      expect(screen.queryByText(removed)).toBeNull()
    }
    expect(screen.queryByText(/awaiting approval/)).toBeNull()
    expect(api.listLearnedRules).not.toHaveBeenCalled()
  })

  it("uses an em dash when there are no wait samples in the chosen dates", async () => {
    mockQueue(Promise.resolve({ awaiting: 0, in_flight: 0, avg_wait_ms_24h: null }))
    renderDashboard()

    expect(await screen.findByText("— avg review wait time")).toBeTruthy()
    expect(within(statCards()[0]).getByText("0 being reviewed now")).toBeTruthy()
  })

  it("says so when queue stats and security alerts are unavailable", async () => {
    mockQueue(Promise.reject(new Error("queue down")))
    vi.spyOn(api, "getVulnerabilitiesSummary").mockRejectedValue(new Error("unavailable"))
    renderDashboard()

    expect(await screen.findByText("Couldn't load the review queue: queue down")).toBeTruthy()
    expect(await screen.findByText("Security alerts are unavailable.")).toBeTruthy()
    const cards = statCards()
    expect(within(cards[0]).getByText("—")).toBeTruthy()
    expect(within(cards[2]).getByText("—")).toBeTruthy()
  })
})

describe("DashboardPage dates", () => {
  beforeEach(() => {
    mockQueue(Promise.resolve({ awaiting: 7, in_flight: 2, avg_wait_ms_24h: 95_000 }))
  })

  it("reads every total for the same week by default and keeps it when the bar size changes", async () => {
    renderDashboard()
    await screen.findByText("2 being reviewed now")

    expect(screen.getByText("Review Time")).toBeTruthy()
    expect(screen.queryByText("Issue Severity")).toBeNull()
    const dateWindow = vi.mocked(api.getOrgStats).mock.lastCall![0]
    const today = new Date()
    const weekStart = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 6)
    expect(dateWindow.start).toBe(weekStart.getTime() / 1000)
    expect(api.getReviewQueueStats).toHaveBeenLastCalledWith(dateWindow)
    expect(api.getTimeseries).toHaveBeenLastCalledWith("day", dateWindow)

    fireEvent.click(screen.getByRole("button", { name: "Weekly" }))
    expect(api.getTimeseries).toHaveBeenLastCalledWith("week", dateWindow)
    expect(api.getOrgStats).toHaveBeenCalledTimes(1)
  })

  it("shows an error, not the old numbers, when a read for new dates fails", async () => {
    const saved = { preset: "custom", from: "2026-03-01", to: "2026-03-02" }
    window.sessionStorage.setItem("kory.date-window", JSON.stringify(saved))
    renderDashboard()
    await screen.findByText("54m")

    vi.mocked(api.getOrgStats).mockRejectedValue(new Error("stats down"))
    vi.mocked(api.getTimeseries).mockRejectedValue(new Error("series down"))
    fireEvent.change(screen.getByLabelText("End date"), { target: { value: "2026-03-05" } })
    fireEvent.click(screen.getByRole("button", { name: "Apply" }))

    expect(await screen.findByText("Couldn't load review totals: stats down")).toBeTruthy()
    // Lines, reviews, tokens, timing and categories.
    expect(await screen.findAllByText("Couldn't load this chart: series down")).toHaveLength(5)
    expect(screen.queryByText("54m")).toBeNull()
  })
})

describe("DashboardPage Review Time chart", () => {
  const point = {
    reviews: 2, comments: 0, blockers: 0, warnings: 0, suggestions: 0,
    lines_changed: 0, tokens_used: 0, categories: {},
  }

  beforeEach(() => {
    mockQueue(Promise.resolve({ awaiting: 0, in_flight: 0, avg_wait_ms_24h: null }))
    // Give only the chart box its size. Recharts also measures the legend and each label.
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      return this.classList.contains("recharts-responsive-container")
        ? new DOMRect(0, 0, 600, 250)
        : new DOMRect(0, 0, 20, 10)
    })
  })

  it("draws and names the p95 of both times", async () => {
    vi.mocked(api.getTimeseries).mockResolvedValue([
      { ...point, date: "2026-03-01", avg_review_ms: 60_000, avg_wait_ms: 60_000, p95_review_ms: 600_000, p95_wait_ms: 300_000 },
      { ...point, date: "2026-03-02", avg_review_ms: 60_000, avg_wait_ms: 60_000, p95_review_ms: 540_000, p95_wait_ms: 240_000 },
    ])
    renderDashboard()

    expect(await screen.findByText("p95 review and wait times in minutes")).toBeTruthy()
    expect(await screen.findByText("Review Time p95")).toBeTruthy()
    expect(screen.getByText("Wait Time p95")).toBeTruthy()
    // The axis reaches the p95 values, not the one minute averages.
    await waitFor(() => {
      const ticks = [...document.querySelectorAll(".recharts-yAxis-tick-labels text")].map((t) => t.textContent)
      expect(ticks).toContain("10m")
    })
  })

  it("says there is no timing data when neither p95 exists", async () => {
    vi.mocked(api.getTimeseries).mockResolvedValue([
      { ...point, date: "2026-03-01", avg_review_ms: null, avg_wait_ms: null, p95_review_ms: null, p95_wait_ms: null },
    ])
    renderDashboard()

    expect(await screen.findByText("No timing data in these dates.")).toBeTruthy()
  })
})

describe("DashboardLayout navigation", () => {
  beforeEach(() => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(null, { status: 404 }))),
    )
    vi.stubGlobal(
      "matchMedia",
      vi.fn((query: string) => ({
        matches: false,
        media: query,
        onchange: null,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        addListener: vi.fn(),
        removeListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    )
  })

  function renderLayout(path: string) {
    return render(
      <TooltipProvider>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route element={<DashboardLayout />}>
              <Route path="*" element={<div>page</div>} />
            </Route>
          </Routes>
        </MemoryRouter>
      </TooltipProvider>,
    )
  }

  it("omits Learnings from the sidebar", () => {
    renderLayout("/")
    expect(screen.getAllByRole("link", { name: "Rules" }).length).toBeGreaterThan(0)
    expect(document.querySelector('a[href="/rules"]')).not.toBeNull()
    expect(document.querySelector('a[href="/learnings"]')).toBeNull()
    expect(screen.queryByText("Learnings")).toBeNull()
  })

  it("keeps the Learnings breadcrumb on the learnings route", () => {
    renderLayout("/learnings")
    const crumb = screen.getByText("Learnings")
    expect(crumb.getAttribute("data-slot")).toBe("breadcrumb-page")
    expect(document.querySelector('a[href="/learnings"]')).toBeNull()
  })
})
