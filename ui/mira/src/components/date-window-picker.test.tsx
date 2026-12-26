import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { afterEach, beforeEach, expect, it, vi } from "vitest"

import { useDateWindow } from "@/lib/date-window"

import { DateWindowPicker } from "./date-window-picker"

const scrollIntoView = Element.prototype.scrollIntoView

beforeEach(() => {
  window.sessionStorage.clear()
  Element.prototype.scrollIntoView = vi.fn()
})

afterEach(() => {
  cleanup()
  Element.prototype.scrollIntoView = scrollIntoView
})

function Page() {
  const { selection, dateWindow, select } = useDateWindow()
  return (
    <>
      <DateWindowPicker selection={selection} dateWindow={dateWindow} onSelect={select} />
      <output>{(dateWindow.end - dateWindow.start) / 3600}</output>
    </>
  )
}

async function choose(name: string) {
  fireEvent.keyDown(screen.getByRole("combobox", { name: "Dates" }), { key: "ArrowDown" })
  fireEvent.click(await screen.findByRole("option", { name }))
}

it("opens on 1 week and keeps a new choice for the next page", async () => {
  const first = render(<Page />)
  expect(screen.getByRole("combobox", { name: "Dates" }).textContent).toBe("1 week")
  await choose("Last 12 hours")
  expect(screen.getByRole("status").textContent).toBe("12")

  first.unmount()
  render(<Page />)
  expect(screen.getByRole("combobox", { name: "Dates" }).textContent).toBe("Last 12 hours")
  expect(screen.getByRole("status").textContent).toBe("12")
})

it("applies custom dates only when they are valid and submitted", async () => {
  render(<Page />)
  await choose("Custom dates")
  const apply = screen.getByRole<HTMLButtonElement>("button", { name: "Apply" })

  fireEvent.change(screen.getByLabelText("Start date"), { target: { value: "2026-01-12" } })
  fireEvent.change(screen.getByLabelText("End date"), { target: { value: "2026-01-10" } })
  expect(screen.getByRole("alert").textContent).toMatch(/must not be after/)
  expect(apply.disabled).toBe(true)

  fireEvent.change(screen.getByLabelText("End date"), { target: { value: "2026-01-13" } })
  expect(screen.queryByRole("alert")).toBeNull()
  expect(screen.getByRole("status").textContent).not.toBe("48")
  fireEvent.click(apply)
  expect(screen.getByRole("status").textContent).toBe("48")
})

it("opens on 1 week when the saved choice is not usable", () => {
  window.sessionStorage.setItem("kory.date-window", '{"preset":"custom","from":"2026-02-31","to":5}')
  render(<Page />)
  expect(screen.getByRole("combobox", { name: "Dates" }).textContent).toBe("1 week")
})
