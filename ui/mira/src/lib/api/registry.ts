import { apiFetch, fetchJson, fetchPage, postJson } from "./http"

// Kory Source work and decision registry (fork-owned; see FORK.md).

export interface RegistryAnchor {
  repo: string
  path: string
  qualified_name: string
  symbol_kind: string
  anchor_id: string
  resolution_status: string
}

export interface RegistryRelationship {
  id: string
  source_id: string
  target_id: string
  type: string
  status: string
  relation: string
  new_clause: string
  existing_clause: string
  session?: string
  answer?: string | null
  answered_by?: string
}

/** Whose words a decision's original wording is (Kory Source ``wording``). */
export type WordingSource = "hand_typed" | "prompt_answer" | "bot_steering"

/** A decision's original wording as the signed-in reader may see it. */
export interface DecisionWording {
  source: WordingSource
  /** False for a person's hand-typed words when the reader is not that person. */
  visible: boolean
  text: string
}

export interface RegistryObject {
  id: string
  kind: string
  /** For a reader other than its typist, a hand-typed decision's title and
   *  summary already come back as its plain text (or a placeholder). */
  title: string
  summary: string
  body: string
  /** Decisions: what it is in plain words, for every reader. */
  plain_title?: string
  plain_summary?: string
  /** False while no plain title (or summary) is written: ``plain_title`` then
   *  holds a placeholder or the original wording, never a summary. */
  plain_title_written?: boolean
  plain_summary_written?: boolean
  wording_source?: WordingSource
  /** Set only for the person who typed it. */
  typed_by?: string
  wording?: DecisionWording
  scope: string
  repo: string
  status: string
  status_reason: string
  realization: string
  confidence: number
  author_kind: string
  author: string
  model: string
  decided_by: string
  decided_at?: number
  authority_tier?: string
  source_created_at?: number
  session: string
  branch: string
  pr: string
  merge_commit: string
  source_url: string
  basis: string
  conflict_check: string
  goal: string
  work_scope: string
  plan: string
  owner: string
  delivery_state: string
  tested_revision: string
  method: string
  result: string
  artifact_url: string
  source_system: string
  source_id: string
  sync_status: string
  created_at: number
  restored_at: number
  unresolved?: string[]
  conflicts?: RegistryRelationship[]
  member_count?: number
  /** On verification evidence: the decision it verifies. */
  decision_id?: string
  /** Concept titles; the Decisions list and the detail view include them. */
  concepts?: string[]
  /** Whose agent wrote it, which agent, and where it ran. ``null`` when unrecorded. */
  agent_attribution?: AgentAttribution | null
  ticket?: string
  /** A source ticket's planning fields: Linear priority 0 none, 1 urgent .. 4 low. */
  priority?: number
  priority_label?: string
  due_date?: string
  status_name?: string
}

export type WorkStatus = "progress" | "review" | "todo" | "backlog" | "done" | "canceled"

/** Where a ticket sits in one process map. `unplaced` has no other field. */
export interface WorkJob {
  map: string
  state: "placed" | "suggested" | "none" | "unplaced"
  reason?: string
  job?: string
  title?: string
  activity?: string
  process?: string
  /** The process node's stable id, apart from its title. */
  process_id?: string
  said_by?: "person" | "agent"
  confirmed?: boolean
}

/** A work item as the Work page lists it. */
export interface WorkItem extends RegistryObject {
  /** With `group=job`: the ticket's place in that map. */
  job?: WorkJob
  /** On a ticket's page: its place in every map. */
  placements?: WorkJob[]
  team: string
  status_group: WorkStatus
  status_label: string
  decision_counts: { by_person: number; by_agent: number }
  blocked: boolean
  /** On a ticket's page: the field shown and edited as its description. */
  description_field?: "body" | "goal" | "summary"
}

