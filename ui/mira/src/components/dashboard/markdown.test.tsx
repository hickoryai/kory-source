import { cleanup, render, screen, waitFor } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"

import { Markdown } from "./markdown"

const render_ = vi.fn()
vi.mock("mermaid", () => ({
  default: {
    initialize: vi.fn(),
    render: (...args: unknown[]) => render_(...args),
  },
}))

afterEach(() => {
  cleanup()
  render_.mockReset()
})

describe("Markdown", () => {
  it("renders headings, lists, tables and links", () => {
    const { container } = render(
      <Markdown
        text={[
          "# Title",
          "## Part",
          "- one",
          "- two",
          "",
          "1. first",
          "",
          "- [x] done",
          "",
          "| a | b |",
          "|---|---|",
          "| 1 | 2 |",
          "",
          "[site](https://example.com) and **bold** and `code`",
        ].join("\n")}
      />,
    )
    expect(screen.getByRole("heading", { level: 1, name: "Title" })).toBeTruthy()
    expect(screen.getByRole("heading", { level: 2, name: "Part" })).toBeTruthy()
    expect(container.querySelectorAll("ul li").length).toBe(3)
    expect(container.querySelector("ol li")?.textContent).toBe("first")
    expect(container.querySelector('input[type="checkbox"]')).toBeTruthy()
    expect(container.querySelectorAll("table td").length).toBe(2)
    const link = screen.getByRole("link", { name: "site" })
    expect(link.getAttribute("href")).toBe("https://example.com")
    expect(link.getAttribute("target")).toBe("_blank")
    expect(link.getAttribute("rel")).toContain("noopener")
    expect(container.querySelector("strong")?.textContent).toBe("bold")
  })

  it("never renders raw HTML, scripts or javascript: links", () => {
    const { container } = render(
      <Markdown
        text={[
          "<script>window.hacked = true</script>",
          "<img src=x onerror=alert(1)>",
          '<a href="https://example.com" onclick="alert(1)">html link</a>',
          "",
          "[bad](javascript:alert(1)) [data](data:text/html,hi)",
        ].join("\n")}
      />,
    )
    expect(container.querySelector("script")).toBeNull()
    expect(container.querySelector("img")).toBeNull()
    expect(container.querySelector("[onclick]")).toBeNull()
    for (const a of container.querySelectorAll("a")) {
      expect(a.getAttribute("href") ?? "").not.toMatch(/^(javascript|data):/i)
    }
    expect((window as unknown as { hacked?: boolean }).hacked).toBeUndefined()
  })

  it("draws a mermaid block as a diagram", async () => {
    render_.mockResolvedValue({ svg: '<svg data-testid="diagram"><g></g></svg>' })
    const { container } = render(<Markdown text={"```mermaid\ngraph TD\n  A-->B\n```"} />)
    await waitFor(() => expect(container.querySelector('[data-mermaid="drawn"] svg')).toBeTruthy())
    expect(render_).toHaveBeenCalledWith(expect.stringMatching(/^mermaid-/), "graph TD\n  A-->B")
  })

  it("draws several diagrams one at a time, each with its own id", async () => {
    render_.mockImplementation(async (id: string) => ({ svg: `<svg id="${id}"></svg>` }))
    const { container } = render(<Markdown text={"```mermaid\ngraph TD\nA-->B\n```\n\n```mermaid\ngraph TD\nC-->D\n```"} />)
    await waitFor(() => expect(container.querySelectorAll('[data-mermaid="drawn"] svg').length).toBe(2))
    const ids = render_.mock.calls.map((call) => call[0])
    expect(new Set(ids).size).toBe(ids.length)
  })

  it("shows a diagram's source when it cannot be drawn", async () => {
    render_.mockRejectedValue(new Error("Parse error"))
    const { container } = render(<Markdown text={"```mermaid\nnot a diagram\n```"} />)
    await waitFor(() => expect(container.querySelector('[data-mermaid="failed"]')).toBeTruthy())
    expect(screen.getByText(/could not be drawn/)).toBeTruthy()
    expect(container.querySelector("pre code")?.textContent).toBe("not a diagram")
  })

  it("leaves other code blocks as code", () => {
    const { container } = render(<Markdown text={"```python\nprint(1)\n```"} />)
    expect(container.querySelector("pre code")?.textContent).toBe("print(1)\n")
    expect(render_).not.toHaveBeenCalled()
  })
})
