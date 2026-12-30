/**
 * What people read for the two levels of a roadmap's tree. Working names, so they
 * are written here only. Keys, routes and data keep `initiative`.
 * The server's copy is in `src/mira/registry/roadmap_state.py`.
 */
import { many } from "@/components/plan-zoom/model"

export const TOP = "initiative"
export const SUB = "sub initiative"

export const capital = (name: string) => name.charAt(0).toUpperCase() + name.slice(1)

export const TOP_TITLE = capital(TOP)
export const SUB_TITLE = capital(SUB)

/** The name of one entry: a sub initiative is one that has an initiative above it. */
export const levelName = (parent: unknown) => (parent ? SUB : TOP)

/** The name over a list: the lower one only when it has rows and each has an initiative above it. */
export const listName = (rows: { parent?: unknown }[]) => (rows.length && rows.every((r) => r.parent) ? SUB : TOP)

/** "1 initiative, 2 sub initiatives", for a list that may hold both levels. */
export const countLevels = (rows: { parent?: unknown }[]) =>
  [TOP, SUB]
    .map((name) => [name, rows.filter((r) => levelName(r.parent) === name).length] as const)
    .filter(([, n]) => n)
    .map(([name, n]) => many(n, name))
    .join(", ") || many(0, TOP)