/** Someone's edit of a ticket's title and description, from its history. */
export interface WorkEdit {
  editor: string
  editor_kind: string
  field: string
  /** What the edit changed: "title" and/or the text field ("body" or another). */
  changed: string[]
  /** "linear" when the edit went to Linear first; "registry" when stored here only. */
  written_to: string
  at: number
}

/** The ticket changed since the editor loaded it; ``current`` is its text now. */
export class WorkEditConflict extends Error {
  current: { title: string; text: string }
  constructor(message: string, current: { title: string; text: string }) {
    super(message)
    this.current = current
  }
}

async function putWorkText(
  workId: string,
  body: { title: string; text: string; base_title: string; base_text: string },
): Promise<{ work: WorkItem }> {
  const res = await apiFetch(`/api/registry/work/${encodeURIComponent(workId)}/text`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  })
  if (res.ok) return res.json()
  const data = await res.json().catch(() => ({}))
  if (res.status === 409 && data.current) throw new WorkEditConflict(String(data.detail ?? ""), data.current)
  throw new Error(typeof data.detail === "string" ? data.detail : `Saving failed (HTTP ${res.status})`)
}

export interface WorkComment {
  id: string
  source_id: string
  author: string
  /** "human", "agent", or "" when the mirror never classified it. */
  author_kind: string
  body: string
  source_url: string
  created_at: number
  agent_attribution?: AgentAttribution | null
}

export interface WorkQuery {
  q?: string
  view: "all" | "active" | "backlog" | "mine"
  team?: string
  status?: WorkStatus
  priority?: number
  owner?: string
  has_decisions?: boolean
  repo?: string
  /** Map key; the first map when empty. Used with `job`, `placed` and `group`. */
  map?: string
  job?: string
  /** `no` is the To place list; `none` is work marked as serving no job. */
  placed?: "yes" | "no" | "none"
  group?: "job"
  limit: number
  offset: number
}

export interface WorkCounts {
  by_status: Record<WorkStatus, number>
  to_place: number
  total: number
  teams: string[]
  owners: string[]
  repos: string[]
}

export interface AgentAttribution {
  owner: string | null
  agent: string | null
  where: string | null
}

export interface RegistryDetail extends RegistryObject {
  anchors: RegistryAnchor[]
  concepts: string[]
  relationships: RegistryRelationship[]
  /** Whether the signed-in account may retire it: its own decision, or an admin. */
  can_retire?: boolean
  /** Whether the signed-in account may correct who this decision is for. */
  can_set_scope?: boolean
}

export interface AnchorGroup extends RegistryAnchor {
  repo_platform: string
  objects: { id: string; title: string; status: string; kind: string }[]
}

export interface WorkView {
  work: WorkItem
  decisions: RegistryObject[]
  children: RegistryObject[]
  dependencies: {
    parent: RegistryObject | null
    blocks: RegistryObject[]
    blocked_by: RegistryObject[]
    relates: RegistryObject[]
  }
  evidence: RegistryObject[]
  comments: WorkComment[]
  documents: RegistryObject[]
  edits?: WorkEdit[]
  delivery_state: string
  implementation: {
    realization_counts: Record<string, number>
    prs: string[]
    merge_commits: string[]
  }
  verification: {
    decision: RegistryObject
    evidence: RegistryObject[]
    latest_result: string
    latest_revision: string
  }[]
}

// Provenance, history and cited questions. Only approved
// complete-corpus readers get data; everyone else gets the same 404.

export interface Attribution {
  role: string
  actor_kind: string
  original_identity: string | null
  original_provider: string | null
  original_bot: string | null
  original_model: string | null
  original_client: string | null
  original_environment: string | null
  normalized_identity: string | null
  provider_family: string | null
  model_family: string | null
  model_version: string | null
  client_interface: string | null
  execution_environment: string | null
  source_session_id: string | null
  source_run_id: string | null
  occurred_at: number | null
  evidence_id: string
  reason: string
  field_states?: Record<string, { state: string; reason: string; pointer: string }>
  unknown_fields?: string[]
  inferred_fields?: string[]
}

