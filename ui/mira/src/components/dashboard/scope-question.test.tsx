import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { afterEach, expect, it, vi } from "vitest"

import { registryApi, type HeldScope } from "@/lib/api/registry"

import { ScopeQuestion } from "./scope-question"

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.useRealTimers()
})

const COMPARE: HeldScope = { id: "chl_1", challenge: "compare", scope: "org", changes: [] }
const ASK: HeldScope = {
  ...COMPARE,
  challenge: "ask_person",
  changes: [
    {
      decision_id: "dec_9",
      title: "Nobody bakes in an outage",
      author: "alex@example.com",
      relation: "narrows",
      effect: "It stays in force.",
      text_clause: "bake anyway",
      decision_clause: "nobody bakes",
    },
  ],
}

const show = (asked: HeldScope | null) => {
  const onDone = vi.fn()
  const view = render(
    <MemoryRouter>
      <ScopeQuestion objectId="dec_1" asked={asked} onDone={onDone} />
    </MemoryRouter>,
  )
  return { onDone, ...view }
}

it("waits for the agent, then names what sharing changes", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const read = vi.spyOn(registryApi, "scopeQuestion").mockResolvedValue({ held: COMPARE })
  const { onDone } = show(COMPARE)
  await screen.findByText(/one of your agents is comparing/)
  expect(screen.queryByRole("button", { name: "Share it anyway" })).toBeNull()
  read.mockResolvedValue({ held: ASK })
  await vi.advanceTimersByTimeAsync(3100)
  const region = await screen.findByRole("region", { name: "Sharing this decision" })
  await waitFor(() => expect(region.textContent).toContain("Nobody bakes in an outage by alex@example.com"))
  expect(onDone).not.toHaveBeenCalled()
})

it.each([
  ["org", 1],
  ["personal", 0],
])("notices an answer given through an agent that leaves it %s", async (scope, times) => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const read = vi.spyOn(registryApi, "scopeQuestion").mockResolvedValue({ held: ASK })
  vi.spyOn(registryApi, "detail").mockResolvedValue({ scope } as never)
  const { onDone } = show(ASK)
  await screen.findByRole("button", { name: "Share it anyway" })
  read.mockResolvedValue({ held: null })
  await vi.advanceTimersByTimeAsync(3100)
  await waitFor(() => expect(screen.queryByRole("button", { name: "Share it anyway" })).toBeNull())
  expect(onDone).toHaveBeenCalledTimes(times)
  expect(screen.queryByText(/^Not shared. The question was answered elsewhere/) !== null).toBe(times === 0)
})

it.each([
  ["org", "Organization"],
  ["repo", "Repository"],
])("names who a reopened question for %s would share it with", async (scope, audience) => {
  vi.spyOn(registryApi, "scopeQuestion").mockResolvedValue({ held: { ...ASK, scope } })
  show(null)
  const region = await screen.findByRole("region", { name: "Sharing this decision" })
  expect(region.textContent).toContain(`from Personal to ${audience}`)
})

it("reports once a switch that waited was made", async () => {
  vi.spyOn(registryApi, "scopeQuestion").mockResolvedValue({ held: null })
  vi.spyOn(registryApi, "detail").mockResolvedValue({ scope: "org" } as never)
  const { onDone } = show(COMPARE)
  await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1))
})

it("says so when a switch that waited ended without being made", async () => {
  vi.spyOn(registryApi, "scopeQuestion").mockResolvedValue({ held: null })
  vi.spyOn(registryApi, "detail").mockResolvedValue({ scope: "personal" } as never)
  const { onDone } = show(COMPARE)
  await screen.findByText(/^Not shared. The question was answered elsewhere, or it ended/)
  expect(onDone).not.toHaveBeenCalled()
})

it("shows nothing and reports nothing when no switch waits", async () => {
  const read = vi.spyOn(registryApi, "scopeQuestion").mockResolvedValue({ held: null })
  const { onDone, container } = show(null)
  await waitFor(() => expect(read).toHaveBeenCalled())
  await Promise.resolve()
  expect(container.innerHTML).toBe("")
  expect(onDone).not.toHaveBeenCalled()
})

it.each([
  ["Share it anyway", "supersede"],
  ["Keep it Personal", "keep"],
])("sends the answer of %s", async (name, choice) => {
  const read = vi.spyOn(registryApi, "scopeQuestion").mockResolvedValue({ held: ASK })
  const answer = vi.spyOn(registryApi, "answerScopeQuestion").mockResolvedValue({ saved: choice === "supersede" })
  const { onDone } = show(ASK)
  fireEvent.click(screen.getByRole("button", { name }))
  await waitFor(() => expect(onDone).toHaveBeenCalled())
  expect(answer).toHaveBeenCalledWith("dec_1", "chl_1", choice)
  expect(read).toHaveBeenCalledTimes(1)
})

