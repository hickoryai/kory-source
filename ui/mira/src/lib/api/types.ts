// Shared API response/request types. Re-exported from `lib/api.ts`, so
// `import { RepoListItem } from "@/lib/api"` continues to work.

export interface RepoListItem {
  owner: string
  repo: string
  platform: string
  enabled: boolean
  status: string
  index_mode: string
  file_count: number
  file_count_estimate: number
  installation_id: number
  error: string
  last_indexed: string | null
}

export interface SymbolModel {
  name: string
  kind: string
  signature: string
}

export interface FileModel {
  path: string
  language: string
  summary: string
  symbols: SymbolModel[]
  imports: string[]
  loc?: number
}

export interface RepoDetail {
  owner: string
  repo: string
  file_count: number
  files: FileModel[]
  symbols_count: number
  imports_count: number
  external_refs_count: number
  lines_count: number
  last_indexed: string | null
}

export interface ImportEdge {
  source: string
  target: string
}

export interface DependentEdge {
  path: string
  dependent_path: string
}

export interface DependencyGraph {
  imports: ImportEdge[]
  dependents: DependentEdge[]
}

export interface ExternalRefModel {
  file_path: string
  kind: string
  target: string
  description: string
}

export interface PackageModel {
  name: string
  kind: string
  version: string
  file_path: string
  is_dev: boolean
}

export interface PackageSearchHit {
  platform: string
  owner: string
  repo: string
  name: string
  kind: string
  version: string
  file_path: string
  is_dev: boolean
}

export interface VulnerabilityModel {
  package_name: string
  ecosystem: string
  package_version: string
  cve_id: string
  summary: string
  severity: "critical" | "high" | "moderate" | "low" | "unknown"
  advisory_url: string
  fixed_in: string
  last_seen_at: number
}

export interface OrgVulnerabilityModel extends VulnerabilityModel {
  platform: string
  owner: string
  repo: string
}

export interface VulnerabilitySummary {
  total: number
  critical: number
  high: number
  moderate: number
  low: number
  unknown: number
}

export interface LearnedRuleModel {
  id: number
  rule_text: string
  source_signal: string
  category: string
  path_pattern: string
  sample_count: number
  active: boolean
  status: "pending" | "approved" | "rejected"
  created_by: string
  updated_at: number
}

export interface OrgLearnedRuleModel extends LearnedRuleModel {
  platform: string
  owner: string
  repo: string
}

export interface RepoEdgeModel {
  source_repo: string
  target_repo: string
  kind: string
  ref_count: number
}

export interface RepoGroupModel {
  name: string
  repos: string[]
  confidence: number
  evidence: string[]
}

export interface RelationshipsResponse {
  edges: RepoEdgeModel[]
  groups: RepoGroupModel[]
}

export interface RelatedRepoModel {
  repo: string
  relationship_type: string
  edge_count: number
}

export interface ReviewEventModel {
  id: number
  pr_number: number
  pr_title: string
  pr_url: string
  comments_posted: number
  blockers: number
  warnings: number
  suggestions: number
  files_reviewed: number
  lines_changed: number
  tokens_used: number
  duration_ms: number
  categories: string
  created_at: number
}

export interface ActivityEventModel extends ReviewEventModel {
  platform: string
  owner: string
  repo: string
  author_username: string
  author_avatar_url: string
}

/** Unix seconds; `end` is not included. `timezone` is an IANA name. */
export interface DateWindow {
  start: number
  end: number
  timezone: string
}

export type ActivitySortKey =
  | "repo"
  | "pr_number"
  | "reviews"
  | "last_reviewed"
  | "avg_wait"
  | "avg_review"
  | "last_queued"
  | "comments"
  | "severity"

export interface ActivityQuery {
  dateWindow: DateWindow
  /** Counts from 1. */
  page: number
  /** PRs per page. */
  limit: number
  sort: ActivitySortKey
  direction: "asc" | "desc"
  repo?: string
  q?: string
}

/** One page of PRs. */
export interface ActivityResponse {
  /** PRs matching the query, across all pages. */
  total: number
  /** The latest review in the dates, one per PR. */
  events: ActivityEventModel[]
  repos: string[]
  /** Every PR on this page, in sorted order, completed ones included. */
  queue_prs: ActivityQueuePRModel[]
  /** Totals over the reviews in the dates. */
  review_summaries: ActivityReviewSummaryModel[]
}

