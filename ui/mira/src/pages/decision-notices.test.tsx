import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { afterEach, expect, it, vi } from "vitest"

import { registryApi, type DecisionNotice } from "@/lib/api/registry"

import { DecisionNotices } from "./decision-notices"

const reader = vi.hoisted(() => ({ id: 1 }))
vi.mock("@/lib/auth", () => ({ useAuth: () => ({ user: { id: reader.id } }) }))

afterEach(() => {
  cleanup()
  reader.id = 1
  vi.restoreAllMocks()
})

const NOTICE: DecisionNotice = {
  new_id: "dec_2",
  new_title: "Bake without the oven check",
  old_id: "dec_1",
  old_title: "Nobody bakes in an outage",
  relation: "narrows",
  by: "sam@example.com",
  created_at: 1,
}

const show = () =>
  render(
    <MemoryRouter>
      <DecisionNotices />
    </MemoryRouter>,
  )

it("names both decisions and the person, and goes away once dismissed", async () => {
  vi.spyOn(registryApi, "notices").mockResolvedValue({ items: [NOTICE] })
  const dismiss = vi.spyOn(registryApi, "dismissNotice").mockResolvedValue({ ok: true })
  show()
  const card = await screen.findByRole("region", { name: "Changes to your decisions" })
  expect(card.textContent).toContain(
    "sam@example.com narrowed Nobody bakes in an outage with Bake without the oven check.",
  )
  fireEvent.click(screen.getByRole("button", { name: /Dismiss/ }))
  await waitFor(() => expect(screen.queryByRole("region")).toBeNull())
  expect(dismiss).toHaveBeenCalledWith(NOTICE)
})

it("keeps a notice that could not be dismissed", async () => {
  vi.spyOn(registryApi, "notices").mockResolvedValue({ items: [NOTICE] })
  vi.spyOn(registryApi, "dismissNotice").mockRejectedValue(new Error("offline"))
  show()
  fireEvent.click(await screen.findByRole("button", { name: /Dismiss/ }))
  await screen.findByText("Could not dismiss it. Try again.")
  expect(screen.getByText("Nobody bakes in an outage")).toBeTruthy()
})

it("shows nothing when there is no notice", async () => {
  const read = vi.spyOn(registryApi, "notices").mockResolvedValue({ items: [] })
  const { container } = show()
  await waitFor(() => expect(read).toHaveBeenCalled())
  expect(container.innerHTML).toBe("")
})

it("shows another account its own notice of a change the first one dismissed", async () => {
  vi.spyOn(registryApi, "notices").mockResolvedValue({ items: [NOTICE] })
  vi.spyOn(registryApi, "dismissNotice").mockResolvedValue({ ok: true })
  const page = () => (
    <MemoryRouter>
      <DecisionNotices />
    </MemoryRouter>
  )
  const { rerender } = render(page())
  fireEvent.click(await screen.findByRole("button", { name: /Dismiss/ }))
  await waitFor(() => expect(screen.queryByRole("region")).toBeNull())
  reader.id = 2
  rerender(page())
  expect(await screen.findByRole("region")).toBeTruthy()
})
