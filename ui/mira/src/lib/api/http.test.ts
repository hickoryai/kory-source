import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import {
  apiFetch,
  fetchJson,
  leaveForIapSignOut,
  loadAuthConfig,
  navigation,
  postJson,
  resetAuthConfig,
} from "./http"
import { reposApi } from "./repos"
import type { RepoListItem } from "./types"

type Reply = { status: number; body?: unknown }

function serve(config: Reply, api: Reply) {
  const calls: { url: string; init: RequestInit }[] = []
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit = {}) => {
      calls.push({ url, init })
      const reply = url.endsWith("/api/auth/config") ? config : api
      return new Response(JSON.stringify(reply.body ?? {}), { status: reply.status })
    }),
  )
  return calls
}

const IAP = { status: 200, body: { provider: "iap", configured: true } }
const PASSWORD = { status: 200, body: { provider: "password", configured: true } }
const settle = () => new Promise((resolve) => setTimeout(resolve, 0))

beforeEach(() => {
  resetAuthConfig()
  window.sessionStorage.clear()
  vi.spyOn(navigation, "reload").mockImplementation(() => {})
  vi.spyOn(navigation, "assign").mockImplementation(() => {})
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe("apiFetch", () => {
  it("marks every request so IAP answers expiry with 401, and keeps caller headers", async () => {
    const calls = serve(PASSWORD, { status: 200 })
    await apiFetch("/api/thing", { method: "PUT", headers: { "Content-Type": "application/json" } })
    const headers = new Headers(calls[0].init.headers)
    expect(headers.get("X-Requested-With")).toBe("XMLHttpRequest")
    expect(headers.get("Content-Type")).toBe("application/json")
    expect(calls[0].init.credentials).toBe("include")
  })

  it("reloads the current page once when IAP's session expires, without retrying", async () => {
    const calls = serve(IAP, { status: 401 })
    await expect(postJson("/api/write", { a: 1 })).rejects.toThrow("API error 401")
    await settle()
    expect(navigation.reload).toHaveBeenCalledTimes(1)
    expect(calls.filter((call) => call.url.endsWith("/api/write"))).toHaveLength(1)
  })

  it("reloads once for a burst of 401s and never cancels it with the sign-in page", async () => {
    serve(IAP, { status: 401 })
    await Promise.allSettled([fetchJson("/api/a"), fetchJson("/api/b"), postJson("/api/c", {})])
    await settle()
    await expect(fetchJson("/api/late")).rejects.toThrow()
    await settle()
    expect(navigation.reload).toHaveBeenCalledTimes(1)
    expect(navigation.assign).not.toHaveBeenCalled()
  })

  it("does not interrupt sign-out with a reload", async () => {
    serve(IAP, { status: 401 })
    leaveForIapSignOut()
    await expect(fetchJson("/api/poll")).rejects.toThrow()
    await settle()
    expect(navigation.reload).not.toHaveBeenCalled()
    expect(navigation.assign).toHaveBeenCalledTimes(1)
  })

  it("handles expiry again after the back button restores the page", async () => {
    serve(IAP, { status: 401 })
    leaveForIapSignOut()
    window.dispatchEvent(Object.assign(new Event("pageshow"), { persisted: true }))
    await expect(fetchJson("/api/a")).rejects.toThrow()
    await settle()
    expect(navigation.reload).toHaveBeenCalledTimes(1)
  })

  it("stops reloading and shows the sign-in page if the 401 persists", async () => {
    serve(IAP, { status: 401 })
    await expect(fetchJson("/api/a")).rejects.toThrow()
    await settle()
    resetAuthConfig() // the reloaded page
    await expect(fetchJson("/api/b")).rejects.toThrow()
    await settle()
    expect(navigation.reload).toHaveBeenCalledTimes(1)
    expect(navigation.assign).toHaveBeenCalledWith("/login")
  })

  it("keeps the password provider's behavior", async () => {
    serve(PASSWORD, { status: 401 })
    await expect(postJson("/api/write", {})).rejects.toThrow()
    await settle()
    expect(navigation.assign).not.toHaveBeenCalled()
    await expect(fetchJson("/api/read")).rejects.toThrow()
    await settle()
    expect(navigation.reload).not.toHaveBeenCalled()
    expect(navigation.assign).toHaveBeenCalledWith("/login")
  })
})

describe("loadAuthConfig", () => {
  it("treats a 401 on the public config route as IAP in front of it", async () => {
    serve({ status: 401 }, { status: 200 })
    expect((await loadAuthConfig()).provider).toBe("iap")
  })

  it("reports unavailable on failure and fetches again next time", async () => {
    const calls = serve({ status: 500 }, { status: 200 })
    expect(await loadAuthConfig()).toEqual({ provider: "unavailable", configured: false })
    await loadAuthConfig()
    expect(calls).toHaveLength(2)
  })
})

describe("setRepoEnabled", () => {
  const repo: RepoListItem = {
    owner: "example/group name",
    repo: "demo#repo",
    platform: "gitlab",
    enabled: true,
    status: "indexed",
    index_mode: "full",
    file_count: 0,
    file_count_estimate: 0,
    installation_id: 0,
    error: "",
    last_indexed: null,
  }

  it("reloads after IAP expiry without replaying the repository mutation", async () => {
    const calls = serve(IAP, { status: 401, body: { detail: "Sign-in expired" } })
    await expect(reposApi.setRepoEnabled(repo, false)).rejects.toThrow("Sign-in expired")
    await settle()

    expect(navigation.reload).toHaveBeenCalledTimes(1)
    const mutations = calls.filter((call) => call.init.method === "PUT")
    expect(mutations).toHaveLength(1)
    const [{ url, init }] = mutations
    expect(url).toMatch(/\/api\/repos\/example\/group%20name\/demo%23repo\/enabled$/)
    expect(init.credentials).toBe("include")
    expect(init.body).toBe(JSON.stringify({ platform: "gitlab", enabled: false }))
    const headers = new Headers(init.headers)
    expect(headers.get("Content-Type")).toBe("application/json")
    expect(headers.get("X-Requested-With")).toBe("XMLHttpRequest")
  })

  it("preserves structured errors from the repository endpoint", async () => {
    serve(IAP, { status: 409, body: { detail: { message: "Repository update rejected" } } })
    await expect(reposApi.setRepoEnabled(repo, false)).rejects.toThrow("Repository update rejected")
    expect(navigation.reload).not.toHaveBeenCalled()
  })
})
