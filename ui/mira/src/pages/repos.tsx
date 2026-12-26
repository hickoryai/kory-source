import { Loader2, Search } from "lucide-react"
import { useEffect, useRef, useState } from "react"
import { Link, useSearchParams } from "react-router"

import { Avatar, AvatarFallback } from "@/components/ui/avatar"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Skeleton } from "@/components/ui/skeleton"
import { api, type RepoListItem } from "@/lib/api"
import { useAuth } from "@/lib/auth"
import { useDocumentTitle } from "@/lib/hooks"
import { localDate } from "@/lib/local-time"

const repoKey = (repo: RepoListItem) => `${repo.platform}:${repo.owner}/${repo.repo}`

export function ReposPage() {
  useDocumentTitle("Repositories")
  const { user } = useAuth()
  const isAdmin = Boolean(user?.is_admin)
  const [repos, setRepos] = useState<RepoListItem[]>([])
  const [loading, setLoading] = useState(true)
  const [pending, setPending] = useState<string | null>(null)
  const [error, setError] = useState("")
  const requestVersion = useRef(0)
  const [searchParams] = useSearchParams()
  // Seed the filter from `?owner=` so breadcrumb links can pre-filter the list.
  const [search, setSearch] = useState(searchParams.get("owner") ?? "")

  useEffect(() => {
    const load = () => {
      const version = ++requestVersion.current
      api.listRepos(isAdmin)
        .then((result) => {
          if (version === requestVersion.current) setRepos(result)
        })
        .catch(() => {
          if (version === requestVersion.current) setError("Could not load repositories")
        })
        .finally(() => {
          if (version === requestVersion.current) setLoading(false)
        })
    }
    if (pending !== null) return
    load()
    const interval = setInterval(load, 5000)
    return () => {
      ++requestVersion.current
      clearInterval(interval)
    }
  }, [isAdmin, pending])

  async function toggleEnabled(record: RepoListItem) {
    ++requestVersion.current
    const key = repoKey(record)
    setPending(key)
    setError("")
    try {
      const { enabled } = await api.setRepoEnabled(record, !record.enabled)
      setRepos((current) =>
        current.map((repo) => repoKey(repo) === key ? { ...repo, enabled } : repo),
      )
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not update repository")
    } finally {
      setPending(null)
    }
  }

  const hasIndexing = repos.some((r) => r.enabled && r.status === "indexing")

  const filtered = repos.filter(
    (r) =>
      r.owner.toLowerCase().includes(search.toLowerCase()) ||
      r.repo.toLowerCase().includes(search.toLowerCase()),
  )

  return (
    <div className="space-y-6 p-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Repositories</h1>
        <p className="text-sm text-muted-foreground">
          All repositories and their indexing status
        </p>
      </div>

      {/* Indexing banner */}
      {hasIndexing && (
        <Card className="relative overflow-hidden border-primary/30 bg-primary/5">
          <div className="absolute inset-x-0 top-0 h-px bg-gradient-to-r from-transparent via-primary to-transparent [background-size:200%_100%] [animation:shimmer_2s_linear_infinite]" />
          <CardContent className="flex items-center gap-4 p-4">
            <div className="relative flex h-8 w-8 items-center justify-center">
              <div className="absolute inset-1 rounded-full border-2 border-primary/40 border-t-primary [animation:spin_1s_linear_infinite]" />
            </div>
            <p className="text-sm font-medium">Indexing in progress...</p>
          </CardContent>
        </Card>
      )}

      <div className="relative max-w-sm">
        <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
        <Input
          placeholder="Search repositories..."
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          className="pl-9"
        />
      </div>

      {error && <p className="text-sm text-destructive" role="alert">{error}</p>}

      <Card>
        <CardHeader>
          <CardTitle>
            {loading ? (
              <Skeleton className="h-6 w-32" />
            ) : (
              `${filtered.length} repositories`
            )}
          </CardTitle>
          <CardDescription>Click a repository to view details</CardDescription>
        </CardHeader>
        <CardContent>
          {loading ? (
            <div className="space-y-4">
              {Array.from({ length: 5 }).map((_, i) => (
                <div key={i} className="flex items-center">
                  <Skeleton className="h-9 w-9 rounded-full" />
                  <div className="ml-4 space-y-2">
                    <Skeleton className="h-4 w-40" />
                    <Skeleton className="h-3 w-24" />
                  </div>
                  <Skeleton className="ml-auto h-5 w-16" />
                </div>
              ))}
            </div>
          ) : filtered.length > 0 ? (
            <div className="space-y-4">
              {filtered.map((r) => {
                const key = repoKey(r)
                const initials = r.repo
                  .split("-")
                  .map((w) => w[0])
                  .join("")
                  .toUpperCase()
                  .slice(0, 2)

                return (
                  <div key={key} className="flex items-center">
                    <Avatar className="h-9 w-9">
                      <AvatarFallback>{initials}</AvatarFallback>
                    </Avatar>
                    <div className="ml-4 space-y-1">
                      <p className="text-sm font-medium leading-none">
                        {r.enabled ? (
                          <Link to={`/repos/${r.owner}/${r.repo}?platform=${encodeURIComponent(r.platform)}`}>
                            {r.repo}
                          </Link>
                        ) : r.repo}
                      </p>
                      <p className="text-sm text-muted-foreground">{r.owner} · {r.platform}</p>
                      <p className="text-xs text-muted-foreground">
                        {r.last_indexed ? `Indexed ${localDate(r.last_indexed)}` : "Not indexed"}
                      </p>
                    </div>
                    <div className="ml-auto flex items-center gap-2">
                      {r.enabled ? <StatusBadge status={r.status} error={r.error} /> : (
                        <Badge variant="outline">Disabled</Badge>
                      )}
                      {r.enabled && r.status === "ready" && (
                        <span className="text-sm font-medium">
                          {r.file_count} files
                        </span>
                      )}
                      {isAdmin && (
                        <Button
                          type="button"
                          variant={r.enabled ? "secondary" : "outline"}
                          size="sm"
                          role="switch"
                          aria-checked={r.enabled}
                          aria-label={`Enable ${r.platform} repository ${r.owner}/${r.repo}`}
                          disabled={pending !== null}
                          onClick={() => void toggleEnabled(r)}
                        >
                          {r.enabled ? "On" : "Off"}
                        </Button>
                      )}
                    </div>
                  </div>
                )
              })}
            </div>
          ) : (
            <p className="text-sm text-muted-foreground">
              No repositories found.
            </p>
          )}
        </CardContent>
      </Card>
    </div>
  )
}

function StatusBadge({ status, error }: { status: string; error?: string }) {
  switch (status) {
    case "indexing":
      return (
        <Badge variant="secondary" className="gap-1">
          <Loader2 className="h-3 w-3 animate-spin" />
          Indexing
        </Badge>
      )
    case "ready":
      return null
    case "empty":
      return (
        <Badge variant="outline" className="text-muted-foreground" title={error}>
          Empty
        </Badge>
      )
    case "failed":
      return (
        <Badge variant="destructive" title={error}>
          Failed
        </Badge>
      )
    default:
      return (
        <Badge variant="outline" className="text-muted-foreground">
          Pending
        </Badge>
      )
  }
}
