import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"

import { api, type RuleModel } from "@/lib/api"

import { RulesPage } from "./rules"

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

const rule: RuleModel = {
  id: 1,
  title: "Keep functions small",
  content: "Split long functions.",
  enabled: true,
  created_at: 0,
  updated_at: 0,
}

it("adds a global rule from the dashboard", async () => {
  vi.spyOn(api, "listGlobalRules").mockResolvedValue([])
  vi.spyOn(api, "listRepos").mockResolvedValue([])
  const create = vi.spyOn(api, "createGlobalRule").mockResolvedValue(rule)
  render(<RulesPage />)

  fireEvent.click(screen.getAllByRole("button", { name: "Add" })[0])
  fireEvent.change(screen.getByPlaceholderText(/Rule title/), {
    target: { value: rule.title },
  })
  fireEvent.change(screen.getByPlaceholderText(/Rule description/), {
    target: { value: rule.content },
  })
  fireEvent.click(screen.getByRole("button", { name: "Save" }))

  await waitFor(() => expect(create).toHaveBeenCalledWith(rule.title, rule.content))
  expect(await screen.findByText(rule.title)).toBeTruthy()
})
