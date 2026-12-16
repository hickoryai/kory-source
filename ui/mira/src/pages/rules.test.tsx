import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { afterEach, describe, expect, it, vi } from "vitest"

import { api, type RuleRepositoryDetail, type RuleRepositorySummary } from "@/lib/api"

import { RulesPage } from "./rules"

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

const summary: RuleRepositorySummary = {
  platform: "github",
  owner: "example-org",
  repo: "service",
  revision: "a".repeat(40),
  synced_at: Date.now() / 1000 - 120,
  checked_at: Date.now() / 1000 - 60,
  error: "",
  freshness: { status: "fresh", reason: "Matches the default branch at the last check" },
  state: "preparing",
  cutover_revision: "",
  cutover_at: 0,
  summary: { rule_files: 2, linked_documents: 0, rules: 2, gaps: 1 },
  unmatched: 1,
  inventory_error: "",
}

const blob = (path: string, line: number) =>
  `https://github.com/example-org/service/blob/${"a".repeat(40)}/${path}#L${line}`

const detail: RuleRepositoryDetail = {
  ...summary,
  scopes: [
    {
      scope: "",
      label: "the whole repository",
      sources: [
        {
          path: "AGENTS.md",
          kind: "agents",
          section: "",
          line: 1,
          via: [],
          url: blob("AGENTS.md", 0),
          rules: [
            {
              id: "r1",
              title: "Keep functions small",
              section: "Style",
              line: 3,
              text: "- Keep functions small.",
              url: blob("AGENTS.md", 3),
            },
          ],
        },
      ],
    },
    {
      scope: "api",
      label: "files under api/",
      sources: [
        {
          path: "api/AGENTS.md",
          kind: "agents",
          section: "",
          line: 1,
          via: [],
          url: blob("api/AGENTS.md", 0),
          rules: [
            {
              id: "r2",
              title: "Validate every request body",
              section: "",
              line: 1,
              text: "- Validate every request body.",
              url: blob("api/AGENTS.md", 1),
            },
          ],
        },
      ],
    },
  ],
  links: [],
  gaps: [
    {
      path: "AGENTS.md",
      line: 9,
      target: "docs/missing.md",
      reason: "missing",
      detail: "",
      description:
        "`docs/missing.md` (from AGENTS.md:9) is not a file in the repository at this revision",
      scopes: [""],
      url: blob("AGENTS.md", 9),
    },
  ],
  inventory: {
    parity: false,
    error: "",
    revision: "a".repeat(40),
    matches: [
      {
        kind: "global",
        id: 1,
        title: "No print debugging",
        content: "Never leave print statements.",
        status: "scope_mismatch",
        missing: ["never leave print statements"],
        locations: [
          {
            path: "api/AGENTS.md",
            line: 4,
            section: "",
            scopes: ["api"],
            url: blob("api/AGENTS.md", 4),
          },
        ],
      },
    ],
  },
}

describe("RulesPage", () => {
  it("browses merged Git rules by scope with links to the file and revision, and offers no edits", async () => {
    vi.spyOn(api, "listRuleRepositories").mockResolvedValue([summary])
    vi.spyOn(api, "getRuleRepository").mockResolvedValue(detail)
    const { container } = render(
      <MemoryRouter>
        <RulesPage />
      </MemoryRouter>,
    )
    await waitFor(() => expect(screen.getByText("Keep functions small")).toBeTruthy())

    expect(screen.getByText("Applies to the whole repository")).toBeTruthy()
    expect(screen.getByText("Applies to files under api/")).toBeTruthy()
    expect(screen.getByText("Validate every request body")).toBeTruthy()
    const line = screen.getAllByText("line 3")[0].closest("a")!
    expect(line.getAttribute("href")).toBe(blob("AGENTS.md", 3))
    expect(screen.getAllByText("aaaaaaa").length).toBeGreaterThan(0)
    expect(screen.getAllByText("Up to date").length).toBeGreaterThan(0)

    // Coverage gaps and the dashboard inventory are explicit.
    expect(screen.getByText(/docs\/missing\.md/)).toBeTruthy()
    expect(screen.getByText("Only in a folder")).toBeTruthy()
    expect(screen.getByText(/files under api\//, { selector: "span" })).toBeTruthy()

    // Read-only: no inputs, and no button that writes.
    expect(container.querySelector("input, textarea")).toBeNull()
    const labels = Array.from(container.querySelectorAll("button")).map((b) => b.textContent ?? "")
    for (const word of ["Add", "Save", "Delete", "Edit", "Retire"]) {
      expect(labels.some((l) => l.trim() === word)).toBe(false)
    }

    fireEvent.click(screen.getByText("Keep functions small"))
    expect(screen.getByText("- Keep functions small.")).toBeTruthy()
    expect(api.getRuleRepository).toHaveBeenCalledWith("example-org", "service", "github")
  })

  it("says when a repository's rules are stale", async () => {
    const stale = {
      ...summary,
      freshness: { status: "stale" as const, reason: "No successful check for 3 hours" },
    }
    vi.spyOn(api, "listRuleRepositories").mockResolvedValue([stale])
    vi.spyOn(api, "getRuleRepository").mockResolvedValue({ ...detail, ...stale })
    render(
      <MemoryRouter>
        <RulesPage />
      </MemoryRouter>,
    )
    await waitFor(() => expect(screen.getByText("No successful check for 3 hours")).toBeTruthy())
    expect(screen.getAllByText("Stale").length).toBeGreaterThan(0)
  })
})