it("never answers a question that replaced the one being pressed", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const read = vi.spyOn(registryApi, "scopeQuestion").mockResolvedValue({ held: { ...ASK, scope: "repo" } })
  const answer = vi.spyOn(registryApi, "answerScopeQuestion").mockResolvedValue({ saved: true })
  show({ ...ASK, scope: "repo" })
  const pressed = screen.getByRole("button", { name: "Share it anyway" })
  fireEvent.pointerDown(pressed)
  read.mockResolvedValue({ held: { ...ASK, id: "chl_2" } })
  await vi.advanceTimersByTimeAsync(3100)
  await screen.findByText(/from Personal to Organization/)
  fireEvent.click(pressed)
  expect(answer).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole("button", { name: "Share it anyway" }))
  await waitFor(() => expect(answer).toHaveBeenCalledWith("dec_1", "chl_2", "supersede"))
})

it("finds a question that already waits though the first look failed", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const read = vi.spyOn(registryApi, "scopeQuestion").mockRejectedValueOnce(new Error("offline"))
  read.mockResolvedValue({ held: ASK })
  show(null)
  await vi.advanceTimersByTimeAsync(3100)
  await screen.findByRole("button", { name: "Share it anyway" })
  await screen.findByRole("button", { name: "Keep it Personal" })
})

it.each([
  ["API error 404: not found", false],
  ["API error 502: later", true],
])("after a poll that fails with %s, the question stays: %s", async (message, stays) => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const read = vi.spyOn(registryApi, "scopeQuestion").mockResolvedValue({ held: ASK })
  const { onDone, container } = show(ASK)
  await screen.findByRole("button", { name: "Share it anyway" })
  read.mockRejectedValue(new Error(message))
  await vi.advanceTimersByTimeAsync(3100)
  await waitFor(() => expect(container.innerHTML !== "").toBe(stays))
  const reads = read.mock.calls.length
  await vi.advanceTimersByTimeAsync(6100)
  expect(read.mock.calls.length > reads).toBe(stays)
  expect(onDone).not.toHaveBeenCalled()
})

it("shows why an answer failed though a poll found no question meanwhile", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const read = vi.spyOn(registryApi, "scopeQuestion").mockResolvedValue({ held: ASK })
  let fail: (error: Error) => void = () => {}
  const pending = new Promise<{ saved: boolean }>((_, reject) => {
    fail = reject
  })
  vi.spyOn(registryApi, "answerScopeQuestion").mockReturnValue(pending)
  show(ASK)
  fireEvent.click(await screen.findByRole("button", { name: "Share it anyway" }))
  read.mockRejectedValue(new Error("API error 404: not found"))
  await vi.advanceTimersByTimeAsync(3100)
  screen.getByRole("button", { name: "Share it anyway" })
  fail(new Error("offline"))
  await screen.findByText("offline")
})

it("keeps the question when the answer fails", async () => {
  vi.spyOn(registryApi, "scopeQuestion").mockResolvedValue({ held: ASK })
  vi.spyOn(registryApi, "answerScopeQuestion").mockRejectedValue(new Error("offline"))
  const { onDone } = show(ASK)
  fireEvent.click(screen.getByRole("button", { name: "Share it anyway" }))
  await screen.findByText("offline")
  expect(onDone).not.toHaveBeenCalled()
})

it("clears an answer error when polling finds a different question", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const initial = { ...ASK, scope: "repo" } satisfies HeldScope
  const read = vi.spyOn(registryApi, "scopeQuestion").mockResolvedValue({ held: initial })
  const answer = vi.spyOn(registryApi, "answerScopeQuestion")
    .mockRejectedValueOnce(new Error("The first question ended"))
    .mockResolvedValue({ saved: true })
  show(initial)
  fireEvent.click(screen.getByRole("button", { name: "Share it anyway" }))
  await screen.findByText("The first question ended")
  read.mockResolvedValue({ held: { ...ASK, id: "chl_2" } })
  await vi.advanceTimersByTimeAsync(3100)
  await screen.findByText(/from Personal to Organization/)
  expect(screen.queryByText("The first question ended")).toBeNull()
  fireEvent.click(screen.getByRole("button", { name: "Share it anyway" }))
  await waitFor(() => expect(answer).toHaveBeenLastCalledWith("dec_1", "chl_2", "supersede"))
})
