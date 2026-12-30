// How the Roadmap says things. Nothing here decides a state or a verdict: the
// server does, and these only turn its answers into words, colors and places.

import { createContext, useContext } from "react"

import type { ChangeRow, ItemStateName, Measure, Person, Proof } from "@/lib/api/roadmap"

export type ViewName = "over" | "init" | "ms" | "cal" | "graph" | "team" | "zoom"

export const VIEWS: [ViewName, string][] = [
  ["over", "Overview"],
  ["init", "Initiatives"],
  ["ms", "Milestones"],
  ["cal", "Calendar"],
  ["graph", "Graph"],
  ["team", "Team and fleets"],
  ["zoom", "Zoom"],
]

export interface RoadmapActions {
  asOf: string
  started: boolean
  people: Person[]
  /** The open panel, as "kind:key". */
  picked: string
  pick: (value: string) => void
  open: (initiative: string) => void
  view: (name: ViewName, extra?: Record<string, string>) => void
  /** Open the work packet of an item; "roadmap/item" names another roadmap's. */
  packet: (item: string) => void
}

export const RoadmapContext = createContext<RoadmapActions | null>(null)

export function useRoadmap(): RoadmapActions {
  const found = useContext(RoadmapContext)
  if (!found) throw new Error("RoadmapContext is missing")
  return found
}

// ── dates ────────────────────────────────────────────────────────────

const DAY = 86_400_000
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
const WEEKDAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]

/** A day as a number. Dates are calendar days, so they are read as UTC. */
export const dayNumber = (iso: string) => Date.parse(`${iso}T00:00:00Z`) / DAY

export const daysBetween = (from: string, to: string) => dayNumber(to) - dayNumber(from)

export function fmt(iso: string | null | undefined, asOf: string): string {
  if (!iso) return ""
  const [year, month, day] = iso.split("-").map(Number)
  const text = `${MONTHS[month - 1]} ${day}`
  return year === Number(asOf.slice(0, 4)) ? text : `${text}, ${year}`
}

export const dated = (row: { date: string; proposed?: boolean }, asOf: string) =>
  fmt(row.date, asOf) + (row.proposed ? "?" : "")

export const weekday = (iso: string) => WEEKDAYS[new Date(`${iso}T00:00:00Z`).getUTCDay()]

export const monthName = (iso: string) => MONTHS[Number(iso.slice(5, 7)) - 1]

export const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`

/** "Today", "Fri Apr 4": a day inside the coming week. */
export function shortDay(iso: string, asOf: string): string {
  const away = daysBetween(asOf, iso)
  if (away === 0) return "Today"
  return away > 0 && away < 7 ? `${weekday(iso).slice(0, 3)} ${fmt(iso, asOf)}` : fmt(iso, asOf)
}

const NUMBERS = ["No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten"]
export const spelled = (n: number) => NUMBERS[n] ?? String(n)

/** A measure value with its unit, as the server writes it in a fact. */
export function amount(value: number, unit: string): string {
  const number = String(Math.round(value * 10) / 10)
  if (unit.startsWith("$")) return `$${number}${unit.slice(1)}`
  if (unit === "%") return `${Math.round(value)}%`
  return number
}

export const measureRange = (m: Measure) => `${amount(m.start, m.unit)} to ${amount(m.target, m.unit)}`

// ── words and colors ─────────────────────────────────────────────────

export type Tone = "ok" | "amb" | "red" | "blu" | "mut" | "ink"

const VERDICT_TONE: Record<string, Tone> = {
  "On track": "ok",
  Behind: "amb",
  "Off track": "red",
  "Not started": "mut",
  "No measure": "mut",
  "Below target": "amb",
  "On target": "ok",
  "Target met": "ok",
}
export const verdictTone = (word: string): Tone => VERDICT_TONE[word] ?? "mut"

export type GlyphName = "any" | "todo" | "briefed" | "building" | "shipped" | "use" | "met" | "late" | "ms" | "msdone"

const STATE_GLYPH: Record<ItemStateName, GlyphName> = {
  to_come: "todo",
  briefed: "briefed",
  building: "building",
  shipped: "shipped",
  in_use: "use",
  met: "met",
}

/** The server's word is "Late" for a late item, whatever its state. */
export const glyphOf = (row: { state: ItemStateName; word: string }): GlyphName =>
  row.word === "Late" ? "late" : STATE_GLYPH[row.state]

const WORD_TONE: Record<string, Tone> = {
  "To come": "mut",
  Briefed: "ink",
  Building: "blu",
  Shipped: "amb",
  "In use": "ok",
  Met: "ok",
  Late: "red",
}
export const wordTone = (word: string): Tone => WORD_TONE[word] ?? "mut"

export const BRIEF_WORDS = {
  none: "No brief yet",
  waiting: "Brief to approve",
  new_system: "New system proposed",
  approved: "Brief approved",
} as const

const NEED_TONE: Record<string, Tone> = { Late: "red", "No measure": "mut", "First due": "ink" }
export const needTone = (type: string): Tone => NEED_TONE[type] ?? "amb"

const NEED_MANY: Record<string, string> = {
  Late: "late",
  "Brief to approve": "briefs to approve",
  "User test to run": "user tests to run",
  "Conversation to hold": "conversations to hold",
  "New system proposed": "new systems proposed",
  "Decision due": "decisions due",
  Conflict: "conflicts",
  "Stale proof": "stale proofs",
  "No proof": "without proof",
  "No owner": "without an owner",
  "No measure": "without a measure",
}

export function needCount(type: string, count: number): string {
  const one = count === 1 && !type.startsWith("No ") && type !== "Late"
  return `${count} ${one ? type.toLowerCase() : (NEED_MANY[type] ?? type.toLowerCase())}`
}

/** What changed this week on one initiative's checkpoints, at most two lines. */
export function weekLines(changes: ChangeRow[]): { text: string; tone: Tone }[] {
  const count = (type: string) => changes.filter((c) => c.type === type && c.item_kind !== "deliverable").length
  const out: { text: string; tone: Tone }[] = []
  if (count("Late")) out.push({ text: `+${count("Late")} late`, tone: "red" })
  if (count("In use")) out.push({ text: `+${count("In use")} in use`, tone: "ok" })
  if (count("Shipped")) out.push({ text: `+${count("Shipped")} shipped`, tone: "amb" })
  if (!out.length) {
    const other = ["Date moved", "Building", "Briefed"].find((type) => count(type))
    if (other)
      out.push({
        text: other === "Date moved" ? other : `+${count(other)} ${other.toLowerCase()}`,
        tone: "ink",
      })
  }
  return out.slice(0, 2)
}

/** The written level and the numbers a week must reach. */
export function levelText(proof: Partial<Proof>): string {
  const numbers =
    proof.brands_needed && proof.uses_needed
      ? `${plural(proof.brands_needed, "brand")}, ${plural(proof.uses_needed, "use")} each in a week`
      : ""
  return [proof.level, numbers].filter(Boolean).join(" · ")
}

/** Who uses a shipped item: brands of the latest week with any use. */
export function usedBy(proof: Partial<Proof>): string {
  const count = proof.brands_used?.length ?? 0
  if (count) return proof.brands_total ? `${count} of ${proof.brands_total} brands` : plural(count, "brand")
  return proof.records?.[proof.records.length - 1]?.used_by || "Nobody yet"
}

/** How old a fact of one day is. */
export function ago(on: string, asOf: string): string {
  const days = daysBetween(on, asOf)
  return days <= 0 ? "today" : `${plural(days, "day")} ago`
}
