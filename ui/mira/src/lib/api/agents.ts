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

export interface AgentDirectory {
  items: AgentSession[]
  organization_allows_all: boolean
  me: string
  modes: DeliveryMode[]
}

export interface AgentDetail extends AgentSession {
  access: string
  messages: AgentMessage[]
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
