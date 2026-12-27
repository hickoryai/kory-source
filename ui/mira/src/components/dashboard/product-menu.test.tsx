import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { afterEach, describe, expect, it } from "vitest"

import { ProductMenu } from "./product-menu"

afterEach(cleanup)

describe("ProductMenu", () => {
  it("is a plain mark and name, with no control, when no address is set", () => {
    render(<ProductMenu otherUrl={null} version="1.2.3" />)
    expect(screen.getByTestId("product-mark").textContent).toContain("kory_source")
    expect(screen.getByText("v1.2.3")).toBeTruthy()
    expect(screen.queryByRole("button")).toBeNull()
  })

  it("lists both products with the current one checked when an address is set", async () => {
    render(<ProductMenu otherUrl="https://code.example.test/" />)
    const trigger = screen.getByRole("button", { name: /kory_source/i })
    expect(trigger.textContent).toContain("Switch product")
    fireEvent.pointerDown(trigger, { button: 0, ctrlKey: false })
    fireEvent.click(trigger)
    const other = await screen.findByRole("menuitem", { name: "kory_code" })
    expect(other.getAttribute("href")).toBe("https://code.example.test/")
    const current = screen.getByRole("menuitem", { name: "kory_source" })
    expect(current.querySelector("svg")).toBeTruthy()
    expect(current.getAttribute("aria-current")).toBe("true")
    expect(other.getAttribute("aria-current")).toBeNull()
  })
})
