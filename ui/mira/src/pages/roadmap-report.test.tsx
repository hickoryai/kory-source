// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { afterEach, describe, expect, it } from "vitest"

import { levelText, usedBy } from "./roadmap-model"
import { UseReport, ValueReport } from "./roadmap-report"

afterEach(cleanup)

const type = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } })
const message = () => screen.getByRole("dialog").textContent ?? ""

describe("entering a number by hand", () => {
  it("prepares the chat message for a measured value", () => {
    render(<ValueReport roadmap="library" initiative="desk" unit="%" asOf="2031-04-20" />)
    fireEvent.click(screen.getByRole("button", { name: "Record a value" }))
    type("Value", "40")
    type("Time", "09:00")
    type("Source", "Door tally")
    fireEvent.click(screen.getByRole("button", { name: "Prepare message" }))
    expect(message()).toContain('record_roadmap_value')
    expect(message()).toContain('roadmap "library", initiative "desk"')
    expect(message()).toContain("Value: 40 (unit %)")
    expect(message()).toContain("Measured at: 2031-04-20 09:00")
    expect(message()).toMatch(/Batch: \S+/)
  })

  it("sends the week's Monday, and drops the message when the form changes", () => {
    render(<UseReport roadmap="library" item="cp-cards" brands={["North", "South"]} asOf="2031-04-20" />)
    fireEvent.click(screen.getByRole("button", { name: "Record use" }))
    type("Brand", "South")
    type("Uses", "4")
    type("Source", "Desk log")
    fireEvent.click(screen.getByRole("button", { name: "Prepare message" }))
    expect(message()).toContain("Brand: South")
    expect(message()).toContain("Week (its Monday): 2031-04-14")
    type("Uses", "5")
    expect(screen.queryByRole("dialog")).toBeNull()
  })
})

describe("proof words", () => {
  it("names the level and who uses an item", () => {
    expect(levelText({ level: "Every week", brands_needed: 2, uses_needed: 1 })).toBe("Every week · 2 brands, 1 use each in a week")
    expect(levelText({ level: "" })).toBe("")
    expect(usedBy({ brands_used: ["North"], brands_total: 3 })).toBe("1 of 3 brands")
    expect(usedBy({ brands_used: ["North", "South"], brands_total: null })).toBe("2 brands")
    expect(usedBy({ brands_used: [], records: [] })).toBe("Nobody yet")
  })
})
