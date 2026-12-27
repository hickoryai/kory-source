import { deleteJson, fetchJson, patchJson, postJson, putJson } from "./http"
import type { LearnedRuleModel, OrgLearnedRuleModel, RuleModel } from "./types"

// Custom rules (global + per-repo) and learned rules.
const platformQuery = (platform?: string) => platform ? `?platform=${encodeURIComponent(platform)}` : ""

export const rulesApi = {
  // Learned rules. status: "approved" | "pending" | "rejected" | "" (all)
  listLearnedRules: (status = "") =>
    fetchJson<OrgLearnedRuleModel[]>(
      status ? `/api/learned-rules?status=${encodeURIComponent(status)}` : `/api/learned-rules`
    ),

  listRepoLearnedRules: (owner: string, repo: string) =>
    fetchJson<LearnedRuleModel[]>(`/api/repos/${owner}/${repo}/learned-rules`),

  getLearnedRule: (owner: string, repo: string, id: number, platform?: string) =>
    fetchJson<OrgLearnedRuleModel>(`/api/learned-rules/${owner}/${repo}/${id}${platformQuery(platform)}`),

  approveLearnedRule: (owner: string, repo: string, id: number, platform?: string) =>
    postJson<{ ok: boolean }>(
      `/api/learned-rules/${owner}/${repo}/${id}/approve${platformQuery(platform)}`,
      {}
    ),

  rejectLearnedRule: (owner: string, repo: string, id: number, platform?: string) =>
    postJson<{ ok: boolean }>(
      `/api/learned-rules/${owner}/${repo}/${id}/reject${platformQuery(platform)}`,
      {}
    ),

  setLearnedRuleActive: (
    owner: string,
    repo: string,
    id: number,
    active: boolean,
    platform?: string,
  ) =>
    patchJson<{ ok: boolean }>(
      `/api/learned-rules/${owner}/${repo}/${id}/active${platformQuery(platform)}`,
      { active }
    ),

  createLearnedRule: (
    owner: string,
    repo: string,
    body: { rule_text: string; category: string; path_pattern?: string },
    platform?: string,
  ) => postJson<LearnedRuleModel>(`/api/learned-rules/${owner}/${repo}${platformQuery(platform)}`, body),

  updateLearnedRule: (
    owner: string,
    repo: string,
    id: number,
    body: { rule_text: string; category: string; path_pattern?: string },
    platform?: string,
  ) =>
    putJson<{ ok: boolean }>(`/api/learned-rules/${owner}/${repo}/${id}${platformQuery(platform)}`, body),

  deleteLearnedRule: (owner: string, repo: string, id: number, platform?: string) =>
    deleteJson(`/api/learned-rules/${owner}/${repo}/${id}${platformQuery(platform)}`),

  // Global rules
  listGlobalRules: () => fetchJson<RuleModel[]>("/api/rules/global"),

  createGlobalRule: (title: string, content: string) =>
    postJson<RuleModel>("/api/rules/global", { title, content }),

  updateGlobalRule: (id: number, title: string, content: string) =>
    putJson<RuleModel>(`/api/rules/global/${id}`, { title, content }),

  deleteGlobalRule: (id: number) => deleteJson(`/api/rules/global/${id}`),

  toggleGlobalRule: (id: number) =>
    patchJson<RuleModel>(`/api/rules/global/${id}/toggle`),

  // Per-repo rules
  listRepoRules: (owner: string, repo: string, platform?: string) =>
    fetchJson<RuleModel[]>(`/api/repos/${owner}/${repo}/rules${platformQuery(platform)}`),

  createRepoRule: (
    owner: string,
    repo: string,
    title: string,
    content: string,
    platform?: string
  ) =>
    postJson<RuleModel>(`/api/repos/${owner}/${repo}/rules${platformQuery(platform)}`, {
      title,
      content,
    }),

  updateRepoRule: (
    owner: string,
    repo: string,
    id: number,
    title: string,
    content: string,
    platform?: string
  ) =>
    putJson<RuleModel>(`/api/repos/${owner}/${repo}/rules/${id}${platformQuery(platform)}`, {
      title,
      content,
    }),

  deleteRepoRule: (owner: string, repo: string, id: number, platform?: string) =>
    deleteJson(`/api/repos/${owner}/${repo}/rules/${id}${platformQuery(platform)}`),
}
