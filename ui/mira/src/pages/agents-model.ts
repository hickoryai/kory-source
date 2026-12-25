// Pure helpers for the Agents page: grouping sessions under workstations, the
// viewer's saved choices, and the words for start-request states and errors.

import { createContext } from "react"

import type {
  AgentSession,
  PoolWindow,
  StartRequest,
  Workstation,
  WorkstationPool,
} from "@/lib/api/agents"

export const ALL = "__all__"
export const UNKNOWN_OWNER = "unknown"
export const UNKNOWN_GROUP = "unknown-box"

export interface Group {
  // Stable across refreshes: "ws:<id>" for a registered workstation,
  // "box:<name>" for a name sessions report, or UNKNOWN_GROUP.
  key: string
  kind: "registered" | "reported" | "unknown"
  name: string
  // Only a registered workstation has a verified owner.
  workstation: Workstation | null
  sessions: AgentSession[]
}

export function ownerLabel(s: AgentSession): string {
  return s.owner_known ? s.owner : "Unknown owner"
}

// Filter values are prefixed so a real owner named "Unknown owner", an unowned
// session, and a workstation spelled like the "all" option stay distinct.
export function ownerValue(s: AgentSession): string {
  return s.owner_known ? `owner:${s.owner}` : UNKNOWN_OWNER
}

/**
 * Every registered workstation, then the names older sessions report, then
 * sessions that report none. A session joins a registered workstation only
 * when the server verified it; a matching name alone never merges them.
 */
export function buildGroups(
  workstations: Workstation[],
  sessions: AgentSession[]
): Group[] {
  const registered = new Map<string, Group>()
  for (const w of workstations) {
    registered.set(w.id, {
      key: `ws:${w.id}`,
      kind: "registered",
      name: w.name,
      workstation: w,
      sessions: [],
    })
  }
  const reported = new Map<string, Group>()
  const unknown: Group = {
    key: UNKNOWN_GROUP,
    kind: "unknown",
    name: "Unknown workstation",
    workstation: null,
    sessions: [],
  }
  for (const s of sessions) {
    const verified = s.workstation_id && registered.get(s.workstation_id)
    if (verified) {
      verified.sessions.push(s)
    } else if (s.workstation) {
      let group = reported.get(s.workstation)
      if (!group) {
        group = {
          key: `box:${s.workstation}`,
          kind: "reported",
          name: s.workstation,
          workstation: null,
          sessions: [],
        }
        reported.set(s.workstation, group)
      }
      group.sessions.push(s)
    } else {
      unknown.sessions.push(s)
    }
  }
  const byName = (a: Group, b: Group) =>
    a.name.localeCompare(b.name) || a.key.localeCompare(b.key)
  return [
    ...[...registered.values()].sort(byName),
    ...[...reported.values()].sort(byName),
    ...(unknown.sessions.length ? [unknown] : []),
  ]
}

/** Whether a group is the viewer's own, which decides if it starts open. */
export function isMine(group: Group, me: string): boolean {
  if (group.workstation) return group.workstation.owner === me
  return group.sessions.some((s) => s.owner_known && s.owner === me)
}

export function groupOwnerValues(group: Group): Set<string> {
  const values = new Set(group.sessions.map(ownerValue))
  if (group.workstation) values.add(`owner:${group.workstation.owner}`)
  return values
}

export type StatusFilter = "online" | "inactive" | typeof ALL

/**
 * A registered workstation follows its status badge, even while an inactive one
 * still has live sessions. Unverified groups exist only while their sessions
 * are live, so they count as online.
 */
export function matchesStatus(group: Group, status: StatusFilter): boolean {
  return status === ALL || (group.workstation?.status ?? "online") === status
}

export function ago(seconds: number): string {
  const s = Math.max(0, seconds)
  if (s < 90) return `${Math.max(1, Math.round(s))} s ago`
  if (s < 5400) return `${Math.round(s / 60)} min ago`
  if (s < 129600) return `${Math.round(s / 3600)} h ago`
  return `${Math.round(s / 86400)} d ago`
}

/** Why the + button is off, or "" when the viewer can start a session. */
export function startBlockedReason(group: Group): string {
  const w = group.workstation
  if (group.kind === "unknown") {
    return "These sessions reported no workstation. Source cannot verify where they run, so it cannot start sessions here."
  }
  if (!w) {
    return "Sessions here reported this name themselves. Source cannot verify the workstation, so it cannot start sessions on it."
  }
  if (w.start_blocked === "not_owner") {
    return `Only ${w.owner} and Source admins can start sessions on this workstation.`
  }
  if (w.start_blocked === "offline" || !w.can_start) {
    return "This workstation is not connected, so it cannot start a session right now."
  }
  return ""
}

