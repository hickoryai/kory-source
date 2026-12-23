import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { afterEach, beforeEach, expect, it, vi } from "vitest"

import { navigation, resetAuthConfig } from "@/lib/api/http"
import { AuthProvider, useAuth } from "@/lib/auth"

function SignOut() {
  const { user, logout } = useAuth()
  return user ? <button onClick={() => void logout()}>Sign out</button> : <p>signed out</p>
}

function serve(logout: unknown, logoutStatus = 200) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      const body = url.endsWith("/api/auth/me")
        ? { id: 1, username: "member@example.com", is_admin: false, theme: "dark" }
        : url.endsWith("/api/auth/config")
          ? { provider: "iap", configured: true }
          : logout
      const status = url.endsWith("/api/auth/logout") ? logoutStatus : 200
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

it("signs out, rather than renewing the session, when IAP's session has expired", async () => {
  const reload = vi.spyOn(navigation, "reload").mockImplementation(() => {})
  serve({}, 401)
  render(<AuthProvider><SignOut /></AuthProvider>)
  fireEvent.click(await screen.findByText("Sign out"))
  await waitFor(() =>
    expect(navigation.assign).toHaveBeenCalledWith("/?gcp-iap-mode=CLEAR_LOGIN_COOKIE"),
  )
  expect(reload).not.toHaveBeenCalled()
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
