import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { MemoryRouter, Route, Routes } from "react-router"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { api } from "@/lib/api"

import { SettingsPage } from "./settings"

vi.mock("@/lib/auth", () => ({
  useAuth: () => ({ user: { id: 1, username: "example", is_admin: true } }),
}))

function show() {
  render(
    <MemoryRouter initialEntries={["/settings/models"]}>
      <Routes>
        <Route path="/settings/:section" element={<SettingsPage />} />
      </Routes>
    </MemoryRouter>
  )
}

describe("ticket dispatch GitHub token", () => {
  beforeEach(() => {
    const pending = () => new Promise<never>(() => {})
    vi.spyOn(api, "getJev").mockImplementation(pending)
    vi.spyOn(api, "getModels").mockImplementation(pending)
    vi.spyOn(api, "getGlobalSettings").mockImplementation(pending)
  })
  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
  })

  it("goes from not set to set and clears the field", async () => {
    vi.spyOn(api, "getTicketGithubToken").mockResolvedValue({
      set: false,
      warning: "No token yet.",
    })
    const save = vi
      .spyOn(api, "saveTicketGithubToken")
      .mockResolvedValue({ set: true })
    show()
    expect(await screen.findByText("Not set")).toBeTruthy()
    expect(screen.getByText("No token yet.")).toBeTruthy()
    const field = screen.getByLabelText<HTMLInputElement>("GitHub token")
    expect(field.type).toBe("password")
    fireEvent.change(field, { target: { value: " example-token " } })
    fireEvent.click(screen.getByText("Verify and save token"))
    expect(await screen.findByText("Set")).toBeTruthy()
    expect(save).toHaveBeenCalledWith("example-token")
    expect(field.value).toBe("")
    expect(screen.queryByText("No token yet.")).toBeNull()
  })

  it.each([
    [500, /from the registry database/],
    [403, /Only an administrator/],
    [502, /Reload to try again/],
  ])("says why the setting did not load on HTTP %i", async (status, text) => {
    vi.spyOn(api, "getTicketGithubToken").mockRejectedValue(
      new Error(`API error ${status}: failed`)
    )
    show()
    expect(await screen.findByText(text)).toBeTruthy()
  })

  it.each([
    [400, /GitHub rejected this token/],
    [422, /not a valid token/],
    [502, /Could not verify the token with GitHub/],
  ])("says why a save failed on HTTP %i", async (status, text) => {
    vi.spyOn(api, "getTicketGithubToken").mockResolvedValue({ set: true })
    vi.spyOn(api, "saveTicketGithubToken").mockRejectedValue(
      new Error(`API error ${status}: failed`)
    )
    show()
    fireEvent.change(await screen.findByLabelText("Replace GitHub token"), {
      target: { value: "example token" },
    })
    fireEvent.click(screen.getByText("Verify and replace token"))
    expect(await screen.findByText(text)).toBeTruthy()
    expect(screen.getByText("Set")).toBeTruthy()
  })
})
