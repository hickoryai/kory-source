import { fetchJson } from "./http"
import type { PackageSearchHit } from "./types"

export interface PackageSearchPage {
  /** The first matches, up to the server's list limit. */
  hits: PackageSearchHit[]
  /** Every match, and every repository that has one. */
  total: number
  repositories: number
}

// Cross-repo package search.
export const packagesApi = {
  searchPackages: (params: {
    name?: string
    version?: string
    kind?: string
    is_dev?: boolean
  }) => {
    const qs = new URLSearchParams({ totals: "true" })
    if (params.name) qs.set("name", params.name)
    if (params.version) qs.set("version", params.version)
    if (params.kind) qs.set("kind", params.kind)
    if (params.is_dev !== undefined) qs.set("is_dev", String(params.is_dev))
    return fetchJson<PackageSearchPage>(
      `/api/packages/search?${qs.toString()}`
    )
  },
}
