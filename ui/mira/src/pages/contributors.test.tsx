import { cleanup, render, screen } from "@testing-library/react"
import { MemoryRouter, Route, Routes } from "react-router"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { ContributionHeatmap } from "@/components/dashboard/contribution-heatmap"
import { TooltipProvider } from "@/components/ui/tooltip"
import { api, type ContributorDetail, type HeatmapDay } from "@/lib/api"

import { ContributorDetailPage } from "./contributor-detail"
import { ContributorsPage } from "./contributors"

vi.mock("@/lib/auth", () => ({ useAuth: () => ({ user: null }) }))

const DETAIL: ContributorDetail = {
  contributor: {
    id: 1,
    provider: "github",
    login: "dev-a",
    display_name: "",
    avatar_url: "",
    is_bot: false,
    prs_opened: 0,
    prs_merged: 0,
    commits: 0,
    reviews: 0,
    additions: 0,
    deletions: 0,
    last_active: null,
    repos_touched: 0,
  },
  heatmap: [],
  repos: [],
  quality: null,
}

function day(key: string, total: number): HeatmapDay {
  return { day: key, total, commits: total, prs_opened: 0, prs_merged: 0, reviews: 0 }
}

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllEnvs()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe("ContributionHeatmap", () => {
  it("ends on the viewer's local day and leaves days outside the year blank", () => {
    vi.stubEnv("TZ", "America/Denver")
    vi.useFakeTimers()
    // 20:00 on Tuesday 9 June in Denver, already 10 June in UTC.
    vi.setSystemTime(new Date("2026-06-10T02:00:00Z"))
    render(<ContributionHeatmap days={[day("2026-06-09", 3)]} />)

    expect(screen.getByTitle("3 contributions on 2026-06-09")).toBeTruthy()
    expect(screen.queryByTitle(/on 2026-06-10/)).toBeNull()
    const cells = screen.getAllByTitle(/contributions? on/)
    expect(cells).toHaveLength(365)
    expect(cells[0].title).toBe("0 contributions on 2025-06-10")
  })
})

describe("contributor pages", () => {
  function renderDetail() {
    render(
      <MemoryRouter initialEntries={["/contributors/dev-a"]}>
        <Routes>
          <Route path="/contributors/:login" element={<ContributorDetailPage />} />
        </Routes>
      </MemoryRouter>,
    )
  }

  beforeEach(() => {
    vi.spyOn(api, "getReviewers").mockResolvedValue([])
  })

  it("sends the viewer's time zone", async () => {
    vi.stubEnv("TZ", "Asia/Kolkata")
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify(DETAIL)))
    vi.stubGlobal("fetch", fetchMock)
    await api.getContributor("dev-a", "week")
    const url = new URL(String(fetchMock.mock.calls[0][0]), "http://localhost")
    expect(url.searchParams.get("tz")).toBe(zone)
    expect(url.searchParams.get("period")).toBe("week")
  })

  it("shows an error, not zeros, when review quality could not be read", async () => {
    vi.spyOn(api, "getContributor").mockResolvedValue(DETAIL)
    renderDetail()
    expect(await screen.findByText(/could not be read/)).toBeTruthy()
    expect(screen.queryByText("Blockers raised")).toBeNull()
  })

  it("shows an error, not zeros, when reviewer activity fails to load", async () => {
    vi.spyOn(api, "getContributor").mockResolvedValue(DETAIL)
    vi.spyOn(api, "getReviewers").mockRejectedValue(new Error("reviewers down"))
    renderDetail()
    expect(await screen.findByText("reviewers down")).toBeTruthy()
    expect(screen.getByText("Pending reviews").previousSibling?.textContent).toBe("—")
    expect(screen.getByText("Reviews given (30d)").previousSibling?.textContent).toBe("—")
  })

  it("shows an error, not zeros, when the summary fails to load", async () => {
    vi.spyOn(api, "getReviewSummary").mockRejectedValue(new Error("summary down"))
    render(
      <MemoryRouter>
        <TooltipProvider>
          <ContributorsPage />
        </TooltipProvider>
      </MemoryRouter>,
    )
    expect(await screen.findByText("summary down")).toBeTruthy()
    expect(screen.queryByText("Open PRs")).toBeNull()
  })
})
