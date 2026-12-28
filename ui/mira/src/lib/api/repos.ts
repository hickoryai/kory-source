import { apiFetch, deleteJson, fetchJson, postJson, putJson } from "./http"
import type {
  DependencyGraph,
  ExternalRefModel,
  FileModel,
  PackageModel,
  RepoDetail,
  RepoListItem,
  ReviewContextModel,
  ReviewEventModel,
} from "./types"

const platformQuery = (platform?: string) =>
  platform ? `?platform=${encodeURIComponent(platform)}` : ""

// Repositories: detail, files, dependencies, indexing, reviews, and the
// per-repo review-context entries.
export const reposApi = {
  listRepos: (includeDisabled = false) =>
    fetchJson<RepoListItem[]>(includeDisabled ? "/api/repos?include_disabled=true" : "/api/repos"),

  setRepoEnabled: async (record: RepoListItem, enabled: boolean) => {
    const owner = record.owner.split("/").map(encodeURIComponent).join("/")
    const repo = encodeURIComponent(record.repo)
    const response = await apiFetch(`/api/repos/${owner}/${repo}/enabled`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ platform: record.platform, enabled }),
    })
    if (!response.ok) {
      const payload = await response.json().catch(() => null)
      const detail = payload?.detail
      throw new Error(
        detail?.message ?? (typeof detail === "string" ? detail : "Could not update repository"),
      )
    }
    return response.json() as Promise<{ enabled: boolean }>
  },

  getRepo: (owner: string, repo: string, platform?: string) =>
    fetchJson<RepoDetail>(`/api/repos/${owner}/${repo}${platformQuery(platform)}`),

  getFiles: (owner: string, repo: string) =>
    fetchJson<FileModel[]>(`/api/repos/${owner}/${repo}/files`),

  getDependencies: (owner: string, repo: string) =>
    fetchJson<DependencyGraph>(`/api/repos/${owner}/${repo}/dependencies`),

  getExternalRefs: (owner: string, repo: string) =>
    fetchJson<ExternalRefModel[]>(`/api/repos/${owner}/${repo}/external-refs`),

  getPackages: (owner: string, repo: string, platform?: string) =>
    fetchJson<PackageModel[]>(`/api/repos/${owner}/${repo}/packages${platformQuery(platform)}`),

  getBlastRadius: (owner: string, repo: string, paths?: string[], platform?: string) => {
    const params = new URLSearchParams()
    if (platform) params.set("platform", platform)
    if (paths?.length) params.set("changed_paths", paths.join(","))
    return fetchJson<{
      internal: {
        path: string
        summary: string
        affected_symbols: string[]
        depth: number
      }[]
      cross_repo: {
        repo: string
        files: {
          path: string
          kind: string
          target: string
          description: string
        }[]
        edge_kind: string
      }[]
    }>(
      `/api/repos/${owner}/${repo}/blast-radius?${params}`,
    )
  },

  // Indexing
  triggerIndex: (owner: string, repo: string, full = false, platform?: string) =>
    postJson<{ status: string }>(
      `/api/repos/${owner}/${repo}/index?${new URLSearchParams({ full: String(full), platform: platform ?? "" })}`,
      {}
    ),

  cancelIndex: (owner: string, repo: string, platform?: string) =>
    deleteJson(`/api/repos/${owner}/${repo}/index${platformQuery(platform)}`),

  getIndexingStatus: () =>
    fetchJson<
      {
        repo: string
        platform?: string
        status: string
        files_total: number
        files_done: number
        started_at: number
        finished_at: number
        error: string
      }[]
    >("/api/indexing/status"),

  // Review events
  listReviews: (owner: string, repo: string, limit = 50) =>
    fetchJson<ReviewEventModel[]>(
      `/api/repos/${owner}/${repo}/reviews?limit=${limit}`
    ),

  // Review context
  listContext: (owner: string, repo: string, platform?: string) =>
    fetchJson<ReviewContextModel[]>(`/api/repos/${owner}/${repo}/context${platformQuery(platform)}`),

  createContext: (
    owner: string,
    repo: string,
    title: string,
    content: string,
    platform?: string
  ) =>
    postJson<ReviewContextModel>(`/api/repos/${owner}/${repo}/context${platformQuery(platform)}`, {
      title,
      content,
    }),

  updateContext: (
    owner: string,
    repo: string,
    id: number,
    title: string,
    content: string,
    platform?: string
  ) =>
    putJson<ReviewContextModel>(`/api/repos/${owner}/${repo}/context/${id}${platformQuery(platform)}`, {
      title,
      content,
    }),

  deleteContext: (owner: string, repo: string, id: number, platform?: string) =>
    deleteJson(`/api/repos/${owner}/${repo}/context/${id}${platformQuery(platform)}`),
}
