import { act, cleanup, fireEvent, render, screen } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { afterEach, beforeEach, expect, it, vi } from "vitest"

import { navigation, resetAuthConfig } from "@/lib/api/http"
import { AuthProvider } from "@/lib/auth"

import { LoginPage } from "./login"

beforeEach(() => {
  resetAuthConfig()
  vi.spyOn(navigation, "assign").mockImplementation(() => {})
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

it("lets an account that Kory Source refused choose another one in IAP", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) =>
      url.endsWith("/api/auth/config")
        ? new Response(JSON.stringify({ provider: "iap", configured: true }), { status: 200 })
        : new Response("{}", { status: 403 }),
    ),
  )
  render(<MemoryRouter><AuthProvider><LoginPage /></AuthProvider></MemoryRouter>)
  fireEvent.click(await screen.findByText("Try again"))
  expect(navigation.assign).toHaveBeenCalledWith("/?gcp-iap-mode=CLEAR_LOGIN_COOKIE")
})

it("offers another account once an outage of the sign-in settings ends", async () => {
  vi.useFakeTimers()
  try {
    let status = 503
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) =>
        url.endsWith("/api/auth/config")
          ? new Response(JSON.stringify({ provider: "iap", configured: true }), { status })
          : new Response("{}", { status: 403 }),
      ),
    )
    render(<MemoryRouter><AuthProvider><LoginPage /></AuthProvider></MemoryRouter>)
    await act(() => vi.advanceTimersByTimeAsync(1_000))
    expect(screen.getByText("Loading...")).toBeTruthy()
    status = 200
    await act(() => vi.advanceTimersByTimeAsync(2_000))
    expect(screen.getByText("Try again")).toBeTruthy()
  } finally {
    vi.useRealTimers()
  }
})
