// @vitest-environment node
/** What the packed package holds: its own colors and font, rules that stay in its box, no company. */
import { execFileSync } from "node:child_process"
import { existsSync, readdirSync, readFileSync, statSync } from "node:fs"
import path from "node:path"

import postcss from "postcss"
import { beforeAll, describe, expect, it } from "vitest"

const here = import.meta.dirname
const out = path.join(here, "dist")
const text = (name) => readFileSync(path.join(out, name), "utf8")
const files = () => readdirSync(out, { recursive: true }).filter((name) => statSync(path.join(out, name)).isFile())

beforeAll(() => {
  execFileSync("node", [path.join(here, "build.mjs")], { stdio: "pipe", env: { ...process.env, NODE_ENV: "production" } })
}, 180_000)

/** What is wrong with a stylesheet's animations, as lines that name each one. */
function animationFaults(sheet) {
  const frames = []
  sheet.walkAtRules(/keyframes$/, (rule) => frames.push(unquoted(rule.params)))
  const declarations = []
  sheet.walkDecls(/^(animation|animation-name|--animate-.+)$/, (d) => declarations.push(d))
  const uses = declarations.map((d) => d.value)
  const faults = frames.filter((name) => !name.startsWith("kory-map-")).map((name) => `${name} is not the map's own`)
  for (const name of frames.map((frame) => frame.replace(/^kory-map-/, "")))
    if (uses.some((value) => new RegExp(`(^|[\\s,])${name}([\\s,]|$)`).test(value))) faults.push(`${name} is used bare`)
  const used = new Set(declarations.flatMap(animationNames))
  for (const name of used) if (!frames.includes(name)) faults.push(`${name} has no @keyframes`)
  for (const name of ["kory-map-enter", "kory-map-pz-pulse"]) if (!used.has(name)) faults.push(`${name} is not used`)
  return faults
}

/** Words that name no animation in any declaration, and those that only the shorthand adds. */
const ANY = "inherit initial none revert revert-layer unset".split(" ")
const SHORTHAND = "alternate alternate-reverse backwards both ease ease-in ease-in-out ease-out forwards infinite linear normal paused reverse running step-end step-start".split(" ")