export interface EvidenceQuote {
  id?: string
  evidence_id: string
  evidence_role?: string
  role?: string
  quote: string
  quote_start?: number
  quote_end?: number
  section?: string
  stated_or_inferred?: string
}

export interface SourceRevision {
  evidence_id: string
  source_system?: string
  source_type: string
  source_url: string
  source_version: string
  source_created_at: number
  commit_sha: string
  base_sha: string
  head_sha: string
  content_sha256: string
  import_run_id: string
  original_text?: string
}

export interface AnchorEvidence {
  repository: string
  observed_commit: string
  path: string
  qualified_name: string
  heading: string
  line_start: number
  line_end: number
  resolution_status: string
  resolved_path: string
}

export interface DecisionEvidence {
  object_id: string
  legacy: boolean
  legacy_projection: Record<string, { value: unknown; state: string; reason: string }> | null
  quotes: EvidenceQuote[]
  revisions: SourceRevision[]
  attributions: Attribution[]
  versions: { revision: number; claim_text: string; approval_status: string; authority_tier: string; authority_reasons: string[] }[]
  anchors: AnchorEvidence[]
}

export interface HistoryEdge {
  id: string
  type: string
  source_id: string
  target_id: string
  status: string
  relation: string
  ancestry: boolean
  symmetric: boolean
}

export interface HistoryGraph {
  start: string[]
  nodes: Record<string, { id: string; title: string; status: string; authority_tier: string; source_url: string }>
  edges: HistoryEdge[]
  history_order: string[]
  heads: string[]
  hidden_links: number
  truncated: string[]
  complete: boolean
}

export interface Citation {
  quotes: EvidenceQuote[]
  revisions: SourceRevision[]
  attribution: Attribution[]
  provenance: Attribution[]
  legacy: boolean
  anchors: AnchorEvidence[]
}

export interface QuestionAnswer {
  kind: "pr_decisions" | "decision_history" | "needs_context"
  verdict: string
  needs?: string
  repo?: string
  pr?: { number: number; url?: string; title?: string; base_sha?: string; head_sha?: string; merge_base_sha?: string }
  findings?: {
    decision: { id: string; title: string; status: string; authority_tier: string; source_url: string }
    verdict: string
    why_considered: string
    reasons: string[]
  }[]
  narrative?: { text: string; evidence: string[]; verdict?: string }[]
  citations?: Record<string, Citation>
  limits?: string[]
  graph?: HistoryGraph
}

export interface ImportRun {
  run_id: string
  source_system: string
  stream: string
  status: string
  importer: string
  importer_version: string
  coverage: Record<string, number | null>
  started_at: number
  finished_at: number
}

export interface BatchDecisionResult {
  results: { id: string; ok: boolean; status?: string; error?: string }[]
  succeeded: number
  failed: number
}

export interface DecisionCounts {
  by_status: Record<string, number>
  recorded: number
  by_person: number
  by_agent: number
  superseded: number
  open_conflicts: number
  repos: string[]
  /** Present only when a map is imported: live decisions on and off every job. */
  on_job?: number
  off_job?: number
}

/** One job a decision serves, reached through its ticket. */
export interface DecisionJob {
  map: { key: string; name: string }
  job: { id: string; ext_id: string; title: string }
  context: { kind: string; title: string }[]
  accountable: string[]
  ticket: string
}

export interface DecisionQuery {
  q?: string
  status?: string
  who?: "person" | "agent" | "unknown"
  scope?: "personal" | "repo" | "org"
  repo?: string
  /** A map node id, or "on" or "off" for decisions on any job or on none. */
  job?: string
  limit: number
  offset: number
}

const base = "/api/registry"
const id = (value: string) => encodeURIComponent(value)

