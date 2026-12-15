import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { afterEach, describe, expect, it, vi } from "vitest"

import { WorkEditConflict, registryApi, type RegistryObject, type WorkItem } from "@/lib/api/registry"

import { Relations, WorkEditor } from "./work"

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

function ticket(fields: Partial<WorkItem>): WorkItem {
  return {
    id: "eng-2",
    kind: "work",
    ticket: "ENG-2",
    title: "Child ticket",
    status_group: "progress",
    status_label: "In Progress",
    priority: 2,
    decision_counts: { by_person: 1, by_agent: 0 },
    blocked: false,
    owner: "",
    ...fields,
  } as WorkItem
}

describe("Relations", () => {
  it("shows each related ticket as a Work list row under its relation kind", () => {
    const doc = { id: "doc_1", kind: "document", title: "Spec", ticket: "", source_url: "" } as RegistryObject
    const { container } = render(
      <MemoryRouter>
        <Relations
          groups={[
            { kind: "Parent", items: [] },
            { kind: "Children", items: [ticket({})] },
            { kind: "Blocked by", items: [ticket({ id: "eng-3", ticket: "ENG-3", status_group: "done", status_label: "Done" })] },
            { kind: "Documents", items: [doc] },
          ]}
          onOpen={() => {}}
        />
      </MemoryRouter>,
    )
    const children = container.querySelector('[data-relation-kind="Children"]')!
    expect(children.textContent).toContain("Children")
    const row = children.querySelector('a[data-work-row="eng-2"]')!
    expect(row.getAttribute("href")).toBe("/work/eng-2")
    expect(row.querySelector('[role="img"][aria-label="In Progress"] svg')).toBeTruthy()
    expect(row.textContent).toContain("ENG-2")
    expect(row.textContent).toContain("1 decision")
    const blocked = container.querySelector('[data-relation-kind="Blocked by"]')!
    expect(blocked.querySelector('[aria-label="Done"]')).toBeTruthy()
    expect(container.querySelector('[data-relation-kind="Parent"]')).toBeNull()
    expect(container.querySelector('[data-relation-kind="Documents"]')!.textContent).toContain("Spec")
  })

  it("says so when there is nothing related", () => {
    render(<Relations groups={[{ kind: "Parent", items: [] }]} onOpen={() => {}} />)
    expect(screen.getByText("No parent, blockers or related work.")).toBeTruthy()
  })
})

describe("WorkEditor", () => {
  const props = { workKey: "eng-1", title: "Title", text: "Old", isLinear: true, onCancel: () => {} }

  it("saves the raw markdown against the text it loaded", async () => {
    const save = vi.spyOn(registryApi, "editWorkText").mockResolvedValue({ work: ticket({}) })
    const onSaved = vi.fn()
    render(<WorkEditor {...props} onSaved={onSaved} />)
    fireEvent.change(screen.getByLabelText("Description (markdown)"), { target: { value: "# New" } })
    fireEvent.click(screen.getByRole("button", { name: "Save" }))
    await waitFor(() => expect(onSaved).toHaveBeenCalled())
    expect(save).toHaveBeenCalledWith("eng-1", { title: "Title", text: "# New", base_title: "Title", base_text: "Old" })
  })

  it("keeps the text and shows the error when Linear refuses", async () => {
    vi.spyOn(registryApi, "editWorkText").mockRejectedValue(new Error("Linear refused the edit: Forbidden"))
    const onSaved = vi.fn()
    render(<WorkEditor {...props} onSaved={onSaved} />)
    fireEvent.change(screen.getByLabelText("Description (markdown)"), { target: { value: "Mine" } })
    fireEvent.click(screen.getByRole("button", { name: "Save" }))
    expect(await screen.findByText("Linear refused the edit: Forbidden")).toBeTruthy()
    expect((screen.getByLabelText("Description (markdown)") as HTMLTextAreaElement).value).toBe("Mine")
    expect(onSaved).not.toHaveBeenCalled()
  })

  it("shows both versions when the text changed, and retries over the new text", async () => {
    const save = vi
      .spyOn(registryApi, "editWorkText")
      .mockRejectedValueOnce(new WorkEditConflict("changed", { title: "Title", text: "Theirs" }))
      .mockResolvedValueOnce({ work: ticket({}) })
    const onSaved = vi.fn()
    render(<WorkEditor {...props} onSaved={onSaved} />)
    fireEvent.change(screen.getByLabelText("Description (markdown)"), { target: { value: "Mine" } })
    fireEvent.click(screen.getByRole("button", { name: "Save" }))
    expect(await screen.findByText(/changed in Linear since you opened the editor/)).toBeTruthy()
    expect(screen.getByText("Theirs")).toBeTruthy()
    fireEvent.click(screen.getByRole("button", { name: "Save mine over it" }))
    await waitFor(() => expect(onSaved).toHaveBeenCalled())
    expect(save).toHaveBeenLastCalledWith("eng-1", { title: "Title", text: "Mine", base_title: "Title", base_text: "Theirs" })
  })
})