const unquoted = (word) => word.replace(/^(["'])(.*)\1$/, "$2")

/** The animations a declaration names: in its own value and in the fallbacks of its `var()`s. */
function animationNames({ prop, value }) {
  let rest = value
  // Innermost first. `var()` leaves its fallback; any other function names no animation.
  for (let last; last !== rest; )
    [last, rest] = [rest, rest.replace(/([\w-]+)\(([^()]*)\)/g, (_, name, inside) => (name === "var" && inside.includes(",") ? ` ${inside.slice(inside.indexOf(",") + 1)} ` : " "))]
  const skipped = new Set(prop === "animation-name" ? ANY : [...ANY, ...SHORTHAND])
  return rest
    .split(/[\s,]+/)
    .filter((word) => !skipped.has(word))
    .map(unquoted)
    .filter((word) => /^-?[a-z_][\w-]*$/i.test(word))
}

describe("@kory-source/map", () => {
  it("is packed for a host to install", () => {
    expect(existsSync(path.join(here, "kory-source-map-0.1.0.tgz"))).toBe(true)
    const manifest = JSON.parse(text("package.json"))
    expect(manifest.peerDependencies).toEqual({ react: "^19.0.0", "react-dom": "^19.0.0" })
    expect(Object.keys(manifest.dependencies)).not.toContain("react-router")
    for (const entry of ["index.js", "map.css", "types/zoom-map/index.d.ts", "README.md", "LICENSE"])
      expect(files()).toContain(entry)
  })

  it("imports only what it says it needs", () => {
    const manifest = JSON.parse(text("package.json"))
    const needed = [...Object.keys(manifest.dependencies), ...Object.keys(manifest.peerDependencies)]
    const imported = [...text("index.js").matchAll(/^import [^\n]*?from "([^"]+)";?$|^import "([^"]+)";?$/gm)].map((m) => m[1] ?? m[2])
    expect(imported.length).toBeGreaterThan(0)
    for (const id of imported) expect(needed).toContain(id.startsWith("@") ? id.split("/").slice(0, 2).join("/") : id.split("/")[0])
  })

  it("has types that a host resolving the way Node does can read", () => {
    const declarations = files().filter((name) => name.endsWith(".d.ts"))
    const relative = declarations.flatMap((name) => [...text(name).matchAll(/(?:from |import\()"(\.[^"]*)"/g)].map((m) => [name, m[1]]))
    expect(relative.length).toBeGreaterThan(0)
    for (const [name, specifier] of relative) {
      expect(specifier, name).toMatch(/\.js$/)
      expect(existsSync(path.join(out, path.dirname(name), specifier.replace(/\.js$/, ".d.ts"))), `${name} ${specifier}`).toBe(true)
    }
  })

  it("keeps its animations apart from the host's", () => {
    expect(animationFaults(postcss.parse(text("map.css")))).toEqual([])
  })

  it("notices an animation whose definition is gone", () => {
    const sheet = postcss.parse(text("map.css"))
    const names = []
    sheet.walkAtRules(/keyframes$/, (rule) => names.push(rule.params))
    for (const name of names) {
      const without = sheet.clone()
      without.walkAtRules(/keyframes$/, (rule) => {
        if (rule.params === name) rule.remove()
      })
      expect(animationFaults(without).join("\n"), name).toContain(name)
    }
  })

  it.each([
    ["in a var() fallback", "animation: 1s var(--missing, kory-map-late)", "kory-map-late"],
    ["in a nested var() fallback", "animation: 1s var(--a, var(--b, kory-map-late))", "kory-map-late"],
    ["in quotes", 'animation-name: "kory-map-late"', "kory-map-late"],
    ["spelled like a shorthand keyword", "animation-name: linear", "linear"],
  ])("notices an undefined animation named %s", (_, declaration, name) => {
    const sheet = postcss.parse(`${text("map.css")}\n.kory-map .late { ${declaration} }`)
    expect(animationFaults(sheet)).toEqual([`${name} has no @keyframes`])
  })

  it("keeps every rule in its own box and off the host's slot", () => {
    const outside = []
    postcss.parse(text("map.css")).walkRules((rule) => {
      for (let up = rule.parent; up && up.type !== "root"; up = up.parent)
        if (up.type === "rule" || (up.type === "atrule" && up.name.endsWith("keyframes"))) return
      for (const selector of rule.selectors) if (!selector.includes(".kory-map")) outside.push(selector)
    })
    expect(outside).toEqual([])
    expect(text("map.css")).toContain(":not(:where([data-zoom-slot] *))")
  })

  it("brings its state colors, attention color and font, at Kory Source's values", () => {
    const css = text("map.css")
    const source = readFileSync(path.join(here, "../src/index.css"), "utf8")
    const value = (sheet, selector, name) => {
      let found
      postcss.parse(sheet).walkRules((rule) => {
        if (rule.selector === selector) rule.walkDecls(name, (d) => (found = d.value))
      })
      return found
    }
    for (const name of ["--attention", "--state-progress", "--state-review", "--state-idle", "--state-done", "--destructive", "--background"]) {
      expect(value(css, ".kory-map", name), name).toBe(value(source, ":root", name))
      expect(value(css, ".dark .kory-map, .kory-map.dark", name), name).toBe(value(source, ".dark", name))
    }
    expect(css).toContain("font-family: 'Inter Variable'")
    const fonts = [...css.matchAll(/url\(\.\/(fonts\/[^)]+)\)/g)].map((m) => m[1])
    expect(fonts.length).toBeGreaterThan(0)
    for (const font of fonts) expect(files()).toContain(font)
  })

  it("does not change size with the host's text size", () => {
    // A class name may say `rem`; no length may be one.
    const lengths = []
    const sheet = postcss.parse(text("map.css"))
    sheet.walkDecls((d) => lengths.push(d.value))
    sheet.walkAtRules((rule) => lengths.push(rule.params))
    expect(lengths.filter((value) => /\drem\b/.test(value))).toEqual([])
  })

  it("names no company", () => {
    for (const name of files().filter((n) => !n.endsWith(".woff2"))) expect(text(name), name).not.toMatch(/hickory(?!ai\/kory-source)/i)
  })
})