const NOTHING_STARTED = "Nothing was started."

/** The words for a refused submission or a request that ended without a session. */
export function startErrorText(code: string, detail: string): string {
  switch (code) {
    case "request_id_reused":
      return "This request ID was already used for a different repository or message. This send did not change that request. Check the workstation before dismissing it."
    case "forbidden":
      return "Only the workstation's owner and Source admins can start a session here."
    case "workstation_offline":
      return "This workstation is not connected right now. Your draft is kept."
    case "workstation_not_found":
      return "This workstation is no longer registered."
    case "repository_unknown":
      return "The workstation no longer offers that repository. Choose another."
    case "repository_unavailable":
      return `That repository is not available on the workstation${detail ? `: ${detail}` : "."}`
    case "capacity_exhausted":
      return "The workstation has no free session slot. Try again when one frees up."
    case "too_many_requests":
      return "The workstation has too many starts in progress. Try again shortly."
    case "not_claimed":
      return `The workstation did not pick up the request in time. ${NOTHING_STARTED}`
    case "disconnected":
      return `The workstation disconnected before it picked up the request. ${NOTHING_STARTED}`
    default:
      return `The workstation could not start the session${detail ? `: ${detail}` : "."}`
  }
}

export function requestErrorText(request: StartRequest): string {
  return startErrorText(request.code, request.reason)
}

// A claimed request this long without an outcome reads as delayed.
export const DELAYED_AFTER_SECONDS = 20

export type StartPhase = "starting" | "awaiting" | "unconfirmed"

export function startPhase(request: StartRequest, now: number): StartPhase {
  if (request.status === "unconfirmed") return "unconfirmed"
  if (
    request.status === "claimed" &&
    now - request.claimed_at > DELAYED_AFTER_SECONDS
  ) {
    return "awaiting"
  }
  return "starting"
}

export const PHASE_LABELS: Record<StartPhase, string> = {
  starting: "Starting…",
  awaiting: "Awaiting confirmation",
  unconfirmed: "Not confirmed",
}

// ── account headroom ────────────────────────────────────────────────────

/** "in 3 h" for a time ahead of `now`, on the server's clock. */
export function until(seconds: number): string {
  if (seconds < 90) return "in a minute"
  if (seconds < 5400) return `in ${Math.round(seconds / 60)} min`
  if (seconds < 129600) return `in ${Math.round(seconds / 3600)} h`
  return `in ${Math.round(seconds / 86400)} d`
}

/**
 * The part of an account's window to hatch: the larger of the personal reserve
 * and the account's own. A spend meter has none.
 */
export function windowReserve(
  window: PoolWindow,
  accountReserve: Record<"session" | "weekly", number>,
  personal: number | null
): number {
  if (!window.reserve_kind) return 0
  return Math.max(personal ?? 0, accountReserve[window.reserve_kind])
}

/** A window that has reset since it was read no longer describes current use. */
export function windowIsStale(window: PoolWindow, now: number): boolean {
  return window.resets_at !== null && window.resets_at <= now
}

/** When the numbers were read, never later than when they arrived. */
export function readingTime(
  report: NonNullable<WorkstationPool["report"]>
): number {
  return Math.min(report.read_at, report.received_at)
}

/** A whole number from 0 to 100, or null. */
export function parseReserve(text: string): number | null {
  const t = text.trim()
  return /^\d{1,3}$/.test(t) && Number(t) <= 100 ? Number(t) : null
}

// ── ticket dispatcher ───────────────────────────────────────────────────

/** A server status word for display: "in_progress" reads "In progress". */
export function statusWords(status: string): string {
  const t = status.trim().replace(/[_-]+/g, " ")
  return t ? `${t[0].toUpperCase()}${t.slice(1)}` : "Unknown"
}

/**
 * A pull request reference as a link only when it is an http(s) URL, so a
 * reported value can never become a script or other scheme. Anything else is
 * shown as text.
 */
export function prReference(pr: string):
  | { href: string; label: string }
  | {
      href: null
      label: string
    } {
  const raw = pr.trim()
  if (/^\d+$/.test(raw)) return { href: null, label: `PR #${raw}` }
  if (/^https?:\/\//i.test(raw)) {
    try {
      const url = new URL(raw)
      if (url.protocol === "http:" || url.protocol === "https:") {
        const number = /\/pull\/(\d+)/.exec(url.pathname)?.[1]
        return { href: url.href, label: number ? `PR #${number}` : raw }
      }
    } catch {
      // Not a valid URL: show it as text.
    }
  }
  return { href: null, label: raw }
}

