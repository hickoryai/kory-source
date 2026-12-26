import { cleanup, render, screen } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { afterEach, describe, expect, it, vi } from "vitest"

import { api } from "@/lib/api"

import { PackagesPage } from "./packages"
import { VulnerabilitiesPage } from "./vulnerabilities"

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

const hit = {
  platform: "github", owner: "example", repo: "app", name: "lodash",
  kind: "npm", version: "4.17.20", file_path: "package.json", is_dev: false,
}

describe("Packages", () => {
  it("shows the true totals when the list is cut", async () => {
    vi.spyOn(api, "searchPackages").mockResolvedValue({ hits: [hit], total: 1234, repositories: 7 })
    render(<MemoryRouter><PackagesPage /></MemoryRouter>)
    expect(await screen.findByText("1,234 matches in 7 repos")).toBeTruthy()
    expect(screen.getByText("showing 1 of 1,234")).toBeTruthy()
  })

  it("does not say the list is cut when it is whole", async () => {
    vi.spyOn(api, "searchPackages").mockResolvedValue({ hits: [hit], total: 1, repositories: 1 })
    render(<MemoryRouter><PackagesPage /></MemoryRouter>)
    expect(await screen.findByText("1 match in 1 repo")).toBeTruthy()
    expect(screen.queryByText(/showing/)).toBeNull()
  })
})

describe("Vulnerabilities", () => {
  it("shows a failed read as an error, not as zero", async () => {
    vi.spyOn(api, "listOrgVulnerabilities").mockRejectedValue(new Error("Database unavailable"))
    render(<MemoryRouter><VulnerabilitiesPage /></MemoryRouter>)
    expect((await screen.findByRole("alert")).textContent).toContain("Database unavailable")
    expect(screen.queryByText("No known vulnerabilities")).toBeNull()
    expect(screen.queryByText(/0 open/)).toBeNull()
  })
})
