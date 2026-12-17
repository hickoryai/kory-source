// The real mermaid, not a mock: a diagram's own config must not lower the
// "strict" security level the Work page draws with before its SVG reaches innerHTML.
//
// jsdom has no SVG layout, so mermaid cannot finish drawing here and the block
// falls back to its source. What this checks is the security level mermaid
// holds while it draws through the page's own path; with the page set to
// "loose" these tests fail. The drawn SVG itself was checked in a browser.
import { cleanup, render, waitFor } from "@testing-library/react"
import mermaid from "mermaid"
import { afterEach, describe, expect, it, vi } from "vitest"

import { Markdown } from "./markdown"

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

const attack = [
  "flowchart TD",
  '  A["<img src=x onerror=alert(1)>"] --> B',
  '  click A "javascript:alert(1)"',
  "  click B callMe",
].join("\n")

const byDirective = `%%{init: {"securityLevel": "loose", "secure": [], "startOnLoad": true}}%%\n${attack}`
const byFrontmatter = `---\nconfig:\n  securityLevel: loose\n  secure: []\n---\n${attack}`

describe.each([
  ["an init directive", byDirective],
  ["frontmatter config", byFrontmatter],
])("a mermaid diagram that asks for securityLevel loose by %s", (_how, source) => {
  it("is drawn at strict, and its source is never markup", async () => {
    const levels: unknown[] = []
    const real = mermaid.render.bind(mermaid)
    vi.spyOn(mermaid, "render").mockImplementation(async (id, text, container) => {
      expect(text).toBe(source) // the diagram's own config reaches mermaid unchanged
      try {
        return await Promise.race([
          real(id, text, container),
          new Promise<never>((_, fail) => setTimeout(() => fail(new Error("no SVG layout")), 2_000)),
        ])
      } finally {
        levels.push(mermaid.mermaidAPI.getConfig().securityLevel)
      }
    })
    const { container } = render(<Markdown text={"```mermaid\n" + source + "\n```"} />)
    await waitFor(() => expect(container.querySelector('[data-mermaid="drawing"]')).toBeNull(), {
      timeout: 5_000,
    })
    expect(levels).toEqual(["strict"])
    expect(mermaid.mermaidAPI.getConfig().secure).toContain("securityLevel")
    expect(container.querySelector("img, script, a[href^='javascript']")).toBeNull()
  })
})
