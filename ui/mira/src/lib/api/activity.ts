import { fetchJson } from "./http"
import type { ActivityDetailModel, ActivityQuery, ActivityResponse } from "./types"

// PRs reviewed in the chosen dates, plus every queued or running PR.
export const activityApi = {
  listActivity: ({ dateWindow, page, limit, sort, direction, repo, q }: ActivityQuery) => {
    const qs = new URLSearchParams({
      start: String(dateWindow.start),
      end: String(dateWindow.end),
      timezone: dateWindow.timezone,
      page: String(page),
      limit: String(limit),
      sort,
      direction,
    })
    if (repo) qs.set("repo", repo)
    if (q) qs.set("q", q)
    return fetchJson<ActivityResponse>(`/api/activity?${qs}`)
  },

  // Full detail (reviews + comments + files + human replies) for one PR.
  getActivityDetail: (owner: string, repo: string, prNumber: number, platform?: string) =>
    fetchJson<ActivityDetailModel>(
      `/api/activity/${owner}/${repo}/${prNumber}${platform ? `?platform=${encodeURIComponent(platform)}` : ""}`
    ),
}
