import { render, screen } from "@testing-library/react"
import { describe, expect, it } from "vitest"

import { navGroups } from "@/components/dashboard/nav"
import { RoadmapPage } from "./roadmap"

describe("Roadmap", () => {
  it("is the first entry of the Plan group, above the Map", () => {
    const plan = navGroups.find((g) => g.label === "Plan")
    expect(plan?.items.slice(0, 2).map((i) => i.label)).toEqual(["Roadmap", "Map"])
  })

  it("shows a plain empty state", () => {
    render(<RoadmapPage />)
    expect(screen.getByRole("heading", { name: "Roadmap" })).toBeTruthy()
  })
})