/** The Work page's filters; counts leave out status and paging. */
function workParams(query: WorkQuery, page: boolean): URLSearchParams {
  const params = new URLSearchParams()
  if (query.q) params.set("q", query.q)
  params.set("view", query.view)
  if (query.team) params.set("team", query.team)
  if (query.priority !== undefined) params.set("priority", String(query.priority))
  if (query.owner) params.set("owner", query.owner)
  if (query.has_decisions !== undefined) params.set("has_decisions", String(query.has_decisions))
  if (query.repo) params.set("repo", query.repo)
  if (query.map) params.set("map", query.map)
  if (query.job) params.set("job", query.job)
  if (query.placed) params.set("placed", query.placed)
  // Counts send status only for the To place badge; by_status ignores it.
  if (query.status) params.set("status", query.status)
  if (page) {
    if (query.group) params.set("group", query.group)
    params.set("limit", String(query.limit))
    params.set("offset", String(query.offset))
  }
  return params
}

/** A change another person confirmed to one of the reader's own decisions. */
export interface DecisionNotice {
  new_id: string
  new_title: string
  old_id: string
  old_title: string
  relation: "narrows" | "widens" | "reverses"
  by: string
  created_at: number
}

export interface ScopeReviewDecision {
  decision_id: string
  title: string
  summary?: string
  scope: string
  reason: string
}

/** The reader's own part of a preview of older decisions that would become Personal. */
export interface ScopeReview {
  run: string
  /** Names this preview in an answer to it. */
  digest: string
  state: "waiting" | "out_of_date" | "nothing"
  outcomes: Record<string, number>
  changed_since_preview: number
  examples: ScopeReviewDecision[]
  candidates: ScopeReviewDecision[]
  unclear: ScopeReviewDecision[]
  /** What the owner types to approve. Null when there is nothing to approve. */
  approve_with: string | null
}

/** A preview to answer, or changes that the reader approved and no job has made yet. */
export type ScopeReviewItem =
  | ScopeReview
  | { run: string; approval: string; state: "approved"; count: number }

/** The owner's switch of a Personal decision to shared, while it waits for a comparison
 *  by one of their agents (``compare``) or for their answer (``ask_person``). */
export interface HeldScope {
  id: string
  challenge: "compare" | "ask_person"
  scope: string
  changes: {
    decision_id: string
    title: string
    author: string
    relation: "narrows" | "widens" | "reverses"
    effect: string
    text_clause: string
    decision_clause: string
  }[]
}

