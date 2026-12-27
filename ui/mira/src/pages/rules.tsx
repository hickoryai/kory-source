import { BookOpen, Globe } from "lucide-react"
import { useMemo, useState } from "react"
import { useSearchParams } from "react-router"

import { EntryList, type EntrySource } from "@/components/dashboard/entry-list"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { api, type RepoListItem } from "@/lib/api"
import { useAsync, useDocumentTitle } from "@/lib/hooks"

const globalRules: EntrySource = {
  list: () => api.listGlobalRules(),
  create: (title, content) => api.createGlobalRule(title, content),
  update: (id, title, content) => api.updateGlobalRule(id, title, content),
  remove: (id) => api.deleteGlobalRule(id),
  toggle: (id) => api.toggleGlobalRule(id),
}

const repoRules = ({ owner, repo, platform }: RepoListItem): EntrySource => ({
  list: () => api.listRepoRules(owner, repo, platform),
  create: (title, content) => api.createRepoRule(owner, repo, title, content, platform),
  update: (id, title, content) =>
    api.updateRepoRule(owner, repo, id, title, content, platform),
  remove: (id) => api.deleteRepoRule(owner, repo, id, platform),
})

const placeholders = {
  titlePlaceholder: "Rule title (e.g. No raw SQL queries)",
  contentPlaceholder: "Rule description — tell Kory what to look for or avoid...",
}

const repoKey = (r: RepoListItem) => `${r.platform}:${r.owner}/${r.repo}`

export function RulesPage() {
  useDocumentTitle("Rules")
  const { data: repos, error } = useAsync(api.listRepos, [])
  // The URL holds the selection: ?repo=platform:owner/name, or owner/name.
  const [params, setParams] = useSearchParams()
  const wanted = params.get("repo")
  const platform = params.get("platform")
  const selected = repos?.find(
    (r) =>
      repoKey(r) === wanted ||
      (`${r.owner}/${r.repo}` === wanted && (!platform || r.platform === platform)),
  )
  const source = useMemo(() => (selected ? repoRules(selected) : null), [selected])
  const [lateWrites, setLateWrites] = useState(0)

  return (
    <div className="space-y-6 p-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Custom Rules</h1>
        <p className="text-sm text-muted-foreground">
          Define review rules that Kory follows when reviewing code. Global
          rules apply to all repos. Per-repo rules apply to a single repo.
        </p>
      </div>

      <EntryList
        source={globalRules}
        title="Global Rules"
        description="Apply to all repositories in your organization"
        empty="No global rules yet. Add one to enforce standards across all repos."
        icon={<Globe className="h-4 w-4" />}
        {...placeholders}
      />

      <EntryList
        key={selected ? repoKey(selected) : ""}
        source={source}
        title="Per-Repo Rules"
        description="Rules scoped to a specific repository"
        empty="No rules for this repo yet."
        icon={<BookOpen className="h-4 w-4" />}
        {...placeholders}
        refresh={lateWrites}
        onLateWrite={() => setLateWrites((n) => n + 1)}
        picker={
          <div className="mb-4 space-y-2">
            <Select
              value={selected ? repoKey(selected) : ""}
              onValueChange={(repo) => setParams({ repo })}
            >
              <SelectTrigger className="w-72" aria-label="Repository">
                <SelectValue placeholder="Select a repository..." />
              </SelectTrigger>
              <SelectContent>
                {(repos ?? []).map((r) => (
                  <SelectItem key={repoKey(r)} value={repoKey(r)}>
                    {r.owner}/{r.repo} ({r.platform})
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            {error ? (
              <p role="alert" className="text-sm text-destructive">
                Couldn't load repositories: {error}
              </p>
            ) : (
              repos &&
              !selected && (
                <p className="text-sm text-muted-foreground">
                  {wanted
                    ? `${wanted} is not a repository here. Select another one.`
                    : "Select a repository to manage its rules."}
                </p>
              )
            )}
          </div>
        }
      />
    </div>
  )
}
