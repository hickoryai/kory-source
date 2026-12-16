import { BASE_PATH, withBase } from "@/lib/base-path"

// Shared fetch helpers for the API client. Domain modules under `lib/api/`
// import these; `lib/api.ts` composes the modules into the single `api` object.

// Empty default → same-origin requests (production single-container).
// In dev, set VITE_API_URL=http://localhost:8100 in ui/mira/.env.local.
export const API_BASE = import.meta.env.VITE_API_URL || BASE_PATH

export type AuthConfig = {
  provider: "password" | "google" | "iap" | "unavailable"
  configured: boolean
  google_client_id?: string
  google_login_url?: string
}

const UNAVAILABLE: AuthConfig = { provider: "unavailable", configured: false }
let authConfig: Promise<AuthConfig> | null = null

/** The deployment's sign-in settings, fetched once per page load. */
export function loadAuthConfig(): Promise<AuthConfig> {
  if (!authConfig) {
    const pending = fetch(`${API_BASE}/api/auth/config`, {
      credentials: "include",
      headers: { "X-Requested-With": "XMLHttpRequest" },
    }).then(async (res) => {
      // Kory Source serves this route without authentication, so a 401 comes
      // from Identity-Aware Proxy in front of it.
      if (res.status === 401) return { provider: "iap", configured: true } as AuthConfig
      if (!res.ok) throw new Error("Sign-in configuration unavailable")
      return (await res.json()) as AuthConfig
    })
    authConfig = pending
    // Try again on the next call rather than remembering a failure.
    pending.catch(() => {
      if (authConfig === pending) authConfig = null
    })
  }
  return authConfig.catch(() => UNAVAILABLE)
}

/** Forget the cached settings. For tests. */
export function resetAuthConfig(): void {
  authConfig = null
}

/** Page navigation, kept in one object so tests can observe it. */
export const navigation = {
  reload: () => window.location.reload(),
  assign: (url: string) => window.location.assign(url),
}

const IAP_RELOAD_KEY = "kory.iap-reload"
// A second 401 this soon after reloading is not an expired IAP session, so
// the page stops reloading and shows the sign-in page instead.
const IAP_RELOAD_WINDOW_MS = 60_000

/**
 * Reload the current page so Identity-Aware Proxy can renew its session.
 * The failed request is never retried. Returns false, without reloading, if
 * this tab already reloaded for IAP within the last minute.
 */
export function reloadForIap(): boolean {
  const last = Number(window.sessionStorage.getItem(IAP_RELOAD_KEY))
  if (last > 0 && Date.now() - last < IAP_RELOAD_WINDOW_MS) return false
  window.sessionStorage.setItem(IAP_RELOAD_KEY, String(Date.now()))
  navigation.reload()
  return true
}

async function unauthorized(toLogin: boolean): Promise<void> {
  const { provider } = await loadAuthConfig()
  if (provider === "iap" && reloadForIap()) return
  const loginPath = withBase("/login")
  if ((toLogin || provider === "iap") && window.location.pathname !== loginPath) {
    navigation.assign(loginPath)
  }
}

/**
 * Every dashboard API request goes through here. `X-Requested-With` makes
 * Identity-Aware Proxy answer an expired session with 401 instead of a
 * redirect to Google that `fetch` cannot follow. A 401 behind IAP reloads the
 * page once; `toLogin` also sends other providers to the sign-in page.
 */
export async function apiFetch(
  path: string,
  init: RequestInit = {},
  { toLogin = false }: { toLogin?: boolean } = {},
): Promise<Response> {
  const headers = new Headers(init.headers)
  headers.set("X-Requested-With", "XMLHttpRequest")
  const res = await fetch(`${API_BASE}${path}`, { ...init, headers, credentials: "include" })
  if (res.status === 401) void unauthorized(toLogin)
  return res
}

export async function fetchJson<T>(path: string): Promise<T> {
  const res = await apiFetch(path, {}, { toLogin: true })
  if (!res.ok) throw new Error(`API error ${res.status}: ${await res.text()}`)
  return res.json() as Promise<T>
}

/** A list response plus the full match count the server puts in `X-Total-Count`. */
export async function fetchPage<T>(path: string): Promise<{ items: T[]; total: number }> {
  const res = await apiFetch(path, {}, { toLogin: true })
  if (!res.ok) throw new Error(`API error ${res.status}: ${await res.text()}`)
  const items = (await res.json()) as T[]
  const header = Number(res.headers.get("X-Total-Count"))
  return { items, total: Number.isFinite(header) && header >= items.length ? header : items.length }
}

export async function postJson<T>(path: string, body: unknown): Promise<T> {
  const res = await apiFetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  })
  if (!res.ok) throw new Error(`API error ${res.status}: ${await res.text()}`)
  return res.json() as Promise<T>
}

export async function putJson<T>(path: string, body: unknown): Promise<T> {
  const res = await apiFetch(path, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  })
  if (!res.ok) throw new Error(`API error ${res.status}: ${await res.text()}`)
  return res.json() as Promise<T>
}

export async function deleteJson(path: string): Promise<void> {
  const res = await apiFetch(path, { method: "DELETE" })
  if (!res.ok) throw new Error(`API error ${res.status}: ${await res.text()}`)
}

export async function patchJson<T>(path: string, body?: unknown): Promise<T> {
  const res = await apiFetch(path, {
    method: "PATCH",
    ...(body !== undefined
      ? {
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        }
      : {}),
  })
  if (!res.ok) throw new Error(`API error ${res.status}: ${await res.text()}`)
  return res.json() as Promise<T>
}