export const registryApi = {
  queue: () => fetchJson<RegistryObject[]>(`${base}/queue`),
  concepts: () => fetchJson<RegistryObject[]>(`${base}/concepts`),
  /** `limit` records of the anchor list, grouped by anchor, and how many records it holds. */
  anchors: (limit: number, offset: number) =>
    fetchPage<AnchorGroup>(`${base}/anchors?limit=${limit}&offset=${offset}`),
  conceptMembers: (concept: string) =>
    fetchJson<RegistryObject[]>(`${base}/objects?concept=${id(concept)}`),
  detail: (objectId: string) => fetchJson<RegistryDetail>(`${base}/objects/${id(objectId)}`),
  chain: (objectId: string) => fetchJson<RegistryObject[]>(`${base}/objects/${id(objectId)}/chain`),
  decisions: (query: DecisionQuery) => {
    const params = new URLSearchParams()
    if (query.q) params.set("q", query.q)
    if (query.status) params.set("status", query.status)
    if (query.who) params.set("who", query.who)
    if (query.scope) params.set("scope", query.scope)
    if (query.repo) params.set("repo", query.repo)
    if (query.job === "on" || query.job === "off") params.set("on_job", String(query.job === "on"))
    else if (query.job) params.set("job", query.job)
    params.set("limit", String(query.limit))
    params.set("offset", String(query.offset))
    return fetchPage<RegistryObject>(`${base}/objects?${params.toString()}`)
  },
  decisionJobs: (ids: string[]) =>
    ids.length === 0
      ? Promise.resolve({} as Record<string, DecisionJob[]>)
      : fetchJson<Record<string, DecisionJob[]>>(
          `${base}/decision-jobs?ids=${ids.map(id).join(",")}`,
        ),
  decisionCounts: () => fetchJson<DecisionCounts>(`${base}/decision-counts`),
  notices: () => fetchJson<{ items: DecisionNotice[] }>(`${base}/notices`),
  dismissNotice: (notice: DecisionNotice) =>
    postJson<{ ok: boolean }>(`${base}/notices/seen`, {
      new_id: notice.new_id,
      old_id: notice.old_id,
    }),
  scopeReview: () => fetchJson<{ items: ScopeReviewItem[] }>(`${base}/scope-review`),
  approveScopeReview: (review: ScopeReview, text: string) =>
    postJson<{ approval: string }>(`${base}/scope-review/approve`, {
      run: review.run,
      digest: review.digest,
      text,
    }),
  declineScopeReview: (review: ScopeReview) =>
    postJson<{ ok: boolean }>(`${base}/scope-review/decline`, {
      run: review.run,
      digest: review.digest,
    }),
  retire: (objectId: string) => postJson<RegistryObject>(`${base}/objects/${id(objectId)}/retire`, {}),
  confirm: (objectId: string) => postJson<RegistryObject>(`${base}/objects/${id(objectId)}/confirm`, {}),
  batchDecision: (ids: string[], action: "confirm" | "retire", reason = "") =>
    postJson<BatchDecisionResult>(`${base}/objects/batch-decision`, { ids, action, reason }),
  setScope: (objectId: string, scope: string) =>
    postJson<RegistryObject | { held: HeldScope }>(`${base}/objects/${id(objectId)}/scope`, { scope }),
  scopeQuestion: (objectId: string) =>
    fetchJson<{ held: HeldScope | null }>(`${base}/objects/${id(objectId)}/scope-question`),
  answerScopeQuestion: (objectId: string, questionId: string, choice: "keep" | "supersede") =>
    postJson<{ saved: boolean }>(`${base}/objects/${id(objectId)}/scope-question`, {
      id: questionId,
      choice,
    }),
  resolve: (objectId: string, choice: "keep" | "supersede" | "defer") =>
    postJson<RegistryObject>(`${base}/objects/${id(objectId)}/resolve`, { choice }),
  sessionConflicts: (session: string) =>
    fetchJson<{ session: string; unresolved: boolean; conflicts: RegistryRelationship[] }>(
      `${base}/session-conflicts?session=${id(session)}`,
    ),
  conflictPrompts: () =>
    fetchJson<{
      prompts: number
      answers: { keep: number; supersede: number; defer: number }
      by_session: { session: string; prompts: number }[]
    }>(`${base}/conflict-prompts`),
  workPage: (query: WorkQuery) =>
    fetchPage<WorkItem>(`${base}/work?${workParams(query, true).toString()}`),
  workCounts: (query: WorkQuery) =>
    fetchJson<WorkCounts>(`${base}/work-counts?${workParams(query, false).toString()}`),
  work: (workId: string) => fetchJson<WorkView>(`${base}/work/${id(workId)}`),
  editWorkText: putWorkText,
  evidence: (objectId: string) =>
    fetchJson<DecisionEvidence>(`${base}/objects/${id(objectId)}/evidence`),
  history: (objectId: string) => fetchJson<HistoryGraph>(`${base}/objects/${id(objectId)}/history`),
  sourceEvidence: (evidenceId: string) =>
    fetchJson<SourceRevision>(`${base}/evidence/${id(evidenceId)}`),
  coverage: () => fetchJson<ImportRun[]>(`${base}/coverage`),
  ask: (body: { question: string; repo?: string; pr_number?: number; paths?: string[]; symbols?: string[] }) =>
    postJson<QuestionAnswer>(`${base}/questions`, body),
  prDecisions: (repo: string, number: number) => {
    const [owner, name] = repo.split("/")
    return fetchJson<QuestionAnswer>(`${base}/prs/${id(owner)}/${id(name)}/${number}/decisions`)
  },
}
