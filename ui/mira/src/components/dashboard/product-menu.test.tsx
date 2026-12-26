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
    // The tick closes the current row; the other row has none.
    const tick = screen.getByTestId("product-tick")
    expect(current.lastElementChild).toBe(tick)
    expect(other.textContent).toBe("kory_code")
    expect(current.getAttribute("aria-current")).toBe("page")
    // Same order as Kory Code's menu.
    expect(screen.getAllByRole("menuitem")).toEqual([other, current])
    expect(other.getAttribute("aria-current")).toBeNull()
  })
})
