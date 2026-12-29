// @vitest-environment node
/// <reference types="node" />
import { readdirSync, readFileSync } from "node:fs"

import { describe, expect, it } from "vitest"

// Vitest empties CSS imports, so the files are read from disk.
const src = new URL("./", import.meta.url)
const read = (file: string) => readFileSync(new URL(file, src), "utf8")
const css = read("index.css")

const block = (selector: string) => {
  const start = css.indexOf(`\n${selector} {`)
  return css.slice(start, css.indexOf("\n}", start))
}

describe("attention amber", () => {
  it("has a bright fill, a middle line and a deep text step in light", () => {
    const light = block(":root")
    expect(light).toContain("--attention: #f0a000;")
    expect(light).toContain("--attention-line: #c27400;")
    expect(light).toContain("--attention-text: #a34700;")
  })

  it("keeps one amber in dark", () => {
    const dark = block(".dark")
    for (const step of ["attention", "attention-line", "attention-text", "raci-a", "tone-agent"])
      expect(dark).toContain(`--${step}: #ffc670;`)
  })

  it("leaves none of the old browns in the source", () => {
    const files = readdirSync(src, { recursive: true })
      .map(String)
      .filter((file) => /\.(tsx?|css)$/.test(file) && !file.includes(".test."))
    expect(files.length).toBeGreaterThan(50)
    const brown = /#(8a5000|96590a|844d05|a86508|a14e0c)\b/i
    expect(files.filter((file) => brown.test(read(file)))).toEqual([])
  })
})
