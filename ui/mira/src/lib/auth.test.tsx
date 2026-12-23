import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { afterEach, beforeEach, expect, it, vi } from "vitest"

import { navigation, resetAuthConfig } from "@/lib/api/http"
import { AuthProvider, useAuth } from "@/lib/auth"

function SignOut() {
  const { user, logout } = useAuth()
  return user ? <button onClick={() => void logout()}>Sign out</button> : <p>signed out</p>
}

function serve(logout: unknown, logoutStatus: number | "offline" = 200, provider = "iap") {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      const body = url.endsWith("/api/auth/me")
        ? { id: 1, username: "member@example.com", is_admin: false, theme: "dark" }
        : url.endsWith("/api/auth/config")
          ? { provider, configured: true }
          : logout
      const status = url.endsWith("/api/auth/logout") ? logoutStatus : 200
      if (status === "offline") throw new TypeError("Failed to fetch")
      return new Response(JSON.stringify(body), { status })
    }),
  )
}

beforeEach(() => {
  resetAuthConfig()
  vi.spyOn(navigation, "assign").mockImplementation(() => {})
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

it("signs out of IAP through IAP's own sign-out URL", async () => {
  serve({ ok: true, redirect: "/?gcp-iap-mode=CLEAR_LOGIN_COOKIE" })
  render(<AuthProvider><SignOut /></AuthProvider>)
  fireEvent.click(await screen.findByText("Sign out"))
  await waitFor(() =>
    expect(navigation.assign).toHaveBeenCalledWith("/?gcp-iap-mode=CLEAR_LOGIN_COOKIE"),
  )
})

it.each([401, 403, 503, "offline"] as const)("ends IAP's session when the sign-out request fails with %s", async (status) => {
  const reload = vi.spyOn(navigation, "reload").mockImplementation(() => {})
  serve({}, status)
  render(<AuthProvider><SignOut /></AuthProvider>)
  fireEvent.click(await screen.findByText("Sign out"))
  await waitFor(() =>
    expect(navigation.assign).toHaveBeenCalledWith("/?gcp-iap-mode=CLEAR_LOGIN_COOKIE"),
  )
  expect(reload).not.toHaveBeenCalled()
})

it("stays signed in when a password sign-out gets no answer", async () => {
  serve({}, "offline", "password")
  render(<AuthProvider><SignOut /></AuthProvider>)
  const button = await screen.findByText("Sign out")
  await act(async () => void fireEvent.click(button))
  expect(screen.getByText("Sign out")).toBeTruthy()
  expect(navigation.assign).not.toHaveBeenCalled()
})

it("signs in when the browser refuses to store the theme", async () => {
  serve({})
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new DOMException("denied", "SecurityError")
  })
  render(<AuthProvider><Session /></AuthProvider>)
  expect(await screen.findByText("signed in iap")).toBeTruthy()
})

it.each(["/\t/other.example.com", "/\n/other.example.com", "//other.example.com/", "https://other.example.com/", "/\\other.example.com"])(
  "never follows a sign-out redirect off this site: %s",
  async (redirect) => {
    serve({ ok: true, redirect })
    render(<AuthProvider><SignOut /></AuthProvider>)
    fireEvent.click(await screen.findByText("Sign out"))
    await screen.findByText("signed out")
    expect(navigation.assign).not.toHaveBeenCalled()
  },
)

/** Answer the session check with each step in turn, then with a signed-in user. */
function serveSession(provider: string, steps: (number | "offline")[], configured = true) {
  const checks = vi.fn()
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/api/auth/config")) {
        return new Response(JSON.stringify({ provider, configured }))
      }
      checks()
      const step = steps.shift() ?? 200
      if (step === "offline") throw new TypeError("Failed to fetch")
      const user = { id: 1, username: "member@example.com", is_admin: false, theme: "dark" }
      return new Response(JSON.stringify(step === 200 ? user : {}), { status: step })
    }),
  )
  return checks
}

function Session() {
  const { user, loading, provider } = useAuth()
  return <p>{loading ? "loading" : user ? `signed in ${provider}` : "signed out"}</p>
}

it("waits for a starting server behind IAP instead of treating it as signed out", async () => {
  vi.useFakeTimers()
  try {
    const checks = serveSession("iap", [503, "offline"])
    render(<AuthProvider><Session /></AuthProvider>)
    await act(() => vi.advanceTimersByTimeAsync(1_000))
    expect(screen.getByText("loading")).toBeTruthy()
    await act(() => vi.advanceTimersByTimeAsync(2_000))
    expect(screen.getByText("loading")).toBeTruthy()
    await act(() => vi.advanceTimersByTimeAsync(2_000))
    expect(screen.getByText("signed in iap")).toBeTruthy()
    expect(checks).toHaveBeenCalledTimes(3)
    expect(navigation.assign).not.toHaveBeenCalled()
  } finally {
    vi.useRealTimers()
  }
})

it.each([
  [503, "/api/auth/"],
  ["offline", "/api/auth/"],
  [503, "/api/auth/config"],
] as const)("recovers from an outage: %s on %s", async (down, route) => {
  vi.useFakeTimers()
  try {
    serve({})
    const answer = globalThis.fetch
    let outage = true
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (!outage || !url.includes(route)) return answer(url)
        if (down === "offline") throw new TypeError("Failed to fetch")
        return new Response("{}", { status: down })
      }),
    )
    render(<AuthProvider><Session /></AuthProvider>)
    await act(() => vi.advanceTimersByTimeAsync(5_000))
    const waiting = route === "/api/auth/" ? "loading" : "signed in unavailable"
    expect(screen.getByText(waiting)).toBeTruthy()
    outage = false
    await act(() => vi.advanceTimersByTimeAsync(2_000))
    expect(screen.getByText("signed in iap")).toBeTruthy()
  } finally {
    vi.useRealTimers()
  }
})

it("stops asking once the page is gone", async () => {
  vi.useFakeTimers()
  try {
    const checks = serveSession("iap", [503, 503, 503])
    const { unmount } = render(<AuthProvider><Session /></AuthProvider>)
    await act(() => vi.advanceTimersByTimeAsync(100))
    unmount()
    await act(() => vi.advanceTimersByTimeAsync(10_000))
    expect(checks).toHaveBeenCalledTimes(1)
  } finally {
    vi.useRealTimers()
  }
})

it.each([
  ["iap", 403, true],
  ["iap", 503, false],
  ["password", 503, true],
] as const)("does not ask again: %s, %s, configured %s", async (provider, status, configured) => {
  const checks = serveSession(provider, [status], configured)
  render(<AuthProvider><Session /></AuthProvider>)
  await screen.findByText("signed out")
  expect(checks).toHaveBeenCalledTimes(1)
})
