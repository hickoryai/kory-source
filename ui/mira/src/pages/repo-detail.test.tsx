import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { MemoryRouter, Route, Routes } from "react-router"
import { afterEach, expect, it, vi } from "vitest"

import { api, type ReviewContextModel } from "@/lib/api"

import { RepoDetailPage } from "./repo-detail"

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

const entry: ReviewContextModel = {
  id: 1,
  title: "Architecture",
  content: "Services talk over HTTP.",
  created_at: 0,
  updated_at: 0,
}

it("adds, edits and deletes review context on the linked platform", async () => {
  vi.spyOn(api, "getRepo").mockResolvedValue({
    platform: "gitlab",
    owner: "acme",
    repo: "api",
    status: "ready",
    file_count: 1,
    lines_count: 1,
    last_indexed: null,
    files: [],
  } as never)
  vi.spyOn(api, "getPackages").mockResolvedValue([])
  vi.spyOn(api, "getRepoVulnerabilities").mockResolvedValue([] as never)
  vi.spyOn(api, "getBlastRadius").mockResolvedValue([] as never)
  let rows: ReviewContextModel[] = []
  const list = vi.spyOn(api, "listContext").mockImplementation(async () => rows)
  const create = vi.spyOn(api, "createContext").mockImplementation(async () => (rows = [entry])[0])
  const update = vi
    .spyOn(api, "updateContext")
    .mockImplementation(async () => (rows = [{ ...entry, title: "Design" }])[0])
  const remove = vi.spyOn(api, "deleteContext").mockImplementation(async () => {
    rows = []
    return undefined as never
  })
  render(
    <MemoryRouter initialEntries={["/repos/acme/api?platform=gitlab"]}>
      <Routes>
        <Route path="/repos/*" element={<RepoDetailPage />} />
      </Routes>
    </MemoryRouter>,
  )

  const tab = await screen.findByRole("tab", { name: /context/i })
  fireEvent.mouseDown(tab, { button: 0 })
  const add = await screen.findByRole("button", { name: "Add" })
  await waitFor(() => expect(add).toHaveProperty("disabled", false))
  expect(list).toHaveBeenCalledExactlyOnceWith("acme", "api", "gitlab")
  fireEvent.click(add)
  fireEvent.change(screen.getByPlaceholderText(/^Title/), { target: { value: entry.title } })
  fireEvent.click(screen.getByRole("button", { name: "Save" }))
  await screen.findByText(entry.title)
  expect(create).toHaveBeenCalledWith("acme", "api", entry.title, "", "gitlab")

  fireEvent.click(screen.getByRole("button", { name: `Edit ${entry.title}` }))
  fireEvent.click(screen.getByRole("button", { name: "Save" }))
  await screen.findByText("Design")
  expect(update).toHaveBeenCalledWith("acme", "api", 1, entry.title, entry.content, "gitlab")

  fireEvent.click(screen.getByRole("button", { name: "Delete Design" }))
  await waitFor(() => expect(screen.queryByText("Design")).toBeNull())
  expect(remove).toHaveBeenCalledWith("acme", "api", 1, "gitlab")
})
