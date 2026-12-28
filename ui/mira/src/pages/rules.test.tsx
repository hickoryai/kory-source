import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { createMemoryRouter, RouterProvider } from "react-router"
import { afterEach, beforeEach, expect, it, vi } from "vitest"

import { toast } from "@/components/ui/sonner"
import { api, type RepoListItem, type RuleModel } from "@/lib/api"

import { RulesPage } from "./rules"

const rule = (id: number, title: string): RuleModel => ({
  id,
  title,
  content: `${title}.`,
  enabled: true,
  created_at: 0,
  updated_at: 0,
})

const repos = [
  { platform: "github", owner: "acme", repo: "api" },
  { platform: "gitlab", owner: "acme", repo: "api" },
] as RepoListItem[]

function deferred<T>() {
  let resolve: (value: T) => void = () => {}
  let reject: (error: Error) => void = () => {}
  const promise = new Promise<T>((yes, no) => {
    resolve = yes
    reject = no
  })
  return { promise, resolve, reject }
}

beforeEach(() => {
  vi.spyOn(api, "listGlobalRules").mockResolvedValue([])
  vi.spyOn(api, "listRepos").mockResolvedValue(repos)
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

function open(url = "/rules") {
  const router = createMemoryRouter([{ path: "/rules", element: <RulesPage /> }], {
    initialEntries: [url],
  })
  render(<RouterProvider router={router} />)
  return router
}

const card = (title: string) =>
  within(screen.getByText(title).closest<HTMLElement>("[data-slot=card]")!)
const add = (title: string) => card(title).getByRole("button", { name: "Add" })

async function draft(title: string, text: string) {
  await waitFor(() => expect(add(title)).toHaveProperty("disabled", false))
  fireEvent.click(add(title))
  fireEvent.change(card(title).getByLabelText("Title"), { target: { value: text } })
}

it("waits for the list, then sends one create for two clicks", async () => {
  const first = deferred<RuleModel[]>()
  vi.mocked(api.listGlobalRules).mockReturnValueOnce(first.promise)
  const saved = deferred<RuleModel>()
  const create = vi.spyOn(api, "createGlobalRule").mockReturnValue(saved.promise)
  open()
  expect(add("Global Rules")).toHaveProperty("disabled", true)
  await act(async () => first.resolve([]))

  await draft("Global Rules", "Small functions")
  const save = screen.getByRole("button", { name: "Save" })
  fireEvent.click(save)
  fireEvent.click(save)
  vi.mocked(api.listGlobalRules).mockResolvedValue([rule(1, "Small functions")])
  await act(async () => saved.resolve(rule(1, "Small functions")))

  expect(create).toHaveBeenCalledExactlyOnceWith("Small functions", "")
  await screen.findByRole("button", { name: "Edit Small functions" })
  expect(screen.queryByLabelText("Title")).toBeNull()
})

it("keeps the draft and the rows when a write fails", async () => {
  vi.mocked(api.listGlobalRules).mockResolvedValue([rule(1, "Small functions")])
  vi.spyOn(api, "createGlobalRule").mockRejectedValue(new Error("save refused"))
  vi.spyOn(api, "toggleGlobalRule").mockRejectedValue(new Error("toggle refused"))
  vi.spyOn(api, "deleteGlobalRule").mockRejectedValue(new Error("delete refused"))
  const error = vi.spyOn(toast, "error")
  const shown = (title: string, description: string) =>
    waitFor(() => expect(error).toHaveBeenLastCalledWith(title, { description }))
  open()
  await draft("Global Rules", "Another")
  fireEvent.click(screen.getByRole("button", { name: "Save" }))
  await shown("Couldn't save", "save refused")
  expect(screen.getByLabelText("Title")).toHaveProperty("value", "Another")
  fireEvent.click(screen.getByRole("button", { name: "Disable Small functions" }))
  await shown("Couldn't change", "toggle refused")
  fireEvent.click(screen.getByRole("button", { name: "Delete Small functions" }))
  await shown("Couldn't delete", "delete refused")
  expect(screen.getByRole("button", { name: "Edit Small functions" })).toBeTruthy()
})

it("retries a failed load", async () => {
  vi.spyOn(api, "listRepoRules")
    .mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValue([rule(1, "Small functions")])
  open("/rules?repo=github:acme/api")
  await screen.findByText(/offline/)
  expect(add("Per-Repo Rules")).toHaveProperty("disabled", true)
  fireEvent.click(screen.getByRole("button", { name: "Retry" }))
  await screen.findByText("Small functions")
  expect(add("Per-Repo Rules")).toHaveProperty("disabled", false)
})

it.each([
  ["/rules?repo=acme/api", "github"],
  ["/rules?repo=acme/api&platform=gitlab", "gitlab"],
  ["/rules?repo=gitlab:acme/api", "gitlab"],
])("opens the repository in %s", async (url, platform) => {
  const list = vi.spyOn(api, "listRepoRules").mockResolvedValue([])
  open(url)
  await screen.findByText("No rules for this repo yet.")
  expect(list).toHaveBeenCalledExactlyOnceWith("acme", "api", platform)
})

it("never carries a draft or a late save to another repository", async () => {
  let github: RuleModel[] = []
  vi.spyOn(api, "listRepoRules").mockImplementation(async (_owner, _repo, platform) =>
    platform === "gitlab" ? [rule(1, "Gitlab rule")] : github,
  )
  const saved = deferred<RuleModel>()
  vi.spyOn(api, "createRepoRule").mockReturnValue(saved.promise)
  const router = open("/rules?repo=github:acme/api")
  await draft("Per-Repo Rules", "Github rule")
  fireEvent.click(screen.getByRole("button", { name: "Save" }))

  await act(() => router.navigate("/rules?repo=gitlab:acme/api"))
  await screen.findByText("Gitlab rule")
  expect(screen.queryByLabelText("Title")).toBeNull()

  await act(() => router.navigate(-1))
  await screen.findByText("No rules for this repo yet.")
  await draft("Per-Repo Rules", "New draft")
  github = [rule(1, "Github rule")]
  await act(async () => saved.resolve(github[0]))

  expect(await screen.findAllByText("Github rule")).toHaveLength(1)
  expect(screen.getByLabelText("Title")).toHaveProperty("value", "New draft")
})

it("puts the picked repository in the URL", async () => {
  vi.stubGlobal("PointerEvent", MouseEvent)
  Element.prototype.scrollIntoView ??= () => {}
  Element.prototype.hasPointerCapture ??= () => false
  vi.spyOn(api, "listRepoRules").mockResolvedValue([])
  const router = open()
  await screen.findByText("Select a repository to manage its rules.")
  fireEvent.keyDown(screen.getByRole("combobox"), { key: "Enter" })
  fireEvent.keyDown(await screen.findByRole("option", { name: "acme/api (gitlab)" }), {
    key: "Enter",
  })
  await screen.findByText("No rules for this repo yet.")
  expect(new URLSearchParams(router.state.location.search).get("repo")).toBe("gitlab:acme/api")
  vi.unstubAllGlobals()
})
