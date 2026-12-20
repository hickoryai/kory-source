import {
  NO_LINE,
  type JobDetail,
  type MapDetail,
  type MapJobNode,
  type MapNode,
  type RaciLetter,
  type RaciLine,
} from "@/lib/api/process-map"

// The page's own model of a map. A role holds a LIST of letters on a job: the
// API returns `letter` (strongest) and, once it
// ships, `letters` (all of them). `lineLetters` reads either.

export const LETTERS: RaciLetter[] = ["A", "R", "C", "I"]
export const LETTER_NAME: Record<RaciLetter, string> = {
  A: "Accountable",
  R: "Responsible",
  C: "Consulted",
  I: "Informed",
}

/** Sort letters Accountable first, drop repeats. */
export function sortLetters(letters: string[]): RaciLetter[] {
  return LETTERS.filter((l) => letters.includes(l))
}

/** The letters one line carries: `letters` when the API sends it, else the single `letter`. */
function lineLetters(line: RaciLine): RaciLetter[] {
  return sortLetters(line.letters ?? [line.letter])
}

/** Group raw lines into role → letters. Today a role has one line per scope. */
export function lettersFor(lines: RaciLine[]): Map<string, RaciLetter[]> {
  const out = new Map<string, string[]>()
  for (const line of lines) {
    const ls = lineLetters(line)
    if (ls.length) out.set(line.role, [...(out.get(line.role) ?? []), ...ls])
  }
  return new Map([...out].map(([role, ls]) => [role, sortLetters(ls)]))
}

/** A brand's differences. The brand comes from the URL, so only own keys count. */
function variantLines(raci: { variants: Record<string, RaciLine[]> }, variant: string): RaciLine[] | undefined {
  return variant && Object.hasOwn(raci.variants, variant) ? raci.variants[variant] : undefined
}

/** The roles and letters of a job for one brand ("" is the standard). */
export function jobRaci(
  raci: { standard: RaciLine[]; variants: Record<string, RaciLine[]> },
  variant: string,
): Map<string, RaciLetter[]> {
  const out = lettersFor(raci.standard)
  const diff = variantLines(raci, variant)
  for (const line of diff ?? []) {
    const ls = lineLetters(line)
    if (line.letter === NO_LINE || ls.length === 0) out.delete(line.role)
    else out.set(line.role, ls)
  }
  return out
}

/** Roles that differ from the standard for this brand. */
export function differingRoles(raci: { variants: Record<string, RaciLine[]> }, variant: string): Set<string> {
  return new Set(variantLines(raci, variant)?.map((l) => l.role) ?? [])
}

export interface FlowActivity {
  id: string
  name: string
  jobs: MapJobNode[]
}
export interface FlowProcess {
  node: MapNode
  jobs: MapJobNode[]
  activities: FlowActivity[]
}
export interface FlowGroup {
  name: string
  note: string
  processes: FlowProcess[]
}

export const isJob = (n: MapNode): n is MapJobNode => n.kind === "job"

/** Groups → processes → activities → jobs, in the order the API sent them. */
export function flowOf(map: MapDetail): FlowGroup[] {
  const byId = new Map(map.nodes.map((n) => [n.id, n]))
  const procs = new Map<string, { jobs: MapJobNode[]; acts: Map<string, FlowActivity> }>()
  for (const j of map.nodes) {
    if (!isJob(j)) continue
    const parent = byId.get(j.parent)
    const isAct = parent?.kind === "activity"
    const pid = isAct ? parent.parent : j.parent
    let p = procs.get(pid)
    if (!p) procs.set(pid, (p = { jobs: [], acts: new Map() }))
    p.jobs.push(j)
    const aid = isAct ? parent.id : ""
    let a = p.acts.get(aid)
    if (!a) p.acts.set(aid, (a = { id: aid, name: isAct ? parent.title : "", jobs: [] }))
    a.jobs.push(j)
  }
  return map.groups.map((g) => ({
    name: g.name,
    note: g.note,
    processes: g.processes.flatMap((pid) => {
      const node = byId.get(pid)
      if (!node) return []
      const p = procs.get(pid)
      return [{ node, jobs: p?.jobs ?? [], activities: [...(p?.acts.values() ?? [])] }]
    }),
  }))
}

export type Lens = "work" | "dec" | "gap" | "sys"
export const LENSES: { value: Lens; label: string }[] = [
  { value: "work", label: "Color: open work" },
  { value: "dec", label: "Color: decisions" },
  { value: "gap", label: "Color: gaps" },
  { value: "sys", label: "Color: system" },
]

export interface Swatch {
  color: string
  label: string
}

const mix = (c: string, pct: number) => `color-mix(in srgb, ${c} ${pct}%, var(--empty))`

export function legendFor(lens: Lens, system: string): Swatch[] {
  switch (lens) {
    case "work":
      return [
        { color: "var(--empty)", label: "No open tickets" },
        { color: mix("var(--raci-r)", 38), label: "1 to 2" },
        { color: mix("var(--raci-r)", 70), label: "3 to 9" },
        { color: "var(--raci-r)", label: "10 or more" },
      ]
    case "dec":
      return [
        { color: "var(--empty)", label: "No decisions" },
        { color: mix("var(--violet)", 42), label: "1 to 2" },
        { color: "var(--violet)", label: "3 or more" },
      ]
    case "gap":
      return [
        { color: "var(--destructive)", label: "Has a gap" },
        { color: mix("var(--ok)", 55), label: "No gap" },
      ]
    case "sys":
      return [
        { color: "var(--ok)", label: system ? `In ${system}` : "In the system" },
        { color: "var(--raci-r)", label: "Planned" },
        { color: "var(--violet)", label: system ? `Outside ${system}` : "Outside the system" },
        { color: "var(--empty)", label: "No system named" },
      ]
  }
}

/** The swatch a job gets under a lens. */
export function swatchOf(job: MapJobNode, lens: Lens, system: string): Swatch {
  const none = { color: "var(--empty)" }
  switch (lens) {
    case "work": {
      const n = job.open_work
      if (n === 0) return { ...none, label: "No open tickets" }
      if (n < 3) return { color: mix("var(--raci-r)", 38), label: `${n} open` }
      if (n < 10) return { color: mix("var(--raci-r)", 70), label: `${n} open` }
      return { color: "var(--raci-r)", label: `${n} open` }
    }
    case "dec": {
      const n = job.decisions
      if (n === 0) return { ...none, label: "No decisions" }
      return { color: n < 3 ? mix("var(--violet)", 42) : "var(--violet)", label: `${n} decisions` }
    }
    case "gap":
      return job.gaps > 0
        ? { color: "var(--destructive)", label: "Has a gap" }
        : { color: mix("var(--ok)", 55), label: "No gap" }
    case "sys": {
      switch (job.system_state) {
        case "live":
          return { color: "var(--ok)", label: system ? `In ${system}` : "In the system" }
        case "planned":
          return { color: "var(--raci-r)", label: "Planned" }
        case "outside":
          return { color: "var(--violet)", label: system ? `Outside ${system}` : "Outside the system" }
        default:
          return { ...none, label: "No system named" }
      }
    }
  }
}

/** Rule label for a gap, from the map's own rule list. */
export function gapLabel(map: MapDetail | null, gap: JobDetail["gaps"][number]): string {
  const rule = typeof gap === "string" ? gap : gap.rule
  return map?.gap_rules.find((r) => r.rule === rule)?.label ?? rule
}

/** Does a job match the search box? */
export function matches(job: MapJobNode, q: string): boolean {
  return !q || job.title.toLowerCase().includes(q.toLowerCase())
}
