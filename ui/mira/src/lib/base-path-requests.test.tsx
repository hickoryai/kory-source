import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const sources = import.meta.glob<string>("/src/**/*.{ts,tsx}", {
  query: "?raw",
  import: "default",
  eager: true,
})

describe("one API base", () => {
  it("is defined only in lib/api/http.ts", () => {
    const offenders = Object.entries(sources)
      .filter(([file]) => !/\.test\.tsx?$/.test(file))
      .filter(([, text]) => /const\s+API_BASE\s*=/.test(text))
      .map(([file]) => file)
    expect(offenders).toEqual(["/src/lib/api/http.ts"])
  })

  it("never reads VITE_API_URL outside lib/api/http.ts", () => {
    const offenders = Object.entries(sources)
      .filter(([file]) => !/\.test\.tsx?$/.test(file))
      .filter(([, text]) => text.includes("VITE_API_URL") && !text.includes("export const API_BASE"))
      .map(([file]) => file.replace(/^\//, ""))
      .filter((file) => file !== "src/lib/api/http.ts")
    expect(offenders).toEqual([])
  })
})

describe("requests under a base path", () => {
  const calls: { url: string; method: string }[] = []

  beforeEach(() => {
    vi.resetModules()
    window.__BASE_PATH__ = "/source"
    calls.length = 0
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        calls.push({ url, method: init?.method ?? "GET" })
        const body = url.endsWith("/api/auth/config")
          ? { provider: "password", configured: true }
          : url.endsWith("/api/auth/login")
            ? { user: { id: 1, username: "admin", is_admin: true, theme: "light" } }
            : {}
        return new Response(JSON.stringify(body), {
          status: url.endsWith("/api/auth/me") ? 401 : 200,
        })
      }),
    )
  })

  afterEach(() => {
    delete window.__BASE_PATH__
    window.sessionStorage.clear()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("sends the session check, login config, login and logout through the prefix", async () => {
    const { AuthProvider, useAuth } = await import("@/lib/auth")
    const { LoginPage } = await import("@/pages/login")

    function Logout() {
      const { logout } = useAuth()
      return <button onClick={() => void logout()}>out</button>
    }

    render(
      <MemoryRouter initialEntries={["/source/login"]} basename="/source">
        <AuthProvider>
          <LoginPage />
          <Logout />
        </AuthProvider>
      </MemoryRouter>,
    )
    await waitFor(() => expect(calls.some((c) => c.url === "/source/api/auth/config")).toBe(true))
    expect(calls.some((c) => c.url === "/source/api/auth/me")).toBe(true)

    fireEvent.change(await screen.findByLabelText("Username"), { target: { value: "admin" } })
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "pw" } })
    fireEvent.click(screen.getByRole("button", { name: /sign in/i }))
    await waitFor(() =>
      expect(calls).toContainEqual({ url: "/source/api/auth/login", method: "POST" }),
    )

    fireEvent.click(screen.getByRole("button", { name: "out" }))
    await waitFor(() =>
      expect(calls).toContainEqual({ url: "/source/api/auth/logout", method: "POST" }),
    )
    expect(calls.filter((c) => !c.url.startsWith("/source/api/"))).toEqual([])
  })

  it("redirects a 401 to the prefixed login page", async () => {
    const { fetchJson, navigation } = await import("@/lib/api/http")
    const assign = vi.spyOn(navigation, "assign").mockImplementation(() => {})
    await expect(fetchJson("/api/auth/me")).rejects.toThrow()
    await waitFor(() => expect(assign).toHaveBeenCalledWith("/source/login"))
  })

  it("reloads for IAP expiry without replaying a prefixed write", async () => {
    const { fetchJson, navigation, postJson, resetAuthConfig } = await import("@/lib/api/http")
    const reload = vi.spyOn(navigation, "reload").mockImplementation(() => {})
    const assign = vi.spyOn(navigation, "assign").mockImplementation(() => {})
    const fetch = vi.fn(async (_url: string) => new Response("expired", { status: 401 }))
    vi.stubGlobal("fetch", fetch)

    await expect(postJson("/api/write", { enabled: false })).rejects.toThrow("API error 401")
    await waitFor(() => expect(reload).toHaveBeenCalledTimes(1))
    expect(fetch.mock.calls.filter(([path]) => path === "/source/api/write")).toHaveLength(1)

    resetAuthConfig() // the reloaded page
    await expect(fetchJson("/api/repos")).rejects.toThrow()
    await waitFor(() => expect(assign).toHaveBeenCalledWith("/source/login"))
    expect(reload).toHaveBeenCalledTimes(1)
  })
})
