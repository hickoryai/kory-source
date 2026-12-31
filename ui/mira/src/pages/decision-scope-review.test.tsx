import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { afterEach, expect, it, vi } from "vitest"

import { registryApi, type ScopeReview } from "@/lib/api/registry"

import { DecisionScopeReview } from "./decision-scope-review"

const reader = vi.hoisted(() => ({ id: 1 }))
vi.mock("@/lib/auth", () => ({ useAuth: () => ({ user: { id: reader.id } }) }))

afterEach(() => {
  cleanup()
  reader.id = 1
  vi.restoreAllMocks()
})

const TEXT = "Approve scope backfill abc123"
const decision = (n: number, title = `Likes tea ${n}`) => ({
  decision_id: `dec_${n}`,
  title,
  summary: `Summary ${n}`,
  scope: "repo",
  reason: "clear_preference",
})
const REVIEW: ScopeReview = {
  run: "run_1",
  digest: "abc123",
  state: "waiting",
  outcomes: { candidate: 2, product: 3, unclear: 1 },
  changed_since_preview: 0,
  examples: [decision(1), decision(2)],
  candidates: [decision(1), decision(2)],
  unclear: [{ ...decision(9, "Later maybe"), summary: undefined, reason: "open_conflict" }],
  approve_with: TEXT,
}

const page = () => (
  <MemoryRouter>
    <DecisionScopeReview />
  </MemoryRouter>
)
const answers = (...items: Awaited<ReturnType<typeof registryApi.scopeReview>>["items"][]) => {
  const read = vi.spyOn(registryApi, "scopeReview")
  for (const list of items) read.mockResolvedValueOnce({ items: list })
  return read.mockResolvedValue({ items: items.at(-1) ?? [] })
}
const card = () => screen.findByRole("region", { name: "Your older decisions" })

it("shows the counts, every change and the unclear ones", async () => {
  answers([REVIEW])
  render(page())
  const text = (await card()).textContent
  expect(text).toContain("2 decisions of yours look like your own preference")
  expect(text).toContain("only you and admins can read them")
  expect(text).toContain("Would become Personal:2")
  expect(text).toContain("Stay shared:4")
  expect(screen.getAllByText("Repository → Personal")).toHaveLength(2)
  expect(text).toContain("1 unclear, stays shared")
  expect(text).toContain("It has an open conflict.")
  expect(screen.getByRole("link", { name: "Likes tea 1" })).toBeTruthy()
})

it("offers the whole list beside the examples", async () => {
  const all = Array.from({ length: 12 }, (_, i) => decision(i))
  answers([{ ...REVIEW, candidates: all, examples: all.slice(0, 10) }])
  render(page())
  const list = (await screen.findByText("All 12 that would change")).closest("details")!
  expect(within(list).getAllByRole("link", { hidden: true })).toHaveLength(12)
})

it("approves only with the exact text, and then says that the change waits", async () => {
  answers([REVIEW], [{ run: "run_1", approval: "dec_a", state: "approved", count: 2 }])
  const approve = vi.spyOn(registryApi, "approveScopeReview").mockResolvedValue({ approval: "d" })
  render(page())
  const button = await screen.findByRole<HTMLButtonElement>("button", { name: "Approve 2 changes" })
  expect(button.disabled).toBe(true)
  const input = screen.getByRole("textbox", { name: "Your approval" })
  fireEvent.change(input, { target: { value: "yes" } })
  expect(button.disabled).toBe(true)
  fireEvent.change(input, { target: { value: TEXT } })
  fireEvent.click(button)
  await screen.findByText(/You approved making 2 decisions Personal. The change is not made yet/)
  expect(screen.getByText("dec_a")).toBeTruthy()
  expect(approve).toHaveBeenCalledWith(REVIEW, TEXT)
  expect(screen.queryByRole("textbox")).toBeNull()
})

it("keeps everything shared", async () => {
  answers([REVIEW], [])
  const decline = vi.spyOn(registryApi, "declineScopeReview").mockResolvedValue({ ok: true })
  render(page())
  fireEvent.click(await screen.findByRole("button", { name: "Keep shared" }))
  await waitFor(() => expect(screen.queryByRole("region")).toBeNull())
  expect(decline).toHaveBeenCalledWith(REVIEW)
})

it("offers a reload when an answer is refused", async () => {
  const read = answers([REVIEW], [])
  vi.spyOn(registryApi, "declineScopeReview").mockRejectedValue(new Error("400"))
  render(page())
  fireEvent.click(await screen.findByRole("button", { name: "Keep shared" }))
  expect((await screen.findByRole("alert")).textContent).toContain("Your answer was not saved")
  fireEvent.click(screen.getByRole("button", { name: "Reload it" }))
  await waitFor(() => expect(screen.queryByRole("region")).toBeNull())
  expect(read).toHaveBeenCalledTimes(2)
})

it("cannot approve a preview that is out of date", async () => {
  answers([{ ...REVIEW, state: "out_of_date", approve_with: null }])
  render(page())
  expect((await card()).textContent).toContain("it can no longer be approved")
  expect(screen.queryByRole("button", { name: /Approve/ })).toBeNull()
  expect(screen.getByRole("button", { name: "Dismiss" })).toBeTruthy()
})

it("offers a retry when it cannot be read, and shows nothing when nothing waits", async () => {
  const read = vi.spyOn(registryApi, "scopeReview").mockRejectedValueOnce(new Error("offline"))
  read.mockResolvedValue({ items: [] })
  const { container } = render(page())
  fireEvent.click(await screen.findByRole("button", { name: "Retry" }))
  await waitFor(() => expect(container.innerHTML).toBe(""))
})

it("drops one account's preview and typed text when another signs in", async () => {
  answers([REVIEW], [])
  const { rerender } = render(page())
  fireEvent.change(await screen.findByRole("textbox"), { target: { value: TEXT } })
  reader.id = 2
  rerender(page())
  expect(screen.queryByText("Likes tea 1")).toBeNull()
  await waitFor(() => expect(registryApi.scopeReview).toHaveBeenCalledTimes(2))
  expect(screen.queryByRole("region")).toBeNull()
})
