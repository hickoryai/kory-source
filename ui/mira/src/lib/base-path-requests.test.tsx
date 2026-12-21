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
    vi.unstubAllGlobals()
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
    const assign = vi.fn()
    const original = window.location
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { ...original, set href(v: string) { assign(v) } },
    })
    try {
      const { fetchJson } = await import("@/lib/api/http")
      vi.stubGlobal("fetch", vi.fn(async () => new Response("no", { status: 401 })))
      await expect(fetchJson("/api/repos")).rejects.toThrow()
      expect(assign).toHaveBeenCalledWith("/source/login")
    } finally {
      Object.defineProperty(window, "location", { configurable: true, value: original })
    }
  })
})