export interface ActivityReviewSummaryModel {
  platform: string
  owner: string
  repo: string
  pr_number: number
  review_count: number
  avg_review_ms: number
  last_reviewed_at: number
  comments: number
  blockers: number
  warnings: number
  suggestions: number
  categories: string[]
}

export interface ActivityQueuePRModel {
  platform: string
  owner: string
  repo: string
  pr_number: number
  pr_title: string
  status: "Completed" | "Waiting" | "In-Flight"
  last_queued_at: number | null
  wait_rounds: number
  avg_wait_ms: number | null
  latest_review: ActivityEventModel | null
}

export interface ReviewQueueStatsModel {
  awaiting: number
  in_flight: number
  /** Covers the requested dates. The name predates the date picker. */
  avg_wait_ms_24h: number | null
}

export interface TimeSeriesPointModel {
  avg_review_ms: number | null
  avg_wait_ms: number | null
  date: string
  reviews: number
  comments: number
  blockers: number
  warnings: number
  suggestions: number
  lines_changed: number
  tokens_used: number
  categories: Record<string, number>
}

export interface ReviewCommentModel {
  id: number
  review_id: number
  path: string
  line: number
  severity: string
  category: string
  title: string
  body: string
  github_comment_id: number
  created_at: number
}

export interface PRReplyModel {
  id: number
  author: string
  author_avatar_url: string
  body: string
  comment_path: string
  comment_line: number
  in_reply_to_id: number
  created_at: number
}

export interface ActivityReviewModel extends ReviewEventModel {
  reviewed_paths: string[]
  comments: ReviewCommentModel[]
}

export interface ActivityDetailModel {
  platform: string
  owner: string
  repo: string
  pr_number: number
  pr_title: string
  pr_url: string
  author_username: string
  author_avatar_url: string
  reviews: ActivityReviewModel[]
  replies: PRReplyModel[]
}

export interface ReviewStatsModel {
  total_reviews: number
  total_comments: number
  total_blockers: number
  total_warnings: number
  total_suggestions: number
  total_files_reviewed: number
  total_lines_changed: number
  total_tokens: number
  avg_duration_ms: number
  categories: Record<string, number>
  avg_comments_per_pr: number
}

export interface OrgStatsModel {
  total_repos: number
  total_files: number
  total_edges: number | null
  total_groups: number | null
  review_stats: ReviewStatsModel
}

export interface ReviewContextModel {
  id: number
  title: string
  content: string
  created_at: number
  updated_at: number
}

export interface OverrideModel {
  source_repo: string
  target_repo: string
  status: string
  created_at: number
}

export interface CustomEdgeModel {
  id: number
  source_repo: string
  target_repo: string
  reason: string
  created_at: number
}

export interface RuleModel {
  id: number
  title: string
  content: string
  enabled: boolean
  created_at: number
  updated_at: number
}

// ── Git repository rules (read-only) ──

export interface RuleFreshness {
  status: "never" | "fresh" | "catching_up" | "stale" | "unavailable"
  reason: string
}

export interface RuleRepositorySummary {
  platform: string
  owner: string
  repo: string
  revision: string
  synced_at: number
  checked_at: number
  error: string
  freshness: RuleFreshness
  state: "git_only" | "preparing"
  cutover_revision: string
  cutover_at: number
  summary: {
    rule_files?: number
    linked_documents?: number
    rules?: number
    gaps?: number
  }
  unmatched: number
  inventory_error: string
}

export interface GitRule {
  id: string
  title: string
  section: string
  line: number
  text: string
  url: string
}

export interface GitRuleSource {
  path: string
  kind: "agents" | "import" | "reference"
  section: string
  line: number
  via: string[]
  url: string
  rules: GitRule[]
}

export interface GitRuleScope {
  scope: string
  label: string
  sources: GitRuleSource[]
}

export interface GitRuleLink {
  path: string
  line: number
  target: string
  kind: "illustrative" | "external" | "scope"
  resolved: string
  section: string
  url: string
}

