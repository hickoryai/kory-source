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

  it("waits for a switch that runs longer than a browser timer can", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const day = 24 * 60 * 60 * 1000
    const until = (Date.now() + 30 * day) / 1000
    const read = vi
      .spyOn(registryApi, "checkOverride")
      .mockResolvedValueOnce({ ...OFF, on: true, expires_at: until })
      .mockResolvedValue(OFF)
    render(<CheckOverrideCard />)
    await screen.findByRole("button", { name: "Switch checks on" })
    await vi.advanceTimersByTimeAsync(29 * day)
    expect(read).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(day + 5000)
    await screen.findByRole("button", { name: "Switch checks off" })
    vi.useRealTimers()
  })

  it("reads again when the first read fails or comes too early", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const on = { ...OFF, on: true, expires_at: Date.now() / 1000 + 60 }
    vi.spyOn(registryApi, "checkOverride")
      .mockResolvedValueOnce(on)
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValueOnce(on)
      .mockResolvedValue(OFF)
    render(<CheckOverrideCard />)
    await screen.findByRole("button", { name: "Switch checks on" })
    await vi.advanceTimersByTimeAsync(62_000)
    await screen.findByRole("alert")
    await vi.advanceTimersByTimeAsync(11_000)
    await screen.findByRole("button", { name: "Switch checks off" })
    expect(screen.queryByRole("alert")).toBeNull()
    vi.useRealTimers()
  })

  it("drops a read that started before the last click", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const on = { ...OFF, on: true, expires_at: Date.now() / 1000 + 60 }
    let answer: (state: CheckOverride) => void = () => {}
    vi.spyOn(registryApi, "checkOverride")
      .mockResolvedValueOnce(on)
      .mockReturnValueOnce(new Promise((resolve) => { answer = resolve }))
    vi.spyOn(registryApi, "setCheckOverride")
      .mockResolvedValueOnce(OFF)
      .mockResolvedValueOnce({ ...OFF, on: true })
    render(<CheckOverrideCard />)
    await screen.findByRole("button", { name: "Switch checks on" })
    await vi.advanceTimersByTimeAsync(62_000)
    fireEvent.click(screen.getByRole("button", { name: "Switch checks on" }))
    fireEvent.click(await screen.findByRole("button", { name: "Switch checks off" }))
    await screen.findByRole("button", { name: "Switch checks on" })
    answer(OFF)
    await vi.advanceTimersByTimeAsync(100)
    expect(screen.getByRole("button", { name: "Switch checks on" })).toBeTruthy()
    vi.useRealTimers()
  })

  it("reads again when a click dropped a read and the change failed", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const on = { ...OFF, on: true, expires_at: Date.now() / 1000 + 60 }
    let answer: (state: CheckOverride) => void = () => {}
    const read = vi.spyOn(registryApi, "checkOverride")
      .mockResolvedValueOnce(on)
      .mockReturnValueOnce(new Promise((resolve) => { answer = resolve }))
      .mockResolvedValue(OFF)
    vi.spyOn(registryApi, "setCheckOverride").mockRejectedValue(new Error("offline"))
    render(<CheckOverrideCard />)
    await screen.findByRole("button", { name: "Switch checks on" })
    await vi.advanceTimersByTimeAsync(62_000)
    fireEvent.click(screen.getByRole("button", { name: "Switch checks on" }))
    await screen.findByRole("alert")
    answer(on)
    await vi.advanceTimersByTimeAsync(6_000)
    expect(read).toHaveBeenCalledTimes(3)
    await screen.findByRole("button", { name: "Switch checks off" })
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