export interface TicketRepository {
  key: string
  label: string
  enabled: boolean
}

/**
 * The repositories a ticket execution control lists: those the workstation
 * offers, then any enabled repository it no longer lists, so an enabled one can
 * always be revoked.
 */
export function ticketRepositories(
  workstation: Workstation
): TicketRepository[] {
  const enabled = new Set(workstation.ticket_execution?.repositories ?? [])
  const eligible = workstation.ticket_execution?.eligible_repositories
  const out: TicketRepository[] = workstation.repositories
    .map((r) => ({
      key: r.key.toLowerCase(),
      label: r.label || r.key,
      enabled: enabled.has(r.key.toLowerCase()),
    }))
    .filter(
      (r) =>
        r.enabled ||
        (!workstation.ticket_execution?.always_on &&
          (!eligible || eligible.includes(r.key)))
    )
  const listed = new Set(out.map((r) => r.key))
  for (const key of [...enabled].sort()) {
    if (!listed.has(key)) out.push({ key, label: key, enabled: true })
  }
  return out
}

/** The words for a refused ticket execution change. */
export function ticketErrorText(
  status: number,
  message: string,
  enabled: boolean
): string {
  const verb = enabled ? "enable" : "revoke"
  if (status === 403) {
    return `You are not allowed to ${verb} ticket execution on this workstation.`
  }
  if (status === 404) {
    return "This workstation or repository is no longer registered."
  }
  const reason = message.trim()
  if (status >= 400 && status < 500 && reason) {
    return `Could not ${verb} ticket execution: ${reason}`
  }
  return `Could not ${verb} ticket execution. Try again.`
}

// ── saved choices (per browser) ─────────────────────────────────────────

const PREFS_KEY = "kory-source.agents.v1"

export interface AgentsPrefs {
  // Only groups the viewer opened or closed themselves; others follow the default.
  open: Record<string, boolean>
  owner: string
  box: string
  status: StatusFilter
  // Start requests still in flight, by workstation id, so a reload reconciles
  // the same request instead of losing track of it. Never the message.
  starts: Record<string, string>
}

const EMPTY_PREFS: AgentsPrefs = {
  open: {},
  owner: ALL,
  box: ALL,
  status: "online",
  starts: {},
}

function record<T>(
  value: unknown,
  guard: (v: unknown) => v is T
): Record<string, T> {
  const out: Record<string, T> = {}
  if (value && typeof value === "object") {
    for (const [k, v] of Object.entries(value)) if (guard(v)) out[k] = v
  }
  return out
}

function storedPrefs(): AgentsPrefs {
  try {
    const raw = window.localStorage.getItem(PREFS_KEY)
    if (!raw) return EMPTY_PREFS
    const saved = JSON.parse(raw) as Partial<AgentsPrefs>
    return {
      open: record(saved.open, (v): v is boolean => typeof v === "boolean"),
      owner: typeof saved.owner === "string" ? saved.owner : ALL,
      box: typeof saved.box === "string" ? saved.box : ALL,
      status:
        saved.status === "inactive" || saved.status === ALL
          ? saved.status
          : "online",
      starts: record(saved.starts, (v): v is string => typeof v === "string"),
    }
  } catch {
    return EMPTY_PREFS
  }
}

// The dashboard shell survives sidebar navigation. Keep only request IDs
// there when storage fails, including an empty map after the last dismissal.
type PendingStarts = AgentsPrefs["starts"] | null
export const PendingStartsContext = createContext<
  [PendingStarts, (starts: PendingStarts) => void] | null
>(null)

export function historyStarts(): PendingStarts {
  const fallback = window.history.state?.[PREFS_KEY]
  return fallback
    ? record(fallback, (v): v is string => typeof v === "string")
    : null
}

export function loadPrefs(starts: PendingStarts): AgentsPrefs {
  const prefs = storedPrefs()
  return starts ? { ...prefs, starts } : prefs
}

export function savePrefs(prefs: AgentsPrefs): PendingStarts {
  try {
    window.localStorage.setItem(PREFS_KEY, JSON.stringify(prefs))
    return null
  } catch {
    return prefs.starts
  }
}

// Preserve React Router's state and leave the URL alone.
export function saveHistoryStarts(starts: PendingStarts): void {
  const state = { ...window.history.state }
  if (starts) state[PREFS_KEY] = starts
  else if (PREFS_KEY in state) delete state[PREFS_KEY]
  else return
  try {
    window.history.replaceState(state, "")
  } catch {
    // Even without either persistence mechanism, track the key in memory.
  }
}
