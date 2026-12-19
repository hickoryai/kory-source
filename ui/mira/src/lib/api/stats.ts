import { fetchJson } from "./http"
import type { OrgStatsModel, ReviewQueueStatsModel } from "./types"

// Org-wide stats and time-series.
export const statsApi = {
  getReviewQueueStats: () => fetchJson<ReviewQueueStatsModel>("/api/stats/review-queue"),

  getOrgStats: (period?: "day" | "week" | "month") =>
    fetchJson<OrgStatsModel>(
      period ? `/api/stats?period=${period}` : "/api/stats"
    ),

  getTimeseries: (period: "day" | "week" | "month" = "day") =>
    fetchJson<
      {
        date: string
        reviews: number
        comments: number
        blockers: number
        warnings: number
        suggestions: number
        lines_changed: number
        tokens_used: number
        categories: Record<string, number>
      }[]
    >(`/api/stats/timeseries?period=${period}`),
}
