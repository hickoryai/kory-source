import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"

import { registryApi, type CheckOverride } from "@/lib/api/registry"

import { CheckOverrideCard } from "./check-override"

const OFF: CheckOverride = {
  on: false, set_at: null, expires_at: null, still_enforced: ["access_control"], uses: [],
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe("Decision checks switch", () => {
  it("switches the checks off with one click and lists the uses", async () => {
    vi.spyOn(registryApi, "checkOverride").mockResolvedValue(OFF)
    const set = vi.spyOn(registryApi, "setCheckOverride").mockResolvedValue({
      ...OFF, on: true, uses: [{ gate: "text_check", subject: "BAK-1", at: 1 }],
    })
    render(<CheckOverrideCard />)
    fireEvent.click(await screen.findByRole("button", { name: "Switch checks off" }))
    await screen.findByText("Decision checks are off for your work")
    expect(set).toHaveBeenCalledWith(true)
    expect(screen.getByText(/text check, BAK-1/)).toBeTruthy()
  })

  it("shows the checks on again when a timed switch runs out", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const until = Date.now() / 1000 + 60
    const read = vi
      .spyOn(registryApi, "checkOverride")
      .mockResolvedValueOnce({ ...OFF, on: true, expires_at: until })
      .mockResolvedValue(OFF)
    render(<CheckOverrideCard />)
    await screen.findByRole("button", { name: "Switch checks on" })
    await vi.advanceTimersByTimeAsync(62_000)
    await screen.findByRole("button", { name: "Switch checks off" })
    expect(read).toHaveBeenCalledTimes(2)
    vi.useRealTimers()
  })

  it("keeps the state and says why when the change fails", async () => {
    vi.spyOn(registryApi, "checkOverride").mockResolvedValue(OFF)
    vi.spyOn(registryApi, "setCheckOverride").mockRejectedValue(new Error("not signed in"))
    render(<CheckOverrideCard />)
    fireEvent.click(await screen.findByRole("button", { name: "Switch checks off" }))
    expect((await screen.findByRole("alert")).textContent).toContain("not signed in")
    expect(screen.getByText("Decision checks are on for your work")).toBeTruthy()
  })
})
