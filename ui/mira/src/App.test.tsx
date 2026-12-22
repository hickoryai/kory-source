import { cleanup, render, screen } from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"
import App from "./App"
import { api } from "@/lib/api"

vi.mock("@/lib/auth", () => {
  const user = { is_admin: true }
  return { useAuth: () => ({ user, loading: false }) }
})
vi.mock("@/components/dashboard/layout", () => ({
  DashboardLayout: () => null,
}))
vi.mock("@/components/dashboard/setup-modal", () => ({
  SetupModal: ({ open }: { open: boolean }) =>
    open ? "Pending install" : null,
}))
vi.mock("@/components/dashboard/uninstall-modal", () => ({
  UninstallModal: () => "Pending uninstall",
}))
vi.mock("@/pages/agents", () => ({
  PendingStartsProvider: () => null,
  AgentsPage: () => null,
}))
vi.mock("@/components/ui/sonner", () => ({ Toaster: () => null }))

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

it("checks stored prompts on repeated admin visits without syncing GitHub", async () => {
  vi.stubGlobal(
    "EventSource",
    class {
      addEventListener() {}
      close() {}
    }
  )
  const sync = vi
    .spyOn(api, "syncRepos")
    .mockResolvedValue({ synced: 0, removed: 0 })
  vi.spyOn(api, "getSetupStatus").mockResolvedValue({
    setup_complete: true,
    repo_count: 1,
  })
  vi.spyOn(api, "listRepos").mockResolvedValue([
    {
      owner: "example",
      repo: "code",
      platform: "github",
      enabled: true,
      status: "pending",
      index_mode: "full",
      file_count: 0,
      file_count_estimate: 0,
      installation_id: 1,
      error: "",
      last_indexed: null,
    },
  ])
  vi.spyOn(api, "listPendingUninstalls")
    .mockResolvedValueOnce([])
    .mockResolvedValue([{ installation_id: 1, owner: "example" }])
  for (const [index, page] of ["/work", "/decisions", "/work"].entries()) {
    window.history.replaceState(null, "", page)
    const view = render(<App />)
    await screen.findByText(
      index === 0 ? "Pending install" : "Pending uninstall"
    )
    view.unmount()
  }
  expect(sync).not.toHaveBeenCalled()
  expect(api.listPendingUninstalls).toHaveBeenCalledTimes(3)
})
