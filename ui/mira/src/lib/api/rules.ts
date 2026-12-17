import { deleteJson, fetchJson, patchJson, postJson, putJson } from "./http"
import type {
  LearnedRuleModel,
  OrgLearnedRuleModel,
  RuleModel,
  RuleRepositoryDetail,
  RuleRepositorySummary,
} from "./types"

// Learned rules (feedback and its approvals) and read-only repository rules.
export const rulesApi = {
  // Learned rules. status: "approved" | "pending" | "rejected" | "" (all)
  listLearnedRules: (status = "") =>
    fetchJson<OrgLearnedRuleModel[]>(
      status ? `/api/learned-rules?status=${encodeURIComponent(status)}` : `/api/learned-rules`
    ),

  listRepoLearnedRules: (owner: string, repo: string) =>
    fetchJson<LearnedRuleModel[]>(`/api/repos/${owner}/${repo}/learned-rules`),

  getLearnedRule: (owner: string, repo: string, id: number) =>
    fetchJson<OrgLearnedRuleModel>(`/api/learned-rules/${owner}/${repo}/${id}`),

  approveLearnedRule: (owner: string, repo: string, id: number) =>
    postJson<{ ok: boolean }>(
      `/api/learned-rules/${owner}/${repo}/${id}/approve`,
      {}
    ),

  rejectLearnedRule: (owner: string, repo: string, id: number) =>
    postJson<{ ok: boolean }>(
      `/api/learned-rules/${owner}/${repo}/${id}/reject`,
      {}
    ),

  setLearnedRuleActive: (
    owner: string,
    repo: string,
    id: number,
    active: boolean
  ) =>
    patchJson<{ ok: boolean }>(
      `/api/learned-rules/${owner}/${repo}/${id}/active`,
      { active }
    ),

  createLearnedRule: (
    owner: string,
    repo: string,
    body: { rule_text: string; category: string; path_pattern?: string }
  ) => postJson<LearnedRuleModel>(`/api/learned-rules/${owner}/${repo}`, body),

  updateLearnedRule: (
    owner: string,
    repo: string,
    id: number,
    body: { rule_text: string; category: string; path_pattern?: string }
  ) =>
    putJson<{ ok: boolean }>(`/api/learned-rules/${owner}/${repo}/${id}`, body),

  deleteLearnedRule: (owner: string, repo: string, id: number) =>
    deleteJson(`/api/learned-rules/${owner}/${repo}/${id}`),

  // Repository rules come from Git and are read-only here.
  listRuleRepositories: () =>
    fetchJson<RuleRepositorySummary[]>("/api/rules/repositories"),

  getRuleRepository: (owner: string, repo: string, platform = "github") =>
    fetchJson<RuleRepositoryDetail>(
      `/api/rules/repositories/${owner}/${repo}?platform=${encodeURIComponent(platform)}`
    ),

  // Dashboard rules that still apply to repositories in preparation (read-only).
  listGlobalRules: () => fetchJson<RuleModel[]>("/api/rules/global"),

  listRepoRules: (owner: string, repo: string) =>
    fetchJson<RuleModel[]>(`/api/repos/${owner}/${repo}/rules`),
}
