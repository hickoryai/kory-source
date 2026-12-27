import { fetchJson, postJson, putJson } from "./http"

// Agent discovery and messaging (fork-owned; see FORK.md).

export type DeliveryMode = "queue" | "interrupt"
export type DeliveryStatus = "queued" | "accepted" | "rejected" | "expired"

export interface AgentSession {
  id: string
  owner: string
  owner_known: boolean
  agent: string
  actor_kind: string
  model: string
  client: string
  workstation: string
  // The registered workstation the session proved it runs on, or "" for a
  // session that is listed under the name it reports.
  workstation_id: string
  launch_request: string
  repo: string
  task: string
  ticket: string
  pr: string
  parent_session: string
  status: string
  epoch: number
  registered_at: number
  renewed_at: number
  expires_at: number
  // "unavailable" for a session listed without a mailbox: nobody can message
  // it, and messaging_reason says why. Only a viewer allowed to message the
  // session learns this; anyone else gets "not_permitted".
  messaging: "available" | "unavailable" | "not_permitted"
  messaging_reason: string
  can_message: boolean
}

export interface AgentMessage {
  id: string
  client_message_id: string
  to: string
  mode: DeliveryMode
  body: string
  status: DeliveryStatus
  status_reason: string
  sender: {
    kind: string
    sub: string
    owner: string
    model: string
    session: string
    client: string
  }
  attempts: number
  created_at: number
  last_delivered_at: number
  acked_at: number
  expires_at: number
}

export interface WorkstationRepository {
  key: string
  label: string
  available: boolean
  reason: string
}

// Whether this workstation takes tickets from the dispatcher, per repository.
// Absent on a workstation where the feature is not configured; off by default.
export interface TicketExecution {
  // A dedicated workstation takes tickets for every eligible repository. No switch.
  always_on?: boolean
  can_enable: boolean
  can_revoke: boolean
  // Keys of the repositories ticket execution is enabled for.
  repositories: string[]
  eligible_repositories?: string[]
}

export interface Workstation {
  id: string
  name: string
  owner: string
  client: string
  // Judged on the server's clock: inactive after three missed check-ins.
  status: "online" | "inactive"
  connected: boolean
  last_seen_at: number
  registered_at: number
  can_start: boolean
  start_blocked: "" | "offline" | "not_owner"
  // Empty unless the viewer may start a session on it.
  repositories: WorkstationRepository[]
  capacity: { free: number; total: number } | null
  // Whether the viewer may open its accounts and personal reserve.
  can_manage: boolean
  // A dedicated pool has no personal reserve.
  dedicated: boolean
  ticket_execution?: TicketExecution
}

export type ReserveKind = "session" | "weekly"

export interface PoolWindow {
  id: string
  label: string
  percent: number
  window_minutes: number | null
  resets_at: number | null
  scope: string | null
  // Which reserve holds part of this window back; null for a spend meter.
  reserve_kind: ReserveKind | null
}

export interface PoolAccount {
  provider: string
  id: string
  label: string
  plan: string
  signed_in: boolean
  models: string[]
  reserve: Record<ReserveKind, number>
  windows: PoolWindow[]
}

export interface PoolTotal {
  percent: number
  estimated: boolean
}

// The last headroom report a workstation sent, and its owner's reserve. Only
// the owner and administrators can read it.
export interface WorkstationPool {
  workstation_id: string
  dedicated: boolean
  // null on a dedicated pool.
  reserve_percent: number | null
  report: {
    version: number
    // The workstation's clock when it read the numbers.
    read_at: number
    // The server's clock when the report arrived.
    received_at: number
    overall: { session: PoolTotal | null; week: PoolTotal | null }
    accounts: PoolAccount[]
  } | null
  now: number
}

export type StartStatus =
  | "pending"
  | "claimed"
  | "started"
  | "partial"
  | "failed"
  | "expired"
  | "unconfirmed"

export interface StartRequest {
  id: string
  request_id: string
  workstation_id: string
  repository: string
  requested_by: string
  status: StartStatus
  code: string
  reason: string
  session_id: string
  created_at: number
  claimed_at: number
  finished_at: number
  expires_at: number
}