export interface GitRuleGap {
  path: string
  line: number
  target: string
  reason: string
  detail: string
  description: string
  scopes: string[]
  url: string
}

export interface DashboardRuleMatch {
  kind: "global" | "repo"
  id: number
  title: string
  content: string
  status: "verified" | "scope_mismatch" | "beyond_budget" | "partial" | "missing"
  missing: string[]
  locations: {
    path: string
    line: number
    section: string
    scopes: string[]
    url: string
  }[]
}

export interface RuleRepositoryDetail extends RuleRepositorySummary {
  scopes: GitRuleScope[]
  links: GitRuleLink[]
  gaps: GitRuleGap[]
  inventory: {
    parity: boolean
    error: string
    revision: string
    matches: DashboardRuleMatch[]
  }
}

// ── Contributors ──

export interface ContributorListItem {
  id: number
  provider: string
  login: string
  display_name: string
  avatar_url: string
  is_bot: boolean
  prs_opened: number
  prs_merged: number
  commits: number
  reviews: number
  additions: number
  deletions: number
  last_active: number | null
  repos_touched: number
}

export interface HeatmapDay {
  day: string
  total: number
  commits: number
  prs_opened: number
  prs_merged: number
  reviews: number
}

export interface ContributorRepoBreakdown {
  owner: string
  repo: string
  commits: number
  prs_opened: number
  prs_merged: number
  reviews: number
}

export interface ReviewQuality {
  reviews: number
  blockers: number
  warnings: number
  suggestions: number
  feedback_accepted: number
  feedback_rejected: number
  accept_rate: number
}

export interface ContributorDetail {
  contributor: ContributorListItem
  heatmap: HeatmapDay[]
  repos: ContributorRepoBreakdown[]
  /** Null when a repository's reviews could not be read. */
  quality: ReviewQuality | null
}

export interface ContributionWindow {
  commits: number
  prs_opened: number
  prs_merged: number
  reviews: number
  additions: number
  contributors: number
}

export interface ContributorSummary {
  days: number
  current: ContributionWindow
  previous: ContributionWindow
}

export type ContributorSort = "commits" | "prs" | "reviews" | "recent" | "additions"
export type StatsPeriod = "day" | "week" | "month"

// ── Review insights ──

export interface ThroughputWindow {
  time_to_first_review_secs: number | null
  time_to_first_review_count: number
  time_to_merge_secs: number | null
  time_to_merge_count: number
}

export interface HealthComponent {
  key: string
  label: string
  score: number // 0–1
  detail: string
}

export interface ReviewSummary {
  days: number
  open_prs: number
  stale_prs: number
  awaiting_review: number
  merged: number
  approved_merged: number
  approvals: number
  rubber_stamps: number
  health_score: number | null
  health: HealthComponent[]
  current: ThroughputWindow
  previous: ThroughputWindow
}

export interface ReviewerStat {
  reviewer: string
  avatar_url: string
  pending: number
  reviews: number
  median_response_secs: number | null
  approvals: number
  rubber_stamps: number
  rubber_stamp_rate: number
}

export interface OpenPrReviewer {
  reviewer: string
  state: string
  requested: boolean
  responded: boolean
}

export interface OpenPr {
  owner: string
  repo: string
  number: number
  author: string
  title: string
  url: string
  draft: boolean
  created_at: number
  updated_at: number
  age_secs: number
  idle_secs: number
  reviewed: boolean
  stale: boolean
  status: string
  waiting_on: string[]
  reviewers: OpenPrReviewer[]
}


export interface AnchorModel {
  platform: string
  id: string
  owner: string
  repo: string
  symbol_kind: string
  qualified_name: string
  path: string
  resolution_status: string
  last_resolved_commit: string
  proposal_path: string
  proposal_qualified_name: string
  proposal_score: number
  proposal_reason: string
}

export interface RepoFreshnessModel {
  platform: string
  owner: string
  repo: string
  last_indexed: string | null
  commit: string
  file_count: number
  symbol_count: number
  pending_count: number
  dangling_count: number
}

export interface AnchorsResponse {
  repos: RepoFreshnessModel[]
  anchors: AnchorModel[]
}
