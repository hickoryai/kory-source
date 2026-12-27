import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { afterEach, expect, it, vi } from "vitest"

import { api, type RepoListItem, type RuleModel } from "@/lib/api"

import { RulesPage } from "./rules"

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

const rule: RuleModel = {
  id: 1,
  title: "Keep functions small",
  content: "Split long functions.",
  enabled: true,
  created_at: 0,
  updated_at: 0,
}

it("adds a global rule from the dashboard", async () => {
  vi.spyOn(api, "listGlobalRules").mockResolvedValue([])
  vi.spyOn(api, "listRepos").mockResolvedValue([])
  const create = vi.spyOn(api, "createGlobalRule").mockResolvedValue(rule)
  render(<RulesPage />, { wrapper: MemoryRouter })

  fireEvent.click(screen.getAllByRole("button", { name: "Add" })[0])
  fireEvent.change(screen.getByPlaceholderText(/Rule title/), {
    target: { value: rule.title },
  })
  fireEvent.change(screen.getByPlaceholderText(/Rule description/), {
    target: { value: rule.content },
  })
  fireEvent.click(screen.getByRole("button", { name: "Save" }))

  await waitFor(() => expect(create).toHaveBeenCalledWith(rule.title, rule.content))
  expect(await screen.findByText(rule.title)).toBeTruthy()
})

const repos = [
  { platform: "github", owner: "acme", repo: "api" },
  { platform: "gitlab", owner: "acme", repo: "api" },
] as RepoListItem[]

it("opens a linked repository and keeps a late save out of the next one", async () => {
  vi.stubGlobal("PointerEvent", MouseEvent)
  Element.prototype.scrollIntoView = vi.fn()
  Element.prototype.hasPointerCapture = vi.fn(() => false)
  vi.spyOn(api, "listGlobalRules").mockResolvedValue([])
  vi.spyOn(api, "listRepos").mockResolvedValue(repos)
  const other = { ...rule, id: 2, title: "Other host's rule" }
  const list = vi
    .spyOn(api, "listRepoRules")
    .mockImplementation(async (_o, _r, platform) => (platform === "gitlab" ? [other] : []))
  let finish: (saved: RuleModel) => void = () => {}
  const create = vi
    .spyOn(api, "createRepoRule")
    .mockReturnValue(new Promise((resolve) => (finish = resolve)))
  render(
    <MemoryRouter initialEntries={["/rules?repo=acme/api&platform=github"]}>
      <RulesPage />
    </MemoryRouter>,
  )

  await screen.findByText("No rules for this repo yet.")
  expect(list).toHaveBeenLastCalledWith("acme", "api", "github")
  fireEvent.click(screen.getAllByRole("button", { name: "Add" })[1])
  fireEvent.change(screen.getByPlaceholderText(/Rule title/), {
    target: { value: rule.title },
  })
  fireEvent.click(screen.getByRole("button", { name: "Save" }))
  await waitFor(() => expect(create).toHaveBeenCalled())

  fireEvent.keyDown(screen.getByRole("combobox"), { key: "Enter" })
  fireEvent.keyDown(await screen.findByRole("option", { name: "acme/api (gitlab)" }), {
    key: "Enter",
  })
  await screen.findByText(other.title)
  await act(async () => finish(rule))

  expect(screen.queryByText(rule.title)).toBeNull()
  expect(screen.getByText(other.title)).toBeTruthy()
})
