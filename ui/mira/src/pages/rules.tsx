import {
  AlertTriangle,
  BookOpen,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  FileText,
  FolderTree,
  GitBranch,
} from "lucide-react"
import { useMemo, useState } from "react"
import { useSearchParams } from "react-router"

import { Badge } from "@/components/ui/badge"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import {
  api,
  type DashboardRuleMatch,
  type GitRuleSource,
  type RuleFreshness,
  type RuleRepositoryDetail,
  type RuleRepositorySummary,
} from "@/lib/api"
import { useAsync, useDocumentTitle } from "@/lib/hooks"
import { cn } from "@/lib/utils"

// Read-only browser for the rules merged on each repository's default branch.
// Rules are edited in Git (AGENTS.md); nothing on this page writes.

const FRESHNESS_LABEL: Record<RuleFreshness["status"], string> = {
  fresh: "Up to date",
  catching_up: "Catching up",
  stale: "Stale",
  never: "Not synced",
  unavailable: "Unavailable",
}

const MATCH_LABEL: Record<DashboardRuleMatch["status"], string> = {
  verified: "In Git",
  scope_mismatch: "Only in a folder",
  beyond_budget: "Past the rule budget",
  partial: "Partly in Git",
  missing: "Not in Git",
}

function repoKey(r: { platform: string; owner: string; repo: string }) {
  return `${r.platform}:${r.owner}/${r.repo}`
}

function shortSha(sha: string) {
  return sha ? sha.slice(0, 7) : ""
}

function ago(seconds: number): string {
  if (!seconds) return "never"
  const mins = Math.floor((Date.now() / 1000 - seconds) / 60)
  if (mins < 1) return "just now"
  if (mins < 60) return `${mins} min ago`
  const hours = Math.floor(mins / 60)
  if (hours < 48) return `${hours} h ago`
  return `${Math.floor(hours / 24)} days ago`
}

function FreshnessBadge({ freshness }: { freshness: RuleFreshness }) {
  const bad = freshness.status === "stale" || freshness.status === "unavailable"
  return (
    <Badge
      variant={
        bad
          ? "destructive"
          : freshness.status === "fresh"
            ? "secondary"
            : "outline"
      }
      title={freshness.reason}
    >
      {FRESHNESS_LABEL[freshness.status] ?? freshness.status}
    </Badge>
  )
}

function StateBadge({ summary }: { summary: RuleRepositorySummary }) {
  if (summary.state === "git_only") {
    return <Badge variant="secondary">Git rules only</Badge>
  }
  return (
    <Badge
      variant="outline"
      title="Dashboard rules still apply until each one is in Git"
    >
      Preparing
      {summary.unmatched > 0 ? ` · ${summary.unmatched} not in Git` : ""}
    </Badge>
  )
}

function sourceLabel(source: GitRuleSource): string {
  if (source.kind === "agents") return "Rule file"
  if (source.kind === "import") return "Imported"
  return "Linked document"
}

