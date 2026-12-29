import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { afterEach, beforeEach, expect, it, vi } from "vitest"

import { registryApi, type AnchorGroup } from "@/lib/api/registry"

import { RegistryPage } from "./registry"

vi.mock("@/lib/auth", () => ({ useAuth: () => ({ user: null }) }))

const group = (n: number): AnchorGroup => ({
  repo_platform: "github", repo: "example/widget", path: `src/${n}.py`, qualified_name: "run",
  symbol_kind: "function", anchor_id: "", resolution_status: "",
  objects: [{ id: `dec_${n}`, title: `Choice ${n}`, status: "recorded", kind: "decision" }],
})

beforeEach(() => {
  vi.spyOn(registryApi, "queue").mockResolvedValue([])
  vi.spyOn(registryApi, "concepts").mockResolvedValue([])
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

const openTab = () => fireEvent.mouseDown(screen.getByRole("tab", { name: "Anchors" }), { button: 0 })

it("reads anchors only once their tab is open, a page at a time", async () => {
  const anchors = vi
    .spyOn(registryApi, "anchors")
    .mockImplementation(async (_limit, offset) => ({ items: [group(offset)], total: 250 }))
  render(<RegistryPage />)
  await screen.findByText("No open conflicts.")
  expect(anchors).not.toHaveBeenCalled()

  openTab()
  expect(await screen.findByText(/Choice 0/)).toBeTruthy()
  expect(screen.getByText("1–100 of 250 records")).toBeTruthy()
  expect(anchors.mock.calls).toEqual([[100, 0]])

  fireEvent.click(screen.getByRole("button", { name: "Next" }))
  expect(await screen.findByText(/Choice 100/)).toBeTruthy()
  fireEvent.click(screen.getByRole("button", { name: "Next" }))
  expect(await screen.findByText("201–250 of 250 records")).toBeTruthy()
  expect(screen.getByRole("button", { name: "Next" }).hasAttribute("disabled")).toBe(true)
})

it("shows a failed first read as an error, and Retry reads it again", async () => {
  const anchors = vi
    .spyOn(registryApi, "anchors")
    .mockResolvedValue({ items: [group(0)], total: 1 })
    .mockRejectedValueOnce(new Error("Database unavailable"))
  render(<RegistryPage />)
  openTab()
  expect(await screen.findByText("Database unavailable")).toBeTruthy()
  expect(screen.queryByText("No anchors yet.")).toBeNull()

  fireEvent.click(screen.getByRole("button", { name: "Retry" }))
  expect(await screen.findByText(/Choice 0/)).toBeTruthy()
  expect(screen.queryByText("Database unavailable")).toBeNull()
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull()
  expect(anchors.mock.calls).toEqual([[100, 0], [100, 0]])
})

it("asks for no earlier page once the tab is closed", async () => {
  let answer: (page: { items: AnchorGroup[]; total: number }) => void = () => {}
  const anchors = vi
    .spyOn(registryApi, "anchors")
    .mockResolvedValueOnce({ items: [group(0)], total: 101 })
    .mockReturnValueOnce(new Promise((resolve) => (answer = resolve)))
  render(<RegistryPage />)
  openTab()
  await screen.findByText("1–100 of 101 records")
  fireEvent.click(screen.getByRole("button", { name: "Next" }))
  fireEvent.mouseDown(screen.getByRole("tab", { name: "Concepts" }), { button: 0 })
  await vi.waitFor(() => expect(screen.queryByText(/Choice 0/)).toBeNull())

  answer({ items: [], total: 100 })
  await new Promise((resolve) => setTimeout(resolve, 0))
  expect(anchors).toHaveBeenCalledTimes(2)
})

it("keeps rows, range and buttons on the page that loaded when the next one fails", async () => {
  const anchors = vi
    .spyOn(registryApi, "anchors")
    .mockImplementation(async (_limit, offset) => ({ items: [group(offset)], total: 250 }))
  render(<RegistryPage />)
  openTab()
  await screen.findByText("1–100 of 250 records")

  anchors.mockRejectedValueOnce(new Error("Database unavailable"))
  fireEvent.click(screen.getByRole("button", { name: "Next" }))
  expect(await screen.findByText("Database unavailable")).toBeTruthy()
  expect(await screen.findByText("1–100 of 250 records")).toBeTruthy()
  expect(screen.getByText(/Choice 0/)).toBeTruthy()
  expect(screen.getByRole("button", { name: "Previous" }).hasAttribute("disabled")).toBe(true)

  fireEvent.click(screen.getByRole("button", { name: "Next" }))
  expect(await screen.findByText("101–200 of 250 records")).toBeTruthy()
  expect(screen.getByText(/Choice 100/)).toBeTruthy()
  expect(screen.queryByText(/Choice 0 *$/)).toBeNull()
  expect(screen.queryByText("Database unavailable")).toBeNull()
  expect(anchors.mock.calls.map(([, offset]) => offset)).toEqual([0, 100, 100])
})

it.each([
  { left: 100, offsets: [0, 100, 0], shown: /Choice 0/ },
  { left: 0, offsets: [0, 100, 0], shown: "No anchors yet." },
])("goes back to the last page when the list shrinks to $left records", async ({ left, offsets, shown }) => {
  let total = 101
  const anchors = vi
    .spyOn(registryApi, "anchors")
    .mockImplementation(async (_limit, offset) => ({ items: offset < total ? [group(offset)] : [], total }))
  render(<RegistryPage />)
  openTab()
  await screen.findByText("1–100 of 101 records")

  total = left
  fireEvent.click(screen.getByRole("button", { name: "Next" }))
  await vi.waitFor(() => expect(anchors.mock.calls.map(([, offset]) => offset)).toEqual(offsets))
  expect(await screen.findByText(shown)).toBeTruthy()
  expect(screen.queryByRole("button", { name: "Next" })).toBeNull()
})

it("says that the first page is loading, also after Retry", async () => {
  let settle: { resolve: (page: { items: AnchorGroup[]; total: number }) => void; reject: (e: Error) => void }
  const anchors = vi
    .spyOn(registryApi, "anchors")
    .mockImplementation(() => new Promise((resolve, reject) => (settle = { resolve, reject })))
  render(<RegistryPage />)
  openTab()
  expect(await screen.findByText("Loading...")).toBeTruthy()

  settle!.reject(new Error("Database unavailable"))
  fireEvent.click(await screen.findByRole("button", { name: "Retry" }))
  expect(await screen.findByText("Loading...")).toBeTruthy()
  await vi.waitFor(() => expect(anchors).toHaveBeenCalledTimes(2))

  settle!.resolve({ items: [group(0)], total: 1 })
  expect(await screen.findByText(/Choice 0/)).toBeTruthy()
  expect(screen.queryByText("Loading...")).toBeNull()
})

it("keeps apart anchors that differ only by platform", async () => {
  const errors = vi.spyOn(console, "error").mockImplementation(() => {})
  const on = (platform: string, n: number): AnchorGroup => ({
    ...group(n), path: "src/same.py", repo_platform: platform,
  })
  vi.spyOn(registryApi, "anchors").mockImplementation(async (_limit, offset) => ({
    items: offset ? [on("gitlab", 2)] : [on("github", 1), on("gitlab", 2)],
    total: 101,
  }))
  render(<RegistryPage />)
  openTab()
  expect(await screen.findByText(/Choice 1/)).toBeTruthy()
  expect(screen.getByText(/Choice 2/)).toBeTruthy()

  fireEvent.click(screen.getByRole("button", { name: "Next" }))
  await screen.findByText("101–101 of 101 records")
  expect(screen.queryByText(/Choice 1/)).toBeNull()
  expect(screen.getByText(/Choice 2/)).toBeTruthy()
  expect(errors).not.toHaveBeenCalled()
})
