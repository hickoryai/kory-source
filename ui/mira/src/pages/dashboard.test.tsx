import { cleanup, render, screen, waitFor, within } from "@testing-library/react"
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
    mockQueue(Promise.resolve({ awaiting: 7, in_flight: 2, avg_wait_ms_24h: 5_700_000 }))
    renderDashboard()

    await screen.findByText("2 being reviewed")

    const cards = statCards()
    expect(cards).toHaveLength(3)
    expect(within(cards[0]).getByText("PRs Awaiting Review")).toBeTruthy()
    expect(within(cards[0]).getByText("7")).toBeTruthy()
    expect(within(cards[0]).getByText("95m avg review wait time")).toBeTruthy()
    expect(within(cards[1]).getByText("Avg Review Time")).toBeTruthy()
    expect(within(cards[1]).getByText("54m")).toBeTruthy()
    expect(within(cards[2]).getByText("Security Alerts")).toBeTruthy()
    await waitFor(() => expect(within(cards[2]).getByText("3")).toBeTruthy())

    for (const removed of ["Repositories", "PRs Reviewed", "Issues Found"]) {
      expect(screen.queryByText(removed)).toBeNull()
    }
    expect(screen.queryByText(/awaiting approval/)).toBeNull()
    expect(api.listLearnedRules).not.toHaveBeenCalled()
  })

  it("uses an em dash when there are no wait samples in the last 24h", async () => {
    mockQueue(Promise.resolve({ awaiting: 0, in_flight: 0, avg_wait_ms_24h: null }))
    renderDashboard()

    expect(await screen.findByText("— avg review wait time")).toBeTruthy()
    expect(within(statCards()[0]).getByText("0 being reviewed")).toBeTruthy()
  })

  it("uses em dashes when queue stats and security alerts are unavailable", async () => {
    mockQueue(Promise.reject(new Error("unavailable")))
    vi.spyOn(api, "getVulnerabilitiesSummary").mockRejectedValue(new Error("unavailable"))
    renderDashboard()

    expect(await screen.findByText("— being reviewed")).toBeTruthy()
    const cards = statCards()
    expect(cards).toHaveLength(3)
    expect(within(cards[0]).getByText("— avg review wait time")).toBeTruthy()
    await waitFor(() => expect(within(cards[2]).getByText("—")).toBeTruthy())
    expect(within(cards[0]).getAllByText("—").length).toBeGreaterThan(0)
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