function SourceCard({ source }: { source: GitRuleSource }) {
  const [open, setOpen] = useState(source.kind === "agents")
  const [expanded, setExpanded] = useState<string | null>(null)
  return (
    <div className="rounded-lg border">
      <button
        type="button"
        className="flex w-full items-center gap-2 px-3 py-2 text-left"
        onClick={() => setOpen(!open)}
        aria-expanded={open}
      >
        {open ? (
          <ChevronDown className="h-4 w-4 shrink-0" />
        ) : (
          <ChevronRight className="h-4 w-4 shrink-0" />
        )}
        <FileText className="h-4 w-4 shrink-0 text-muted-foreground" />
        <span className="truncate font-mono text-sm">
          {source.path}
          {source.section ? ` § ${source.section}` : ""}
        </span>
        <Badge variant="outline" className="ml-auto shrink-0">
          {sourceLabel(source)}
        </Badge>
        <span className="shrink-0 text-xs text-muted-foreground tabular-nums">
          {source.rules.length} rules
        </span>
      </button>
      {open && (
        <div className="space-y-2 border-t px-3 py-2">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
            {source.url && (
              <a
                href={source.url}
                target="_blank"
                rel="noreferrer"
                className="inline-flex items-center gap-1 underline-offset-4 hover:underline"
              >
                Open in Git <ExternalLink className="h-3 w-3" />
              </a>
            )}
            {source.via.length > 0 && (
              <span>Required by {source.via.join(", ")}</span>
            )}
          </div>
          <ul className="divide-y">
            {source.rules.map((rule) => (
              <li key={`${rule.id}-${rule.line}`} className="py-2">
                <button
                  type="button"
                  className="flex w-full items-start gap-2 text-left"
                  onClick={() =>
                    setExpanded(expanded === rule.id ? null : rule.id)
                  }
                  aria-expanded={expanded === rule.id}
                >
                  <span className="min-w-0 flex-1">
                    <span className="block text-sm">{rule.title}</span>
                    {rule.section && (
                      <span className="block text-xs text-muted-foreground">
                        {rule.section}
                      </span>
                    )}
                  </span>
                  <a
                    href={rule.url}
                    target="_blank"
                    rel="noreferrer"
                    onClick={(e) => e.stopPropagation()}
                    className="shrink-0 font-mono text-xs text-muted-foreground underline-offset-4 hover:underline"
                  >
                    line {rule.line}
                  </a>
                </button>
                {expanded === rule.id && (
                  <pre className="mt-2 rounded bg-muted p-2 text-xs whitespace-pre-wrap">
                    {rule.text}
                  </pre>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  )
}

function ScopeTree({ detail }: { detail: RuleRepositoryDetail }) {
  if (detail.scopes.length === 0) {
    return (
      <p className="text-sm text-muted-foreground">
        {detail.revision
          ? "No AGENTS.md files on the default branch."
          : "No rules synced yet."}
      </p>
    )
  }
  return (
    <div className="space-y-4">
      {detail.scopes.map((scope) => {
        const depth = scope.scope ? scope.scope.split("/").length : 0
        return (
          <section
            key={scope.scope || "(root)"}
            style={{ marginLeft: `${Math.min(depth, 6) * 1}rem` }}
            className="space-y-2"
          >
            <h3 className="flex items-center gap-2 text-sm font-medium">
              <FolderTree className="h-4 w-4 text-muted-foreground" />
              Applies to {scope.label}
            </h3>
            {scope.sources.map((source) => (
              <SourceCard
                key={`${source.path}#${source.section}`}
                source={source}
              />
            ))}
          </section>
        )
      })}
    </div>
  )
}

function NotRead({ detail }: { detail: RuleRepositoryDetail }) {
  const [showLinks, setShowLinks] = useState(false)
  const notFollowed = detail.links.filter((l) => l.kind !== "scope")
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <AlertTriangle className="h-4 w-4" /> Not read
        </CardTitle>
        <CardDescription>
          What the rule files point to but reviews do not read. Links inside a
          linked document are followed one level only, and each linked document
          is read up to a size cap.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        {detail.gaps.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            Every rule file and required document was read in full.
          </p>
        ) : (
          <ul className="space-y-1 text-sm">
            {detail.gaps.map((gap) => (
              <li key={`${gap.path}:${gap.line}:${gap.target}:${gap.reason}`}>
                {gap.url ? (
                  <a
                    href={gap.url}
                    target="_blank"
                    rel="noreferrer"
                    className="underline-offset-4 hover:underline"
                  >
                    {gap.description}
                  </a>
                ) : (
                  gap.description
                )}
              </li>
            ))}
          </ul>
        )}
        {notFollowed.length > 0 && (
          <div>
            <button
              type="button"
              className="flex items-center gap-1 text-sm text-muted-foreground"
              onClick={() => setShowLinks(!showLinks)}
              aria-expanded={showLinks}
            >
              {showLinks ? (
                <ChevronDown className="h-4 w-4" />
              ) : (
                <ChevronRight className="h-4 w-4" />
              )}
              {notFollowed.length} links read as examples, not instructions
            </button>
            {showLinks && (
              <ul className="mt-2 space-y-1 text-xs text-muted-foreground">
                {notFollowed.map((link) => (
                  <li key={`${link.path}:${link.line}:${link.target}`}>
                    <a
                      href={link.url}
                      target="_blank"
                      rel="noreferrer"
                      className="font-mono underline-offset-4 hover:underline"
                    >
                      {link.path}:{link.line}
                    </a>{" "}
                    → {link.resolved || link.target}
                    {link.kind === "external"
                      ? " (outside the repository)"
                      : ""}
                  </li>
                ))}
              </ul>
            )}
          </div>
        )}
      </CardContent>
    </Card>
  )
}

function Inventory({ detail }: { detail: RuleRepositoryDetail }) {
  const matches = detail.inventory.matches
  const unmatched = matches.filter((m) => m.status !== "verified")
  const gitOnly = detail.state === "git_only"
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">Dashboard rules</CardTitle>
        <CardDescription>
          {gitOnly
            ? `This repository switched to Git rules only at ${shortSha(detail.cutover_revision)} (${ago(detail.cutover_at)}). Dashboard rules no longer apply to its reviews.`
            : "Global and repository rules from the dashboard still apply to this repository's reviews. It switches to Git rules only once every one below is in a whole-repository Git rule. A rule found only in a folder's AGENTS.md does not count."}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        {detail.inventory.error && (
          <p className="text-sm text-destructive">{detail.inventory.error}</p>
        )}
        {matches.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            No active dashboard rules.
          </p>
        ) : (
          <ul className="divide-y">
            {(gitOnly
              ? matches
              : [
                  ...unmatched,
                  ...matches.filter((m) => m.status === "verified"),
                ]
            ).map((m) => (
              <li key={`${m.kind}-${m.id}`} className="space-y-1 py-2">
                <div className="flex items-center gap-2">
                  <Badge variant="outline">
                    {m.kind === "global" ? "Global" : "Repository"}
                  </Badge>
                  <span className="text-sm font-medium">{m.title}</span>
                  <Badge
                    variant={
                      m.status === "verified" ? "secondary" : "destructive"
                    }
                    className="ml-auto"
                  >
                    {MATCH_LABEL[m.status] ?? m.status}
                  </Badge>
                </div>
                {m.locations.length > 0 && (
                  <p className="text-xs text-muted-foreground">
                    {m.status === "verified" ? "Found at " : "Seen at "}
                    {m.locations.map((loc, i) => (
                      <span key={`${loc.path}:${loc.line}`}>
                        {i > 0 && ", "}
                        <a
                          href={loc.url}
                          target="_blank"
                          rel="noreferrer"
                          className="font-mono underline-offset-4 hover:underline"
                        >
                          {loc.path}:{loc.line}
                        </a>
                        {loc.scopes.some((s) => s !== "") &&
                          ` (files under ${loc.scopes.filter((s) => s).join(", ")}/)`}
                      </span>
                    ))}
                  </p>
                )}
                {m.status !== "verified" && m.missing.length > 0 && (
                  <p className="text-xs text-muted-foreground">
                    Not found in whole-repository Git rules:{" "}
                    {m.missing.map((s) => `“${s}”`).join(" ")}
                  </p>
                )}
              </li>
            ))}
          </ul>
        )}
      </CardContent>
    </Card>
  )
}

function RepositoryDetail({ summary }: { summary: RuleRepositorySummary }) {
  const {
    data: detail,
    loading,
    error,
  } = useAsync(
    () => api.getRuleRepository(summary.owner, summary.repo, summary.platform),
    [summary.platform, summary.owner, summary.repo]
  )
  if (loading) {
    return <p className="text-sm text-muted-foreground">Loading rules…</p>
  }
  if (error || !detail) {
    return (
      <p className="text-sm text-destructive">
        Couldn't load rules: {error ?? "unknown error"}
      </p>
    )
  }
  const revisionUrl = detail.scopes[0]?.sources[0]?.url
    ? detail.scopes[0].sources[0].url.replace(
        /\/blob\/([^/]+)\/.*$/,
        "/tree/$1"
      )
    : ""
  return (
    <div className="space-y-4">
      <Card>
        <CardHeader>
          <CardTitle className="flex flex-wrap items-center gap-2">
            {detail.owner}/{detail.repo}
            <FreshnessBadge freshness={detail.freshness} />
            <StateBadge summary={detail} />
          </CardTitle>
          <CardDescription className="space-y-1">
            <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
              <span className="inline-flex items-center gap-1">
                <GitBranch className="h-3 w-3" />
                {detail.revision ? (
                  revisionUrl ? (
                    <a
                      href={revisionUrl}
                      target="_blank"
                      rel="noreferrer"
                      className="font-mono underline-offset-4 hover:underline"
                    >
                      {shortSha(detail.revision)}
                    </a>
                  ) : (
                    <span className="font-mono">
                      {shortSha(detail.revision)}
                    </span>
                  )
                ) : (
                  "no revision"
                )}
              </span>
              <span>Synced {ago(detail.synced_at)}</span>
              <span>Checked {ago(detail.checked_at)}</span>
            </span>
            <span className="block">{detail.freshness.reason}</span>
          </CardDescription>
        </CardHeader>
        <CardContent>
          <ScopeTree detail={detail} />
        </CardContent>
      </Card>
      <NotRead detail={detail} />
      <Inventory detail={detail} />
    </div>
  )
}

export function RulesPage() {
  useDocumentTitle("Rules")
  const [params, setParams] = useSearchParams()
  const { data: repos, loading, error } = useAsync(api.listRuleRepositories, [])
  const wanted = params.get("repo") ?? ""
  const selected = useMemo(() => {
    if (!repos || repos.length === 0) return null
    return (
      repos.find(
        (r) => repoKey(r) === wanted || `${r.owner}/${r.repo}` === wanted
      ) ?? repos[0]
    )
  }, [repos, wanted])

  return (
    <div className="space-y-6 p-6">
      <div>
        <h1 className="flex items-center gap-2 text-2xl font-semibold tracking-tight">
          <BookOpen className="h-6 w-6" /> Rules
        </h1>
        <p className="text-sm text-muted-foreground">
          The rules merged on each repository's default branch: the root
          AGENTS.md, every AGENTS.md in a folder, and the documents they tell
          readers to follow. Reviews use the same rules. To change a rule, edit
          it in Git and merge the change.
        </p>
      </div>
      {loading ? (
        <p className="text-sm text-muted-foreground">Loading repositories…</p>
      ) : error ? (
        <p className="text-sm text-destructive">
          Couldn't load repositories: {error}
        </p>
      ) : !repos || repos.length === 0 ? (
        <p className="text-sm text-muted-foreground">
          No repositories are registered yet.
        </p>
      ) : (
        <div className="grid gap-6 lg:grid-cols-[18rem_1fr]">
          <nav aria-label="Repositories" className="space-y-1">
            {repos.map((r) => {
              const active =
                selected !== null && repoKey(r) === repoKey(selected)
              return (
                <button
                  key={repoKey(r)}
                  type="button"
                  onClick={() => setParams({ repo: repoKey(r) })}
                  className={cn(
                    "w-full rounded-md border px-3 py-2 text-left",
                    active ? "border-primary bg-muted" : "hover:bg-muted/50"
                  )}
                  aria-current={active ? "page" : undefined}
                >
                  <span className="block truncate text-sm font-medium">
                    {r.owner}/{r.repo}
                  </span>
                  <span className="mt-1 flex flex-wrap items-center gap-1">
                    <FreshnessBadge freshness={r.freshness} />
                    <StateBadge summary={r} />
                  </span>
                  <span className="mt-1 block text-xs text-muted-foreground tabular-nums">
                    {r.summary.rule_files ?? 0} rule files ·{" "}
                    {r.summary.rules ?? 0} rules
                    {r.summary.gaps ? ` · ${r.summary.gaps} not read` : ""}
                  </span>
                </button>
              )
            })}
          </nav>
          {selected && <RepositoryDetail summary={selected} />}
        </div>
      )}
    </div>
  )
}
