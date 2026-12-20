import { cleanup, render, screen, within } from "@testing-library/react"
import { MemoryRouter, Route, Routes } from "react-router"
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest"

import { TooltipProvider } from "@/components/ui/tooltip"

import { DashboardLayout } from "./layout"
import { isDetailPath, navGroups } from "./nav"

let isAdmin = true
vi.mock("@/lib/auth", () => ({
  useAuth: () => ({
    user: { username: "member", is_admin: isAdmin },
    logout: vi.fn(),
  }),
}))
vi.mock("@/components/theme-provider", () => ({
  useTheme: () => ({
    theme: "light",
    resolvedTheme: "light",
    setTheme: vi.fn(),
  }),
}))
vi.mock("@/lib/api", () => ({
  api: { getWebhook: vi.fn().mockResolvedValue(null) },
}))

beforeAll(() => {
  window.matchMedia = ((q: string) => ({
    matches: false,
    media: q,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
    onchange: null,
    dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia
  globalThis.fetch = vi.fn().mockResolvedValue({ ok: false }) as never
})

afterEach(() => {
  cleanup()
  isAdmin = true
})

function renderAt(path: string) {
  return render(
    <TooltipProvider>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route element={<DashboardLayout />}>
            <Route path="*" element={<h1>Page heading</h1>} />
          </Route>
        </Routes>
      </MemoryRouter>
    </TooltipProvider>
  )
}

describe("dashboard menu", () => {
  it("lists every page once under its group", () => {
    renderAt("/")
    const labels = navGroups.flatMap((g) => g.items.map((i) => i.label))
    expect(new Set(labels).size).toBe(labels.length)
    for (const group of navGroups) {
      expect(screen.getAllByText(group.label).length).toBeGreaterThan(0)
    }
    for (const label of labels) {
      expect(screen.getAllByText(label).length).toBeGreaterThan(0)
    }
    expect(screen.queryByText("Learnings")).toBeNull()
  })

  it("hides admin-only pages from members", () => {
    isAdmin = false
    renderAt("/")
    expect(screen.queryByText("Reviewers")).toBeNull()
    expect(screen.queryByText("Users")).toBeNull()
    expect(screen.getAllByText("Registry").length).toBeGreaterThan(0)
  })
})

describe("breadcrumb without a top bar", () => {
  const crumb = () =>
    screen.queryAllByRole("navigation", { name: /breadcrumb/i })

  it("keeps a back link on a work ticket page", () => {
    renderAt("/work/ABC-1")
    expect(crumb()).toHaveLength(1)
    const link = within(crumb()[0]!).getByRole("link", { name: "Work" })
    expect(link.getAttribute("href")).toBe("/work")
  })

  it.each(["/decisions/x", "/agents/x", "/users/new", "/settings/models"])(
    "shows one breadcrumb on %s",
    (path) => {
      renderAt(path)
      expect(crumb()).toHaveLength(1)
    }
  )

  it.each(["/work", "/decisions", "/agents"])(
    "shows no breadcrumb on top-level %s",
    (path) => {
      renderAt(path)
      expect(crumb()).toHaveLength(0)
    }
  )

  it("recognizes detail paths", () => {
    expect(isDetailPath("/repos/org/repo")).toBe(true)
    expect(isDetailPath("/repos")).toBe(false)
    expect(isDetailPath("/learnings")).toBe(true)
    expect(isDetailPath("/")).toBe(false)
  })
})