export interface AgentDirectory {
  items: AgentSession[]
  organization_allows_all: boolean
  me: string
  modes: DeliveryMode[]
  is_admin: boolean
  workstations: Workstation[]
  // The server's clock, so presence is never judged by the browser's.
  now: number
}

/** The status and `{code, message}` of a refused request, from a thrown API error. */
export function apiErrorDetail(error: unknown): {
  status: number
  code: string
  message: string
} {
  const text = error instanceof Error ? error.message : String(error)
  const match = /^API error (\d+): ([\s\S]*)$/.exec(text)
  if (!match) return { status: 0, code: "", message: text }
  const status = Number(match[1])
  try {
    const detail = (JSON.parse(match[2]) as { detail?: unknown }).detail
    if (detail && typeof detail === "object") {
      const d = detail as { code?: unknown; message?: unknown }
      return {
        status,
        code: typeof d.code === "string" ? d.code : "",
        message: typeof d.message === "string" ? d.message : "",
      }
    }
    return {
      status,
      code: "",
      message: typeof detail === "string" ? detail : "",
    }
  } catch {
    return { status, code: "", message: match[2] }
  }
}

// The dispatched ticket a session is working on.
export interface TicketAssignment {
  status: string
  pr: string
  stall_reason: string
}

export interface AgentDetail extends AgentSession {
  access: string
  messages: AgentMessage[]
  ticket_assignment?: TicketAssignment | null
}

export interface PersonalPreferences {
  person: string
  allow_team: boolean
  grants: string[]
}

export interface AgentSettings {
  personal: PersonalPreferences
  members: string[]
  organization: { allow_all: boolean; can_edit: boolean }
}

export const agentsApi = {
  listAgents: () => fetchJson<AgentDirectory>("/api/registry/agents"),
  getAgent: (id: string) =>
    fetchJson<AgentDetail>(`/api/registry/agents/${encodeURIComponent(id)}`),
  // The caller's messages to one address; still answers after the session ends.
  getSentMessages: (id: string) =>
    fetchJson<AgentMessage[]>(
      `/api/registry/agents/${encodeURIComponent(id)}/messages`
    ),
  sendAgentMessage: (
    id: string,
    body: { body: string; mode: DeliveryMode; message_id?: string }
  ) =>
    postJson<AgentMessage>(
      `/api/registry/agents/${encodeURIComponent(id)}/messages`,
      body
    ),
  // Ask a workstation to start a session. `request_id` is the idempotency key:
  // sending it again returns the first request instead of starting another.
  startSession: (
    workstationId: string,
    body: { repository: string; message: string; request_id: string }
  ) =>
    postJson<StartRequest>(
      `/api/registry/workstations/${encodeURIComponent(workstationId)}/starts`,
      body
    ),
  dismissMissingStart: (workstationId: string, requestId: string) =>
    postJson<StartRequest>(
      `/api/registry/workstations/${encodeURIComponent(workstationId)}/starts/dismiss-missing`,
      { request_id: requestId }
    ),
  getStart: (id: string) =>
    fetchJson<StartRequest>(
      `/api/registry/workstation-starts/${encodeURIComponent(id)}`
    ),
  // Turn ticket execution on or off for one repository on a workstation.
  setTicketExecution: (
    workstationId: string,
    body: { repository: string; enabled: boolean }
  ) =>
    putJson<TicketExecution>(
      `/api/registry/workstations/${encodeURIComponent(workstationId)}/ticket-execution`,
      body
    ),
  getWorkstationPool: (workstationId: string) =>
    fetchJson<WorkstationPool>(
      `/api/registry/workstations/${encodeURIComponent(workstationId)}/pool`
    ),
  setWorkstationReserve: (workstationId: string, percent: number) =>
    putJson<WorkstationPool>(
      `/api/registry/workstations/${encodeURIComponent(workstationId)}/reserve`,
      { percent }
    ),
  getAgentSettings: () =>
    fetchJson<AgentSettings>("/api/registry/agent-settings"),
  setPersonalAgentSettings: (body: { allow_team: boolean; grants: string[] }) =>
    putJson<PersonalPreferences>("/api/registry/agent-settings/personal", body),
  setOrganizationAgentSettings: (body: { allow_all: boolean }) =>
    putJson<{ allow_all: boolean }>(
      "/api/registry/agent-settings/organization",
      body
    ),
}
