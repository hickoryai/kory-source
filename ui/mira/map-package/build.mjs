/**
 * Builds `@kory-source/map` into `dist/` and packs it: `npm run pack:map` in `ui/mira`.
 * The source is `../src/zoom-map`, which Kory Source mounts directly.
 */
import { execFileSync } from "node:child_process"
import { cpSync, existsSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs"
import path from "node:path"
import { fileURLToPath } from "node:url"

import tailwindcss from "@tailwindcss/vite"
import react from "@vitejs/plugin-react"
import postcss from "postcss"
import { build } from "vite"

const here = path.dirname(fileURLToPath(import.meta.url))
const root = path.resolve(here, "..")
const out = path.join(here, "dist")
const work = path.join(here, ".build")
const at = (...parts) => path.join(root, ...parts)
const read = (file) => readFileSync(file, "utf8")
const manifest = JSON.parse(read(at("package.json")))

/** What a host installs beside the package, at the versions Kory Source uses. */
const DEPENDENCIES = ["class-variance-authority", "clsx", "lucide-react", "radix-ui", "tailwind-merge"]
const PEERS = ["react", "react-dom"]
const external = (id) => [...DEPENDENCIES, ...PEERS].some((name) => id === name || id.startsWith(`${name}/`))

rmSync(out, { recursive: true, force: true })
rmSync(work, { recursive: true, force: true })
mkdirSync(work, { recursive: true })

const common = { configFile: false, root, logLevel: "warn", resolve: { alias: { "@": at("src") } }, publicDir: false }

await build({
  ...common,
  plugins: [react()],
  build: {
    outDir: out,
    emptyOutDir: false,
    minify: false,
    lib: { entry: at("src/zoom-map/index.tsx"), formats: ["es"], fileName: () => "index.js", cssFileName: "imported" },
    rolldownOptions: { external },
  },
})
// The stylesheet below holds the engine's own rules too.
rmSync(path.join(out, "imported.css"), { force: true })

// ── the stylesheet ───────────────────────────────────────────────────

/** The blocks of Kory Source's stylesheet that name its colors. */
function tokens() {
  const source = postcss.parse(read(at("src/index.css")))
  const kept = source.nodes.filter(
    (n) =>
      (n.type === "rule" && (n.selector === ":root" || n.selector === ".dark")) ||
      (n.type === "atrule" && (n.name === "custom-variant" || (n.name === "theme" && n.params === "inline"))),
  )
  // An at-rule with no body is written without its semicolon.
  return kept.map((n) => (n.type === "atrule" && !n.nodes ? `${n};` : String(n))).join("\n\n")
}
writeFileSync(path.join(work, "tokens.css"), tokens())
writeFileSync(path.join(work, "style.js"), 'import "../map.css"\n')

await build({
  ...common,
  plugins: [tailwindcss()],
  build: {
    outDir: work,
    emptyOutDir: false,
    minify: false,
    cssMinify: false,
    lib: { entry: path.join(work, "style.js"), formats: ["es"], fileName: () => "style.out.js", cssFileName: "style" },
  },
})

const SLOT = ":not(:where([data-zoom-slot] *))"

/** One selector, kept inside the map and off the host's own content in a slot. */
function scoped(selector) {
  if (selector === ":root" || selector === ":host" || selector === "html") return ".kory-map"
  if (selector === ".dark") return ".dark .kory-map, .kory-map.dark"
  const dark = selector.startsWith(".dark ")
  const rest = dark ? selector.slice(6) : selector
  const pseudo = rest.indexOf("::")
  const [own, tail] = pseudo < 0 ? [rest, ""] : [rest.slice(0, pseudo), rest.slice(pseudo)]
  return `${dark ? ".dark " : ""}.kory-map ${own || "*"}${SLOT}${tail}`
}

const scope = {
  postcssPlugin: "scope-to-the-map",
  OnceExit(sheet) {
    // Every layer but the base one is unwrapped, so that a host's own utilities do not win.
    sheet.walkAtRules("layer", (layer) => {
      if (!layer.nodes) layer.remove()
      else if (layer.params !== "base") layer.replaceWith(layer.nodes)
    })
    sheet.walkRules((rule) => {
      for (let up = rule.parent; up && up.type !== "root"; up = up.parent) {
        // A nested rule follows its parent; a keyframe step is not a selector.
        if (up.type === "rule" || (up.type === "atrule" && up.name.endsWith("keyframes"))) return
      }
      rule.selectors = [...new Set(rule.selectors.map(scoped))]
    })
    // Keyframe names are global on a page, so the map's carry its name: a host may have an `enter` too.
    const frames = new Set()
    sheet.walkAtRules(/keyframes$/, (rule) => {
      frames.add(rule.params)
      rule.params = `kory-map-${rule.params}`
    })
    sheet.walkDecls(/^(animation|animation-name|--animate-.+)$/, (d) => {
      d.value = d.value.replace(/(?<![\w-])[a-zA-Z][\w-]*(?![\w(-])/g, (word) => (frames.has(word) ? `kory-map-${word}` : word))
    })
    // `rem` follows the host's text size. The map does not.
    const px = (text) => text.replace(/(?<![\w.])(-?(?:\d*\.)?\d+)rem\b/g, (_, n) => `${Number(n) * 16}px`)
    sheet.walkDecls((d) => {
      d.value = px(d.value)
    })
    sheet.walkAtRules((rule) => {
      rule.params = px(rule.params)
    })
  },
}
const compiled = (await postcss([scope]).process(read(path.join(work, "style.css")), { from: undefined })).css

const inter = at("node_modules/@fontsource-variable/inter")
cpSync(path.join(inter, "files"), path.join(out, "fonts"), {
  recursive: true,
  filter: (file) => !path.extname(file) || /-wght-normal\.woff2$/.test(file),
})
cpSync(path.join(inter, "LICENSE"), path.join(out, "fonts/LICENSE"))
const faces = read(path.join(inter, "index.css")).replaceAll("./files/", "./fonts/")
writeFileSync(path.join(out, "map.css"), `${faces}\n${compiled}\n`)

// ── the types ────────────────────────────────────────────────────────

execFileSync(at("node_modules/.bin/tsc"), ["-p", path.join(here, "tsconfig.json")], { stdio: "inherit", cwd: root })
const types = path.join(out, "types")
const reached = new Set()
/** Follows the declarations from the entry, writing each `@/` import as a relative path. */
function follow(file) {
  if (reached.has(file)) return
  reached.add(file)
  const text = read(file).replace(/(from\s+|import\()"(@\/|\.\.?\/)([^"]*)"/g, (_, lead, base, rest) => {
    const target = base === "@/" ? path.join(types, rest) : path.resolve(path.dirname(file), base + rest)
    const found = [`${target}.d.ts`, path.join(target, "index.d.ts")].find((f) => existsSync(f))
    if (!found) throw new Error(`no declaration for "${base}${rest}" in ${file}`)
    follow(found)
    // With its extension, as a host that resolves the way Node does needs it.
    const relative = path.relative(path.dirname(file), found).replace(/\.d\.ts$/, ".js")
    return `${lead}"${relative.startsWith(".") ? relative : `./${relative}`}"`
  })
  writeFileSync(file, text.replace(/^import "[^"]*\.css";\n/gm, ""))
}
follow(path.join(types, "zoom-map/index.d.ts"))
for (const name of readdirSync(types, { recursive: true })) {
  const file = path.join(types, name)
  if (file.endsWith(".d.ts") && !reached.has(file)) rmSync(file)
}

// ── the manifest ─────────────────────────────────────────────────────

const versions = (names) => Object.fromEntries(names.map((name) => [name, manifest.dependencies[name]]))
writeFileSync(
  path.join(out, "package.json"),
  `${JSON.stringify(
    {
      name: "@kory-source/map",
      version: "0.1.0",
      description: "Kory Source's zoom map: the engine and its Roadmap, Processes and Work views",
      license: "Apache-2.0",
      repository: { type: "git", url: "https://github.com/hickoryai/kory-source", directory: "ui/mira/src/zoom-map" },
      type: "module",
      exports: {
        ".": { types: "./types/zoom-map/index.d.ts", import: "./index.js" },
        "./map.css": "./map.css",
      },
      sideEffects: ["*.css"],
      dependencies: versions(DEPENDENCIES),
      // Any React 19: a host need not be on the newest one.
      peerDependencies: Object.fromEntries(PEERS.map((name) => [name, "^19.0.0"])),
    },
    null,
    2,
  )}\n`,
)
cpSync(path.join(here, "README.md"), path.join(out, "README.md"))
cpSync(at("../../LICENSE"), path.join(out, "LICENSE"))

// ── what the package may not hold ────────────────────────────────────

const script = read(path.join(out, "index.js"))
const banned = [
  [/\bfetch\s*\(|XMLHttpRequest|\/api\//, "a request of its own"],
  [/from "react-router/, "Kory Source's router"],
]
for (const [pattern, what] of banned) if (pattern.test(script)) throw new Error(`the package holds ${what}`)
if (/from "@\//.test(script)) throw new Error("the package imports a path only Kory Source has")

rmSync(work, { recursive: true, force: true })
execFileSync("npm", ["pack", out, "--pack-destination", here], { stdio: "inherit", cwd: here })
