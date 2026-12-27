import { fetchJson } from "./http"
import type { DateWindow, OrgStatsModel, ReviewQueueStatsModel, TimeSeriesPointModel } from "./types"

function windowQuery({ start, end, timezone }: DateWindow) {
  return new URLSearchParams({ start: String(start), end: String(end), timezone })
}

// Org-wide stats and time-series for the chosen dates.
export const statsApi = {
  getReviewQueueStats: (dateWindow: DateWindow) =>
    fetchJson<ReviewQueueStatsModel>(`/api/stats/review-queue?${windowQuery(dateWindow)}`),

  getOrgStats: (dateWindow: DateWindow) =>
    fetchJson<OrgStatsModel>(`/api/stats?${windowQuery(dateWindow)}`),

  /** `period` sets the bar size inside the chosen dates. */
  getTimeseries: (period: "day" | "week" | "month", dateWindow: DateWindow) => {
    const qs = windowQuery(dateWindow)
    qs.set("period", period)
    return fetchJson<TimeSeriesPointModel[]>(`/api/stats/timeseries?${qs}`)
  },
}
