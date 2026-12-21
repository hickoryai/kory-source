import { afterEach, describe, expect, it, vi } from "vitest"

afterEach(() => {
  vi.resetModules()
  delete window.__BASE_PATH__
})

describe("base path", () => {
  it("is empty when the server sets none", async () => {
    const { BASE_PATH, withBase } = await import("./base-path")
    expect(BASE_PATH).toBe("")
    expect(withBase("/login")).toBe("/login")
  })

  it("prefixes paths when the server injects a base path", async () => {
    window.__BASE_PATH__ = "/source"
    const { BASE_PATH, withBase } = await import("./base-path")
    expect(BASE_PATH).toBe("/source")
    expect(withBase("/login")).toBe("/source/login")
  })
})
