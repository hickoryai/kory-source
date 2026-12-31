import { useEffect, useRef, useState } from "react"
import { useNavigate, useParams } from "react-router"
import { Bot, CircleHelp, UserRound } from "lucide-react"

import {
  DecisionDetail,
  DecisionTitle,
  ScopePill,
  StatusPill,
} from "@/components/dashboard/decision-detail"
import { Button } from "@/components/ui/button"
import { Card } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { processMapApi } from "@/lib/api/process-map"
import { registryApi, type DecisionQuery, type RegistryObject } from "@/lib/api/registry"
import { useAuth } from "@/lib/auth"
import {
  SCOPE_LABELS,
  STATUS_LABELS,
  decidedAt,
  previewOf,
  decisionDate,
  shortRepo,
} from "@/lib/decision-format"
import { decisionPath, workPath } from "@/lib/decision-links"
import { useAsync, useDocumentTitle } from "@/lib/hooks"
import { cn } from "@/lib/utils"
import { whoOf, type Who } from "@/lib/who"

import { JobPill, MapSection } from "./decision-jobs"
import { DecisionNotices } from "./decision-notices"
import { DecisionScopeReview } from "./decision-scope-review"

// Kory Source Decisions page (fork-owned; see FORK.md). One searchable list of
// every decision, with who decided each.

const PAGE_SIZE = 50
const ALL = "all"

const STATUS_OPTIONS = [
  ...Object.entries(STATUS_LABELS).map(([value, label]) => ({ value, label })),
  { value: ALL, label: "Any status" },
]
const SCOPE_OPTIONS = [
  { value: ALL, label: "Any scope" },
  ...Object.entries(SCOPE_LABELS).map(([value, label]) => ({ value, label })),
]
// The Bot filter matches the Bot column; its values are the API's `who` filter.
const BOT_OPTIONS = [
  { value: ALL, label: "Anyone" },
  { value: "agent", label: "Yes (bots)" },
  { value: "person", label: "No (people)" },
  { value: "unknown", label: "Unknown" },
]

/** Bot yes/no for the Bot column; an author nobody recorded is neither. */
const BOT_LABELS: Record<Who["kind"], string> = { agent: "Yes", person: "No", unknown: "Unknown" }

/** A bot or human profile icon, or a question mark when the author is unknown. */
function ProfileIcon({ who }: { who: Who }) {
  const Icon = who.kind === "agent" ? Bot : who.kind === "person" ? UserRound : CircleHelp
  const label = who.kind === "agent" ? "Bot" : who.kind === "person" ? "Person" : "Unknown author"
  return (
    <span
      role="img"
      aria-label={label}
      title={label}
      className={cn(
        "grid size-6 shrink-0 place-items-center rounded-full",
        who.kind === "agent" && "bg-violet-100 text-violet-700 dark:bg-violet-950 dark:text-violet-300",
        who.kind === "person" && "bg-sky-100 text-sky-700 dark:bg-sky-950 dark:text-sky-300",
        who.kind === "unknown" && "bg-muted text-muted-foreground",
      )}
    >
      <Icon className="size-3.5" aria-hidden />
    </span>
  )
}

function BotCell({ who }: { who: Who }) {
  return (
    <span className="inline-flex items-center gap-1.5 whitespace-nowrap">
      <ProfileIcon who={who} />
      <span className={cn(who.kind === "unknown" && "text-muted-foreground")}>{BOT_LABELS[who.kind]}</span>
    </span>
  )
}

function AuthorCell({ who }: { who: Who }) {
  return <span className={cn(who.kind === "unknown" && "text-muted-foreground")}>{who.name}</span>
}

function metaLine(obj: RegistryObject): string {
  const parts = [obj.id]
  if (obj.repo) parts.push(shortRepo(obj.repo))
  else if (obj.scope === "org") parts.push("all repos")
  if (obj.concepts && obj.concepts.length > 0) parts.push(`concept: ${obj.concepts.join(", ")}`)
  return parts.join(" · ")
}

/** One page of the list, with the offset of the rows it holds. */
type DecisionPage = Awaited<ReturnType<typeof registryApi.decisions>> & {
  offset: number
  /** The account the rows were read for. */
  userId: number | null
}

const count = (n: number | undefined) => (n ?? 0).toLocaleString("en-US")

function Tile({
  value,
  label,
  failed,
  onClick,
}: {
  value: number | undefined
  label: string
  failed: boolean
  onClick?: () => void
}) {
  const body = (
    <>
      <b className="block text-xl font-semibold">{value !== undefined ? count(value) : failed ? "—" : "…"}</b>
      <span className="text-xs text-muted-foreground">{label}</span>
    </>
  )
  const box = "rounded-lg border bg-card px-3 py-2.5 text-left"
  return onClick ? (
    <button type="button" onClick={onClick} className={cn(box, "hover:bg-muted")}>
      {body}
    </button>
  ) : (
    <div className={box}>{body}</div>
  )
}

function FilterSelect({
  value,
  onChange,
  options,
  label,
  className,
}: {
  value: string
  onChange: (value: string) => void
  options: { value: string; label: string }[]
  label: string
  className?: string
}) {
  return (
    <Select value={value} onValueChange={onChange}>
      <SelectTrigger aria-label={label} className={cn("min-w-0 flex-[1_1_45%] md:flex-none", className)}>
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        {options.map((o) => (
          <SelectItem key={o.value} value={o.value}>
            {o.label}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}

export function DecisionsPage() {
  useDocumentTitle("Decisions")
  const { user } = useAuth()
  const isAdmin = Boolean(user?.is_admin)
  const userId = user?.id ?? null
  const { objectId: routeId } = useParams()
  const navigate = useNavigate()

  const [text, setText] = useState("")
  const [q, setQ] = useState("")
  const [status, setStatus] = useState("recorded")
  const [who, setWho] = useState(ALL)
  const [scope, setScope] = useState(ALL)
  const [repo, setRepo] = useState(ALL)
  const [job, setJob] = useState(ALL)
  const [picked, setPicked] = useState<{ id: string; title: string } | null>(null)
  const [offset, setOffset] = useState(0)
  const [refreshKey, setRefreshKey] = useState(0)
  // The job chosen belongs to the account that chose it. When the signed-in account
  // changes, clear it during render so a stale job is never shown or sent.
  const [jobUser, setJobUser] = useState(userId)
  if (jobUser !== userId) {
    setJobUser(userId)
    setJob(ALL)
    setPicked(null)
    setOffset(0)
  }
  // /decisions/<id> opens the page with that record in the detail panel.
  const selectedId = routeId ?? null

  // A link from before records had their own tables names an old ``reg_`` id;
  // move to the record's current address (work has its own page).
  useEffect(() => {
    if (!routeId?.startsWith("reg_")) return
    let live = true
    registryApi
      .detail(routeId)
      .then((obj) => {
        if (!live) return
        if (obj.kind === "work") navigate(workPath(obj), { replace: true })
        else if (obj.id !== routeId) navigate(decisionPath(obj.id), { replace: true })
      })
      .catch(() => undefined)
    return () => {
      live = false
    }
  }, [routeId, navigate])
  const detailRef = useRef<HTMLDivElement>(null)

  // Search as the person types, without a request per keystroke.
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setQ(text.trim())
      setOffset(0)
    }, 300)
    return () => window.clearTimeout(timer)
  }, [text])

  // The map controls exist only where a map is imported; with none the page is as it was.
  const maps = useAsync(() => processMapApi.list().catch(() => []), [])
  const hasMap = (maps.data?.length ?? 0) > 0
  const query: DecisionQuery = {
    q,
    status: status === ALL ? undefined : status,
    who: who === ALL ? undefined : (who as DecisionQuery["who"]),
    scope: scope === ALL ? undefined : (scope as DecisionQuery["scope"]),
    repo: repo === ALL ? undefined : repo,
    job: hasMap && job !== ALL ? job : undefined,
    limit: PAGE_SIZE,
    offset,
  }
  const counts = useAsync(() => registryApi.decisionCounts(), [refreshKey])
  // Identifies the newest page request, so a stale one cannot move the offset.
  const pageRun = useRef(0)
  // The page a step back already fetched, reused when the offset change re-runs the query.
  const steppedBack = useRef<{ key: string; page: DecisionPage } | null>(null)
  const page = useAsync(async () => {
    const run = ++pageRun.current
    const key = JSON.stringify([q, status, who, scope, repo, job, hasMap, offset, refreshKey, userId])
    const stepped = steppedBack.current
    steppedBack.current = null
    if (stepped && stepped.key === key) return stepped.page
    const result = await registryApi.decisions(query)
    // An action can empty the page being shown (e.g. retiring its only row).
    // Step back to the last page that still has records instead.
    if (result.items.length === 0 && offset > 0 && result.total > 0) {
      const lastStart = Math.floor((result.total - 1) / PAGE_SIZE) * PAGE_SIZE
      const back = await registryApi.decisions({ ...query, offset: lastStart })
      const shownPage = { ...back, offset: lastStart, userId }
      // Move the offset too, so later confirm or retire refreshes
      // fetch this page directly instead of the emptied one first.
      if (run === pageRun.current && lastStart !== offset) {
        steppedBack.current = {
          key: JSON.stringify([q, status, who, scope, repo, job, hasMap, lastStart, refreshKey, userId]),
          page: shownPage,
        }
        setOffset(lastStart)
      }
      return shownPage
    }
    return { ...result, offset: result.items.length === 0 ? 0 : offset, userId }
  }, [q, status, who, scope, repo, job, hasMap, offset, refreshKey, userId])

  // Rows read for an account other than the one signed in now are not shown.
  const rowsCurrent = page.data?.userId === (user?.id ?? null)
  const items = rowsCurrent ? (page.data?.items ?? []) : []
  const total = page.data?.total ?? 0
  // The offset of the rows on screen, which can trail `offset` after a step back.
  const shown = page.data?.offset ?? offset
  const activeId = selectedId ?? items[0]?.id ?? null
  const activeRow = items.find((obj) => obj.id === activeId)

  // The jobs of the decisions on screen, read once per page (plus the open one).
  const lookup = hasMap ? [...new Set([...items.map((o) => o.id), ...(activeId ? [activeId] : [])])] : []
  const lookupKey = lookup.join(",")
  const jobsRun = useAsync(
    async () => ({
      key: lookupKey,
      userId,
      jobs: lookup.length ? await registryApi.decisionJobs(lookup) : {},
    }),
    [lookupKey, refreshKey, userId],
  )
  // Only a lookup made for this page and this account counts; an id the map omits is on no job.
  const jobsCurrent =
    jobsRun.data?.key === lookupKey && jobsRun.data.userId === userId ? jobsRun.data : undefined
  const jobsOf = (id: string) => (jobsCurrent ? (jobsCurrent.jobs[id] ?? []) : undefined)
  // The jobs on this page, plus the chosen one so it stays listed when the page changes.
  const choices = new Map<string, string>()
  if (picked) choices.set(picked.id, picked.title)
  for (const list of Object.values(jobsCurrent?.jobs ?? {}))
    for (const j of list) choices.set(j.job.id, j.job.title)
  const jobChoices = [...choices].map(([value, label]) => ({ value, label }))
  const chooseJob = (value: string) => {
    const hit = jobChoices.find((o) => o.value === value)
    setPicked(hit ? { id: hit.value, title: hit.label } : null)
    filter(setJob)(value)
  }
  const jobOptions = [
    { value: ALL, label: "Any job" },
    { value: "on", label: "On a job" },
    { value: "off", label: "Not on a job yet" },
    ...jobChoices,
  ]

  const filter = (setter: (value: string) => void) => (value: string) => {
    setter(value)
    setOffset(0)
  }

  const open = (id: string) => {
    navigate(decisionPath(id), { replace: true })
    // Below xl the panel sits below the list (it is sticky only beside it); bring it into view.
    if (detailRef.current && window.getComputedStyle(detailRef.current).position !== "sticky") {
      window.setTimeout(() => detailRef.current?.scrollIntoView({ behavior: "smooth" }), 0)
    }
  }

  const refresh = () => setRefreshKey((key) => key + 1)
  const repos = counts.data?.repos ?? []
  const first = items.length === 0 ? 0 : shown + 1
  const last = shown + items.length

  return (
    <div className="space-y-4 p-4 md:p-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Decisions</h1>
        <p className="text-sm text-muted-foreground">
          Every decision in Kory Source. Who made it, when, and whether it still holds.
        </p>
      </div>

      <DecisionNotices />
      <DecisionScopeReview />

      <div className={cn("grid grid-cols-2 gap-2.5", hasMap ? "md:grid-cols-3 xl:grid-cols-6" : "md:grid-cols-4")}>
        <Tile failed={Boolean(counts.error)} value={counts.data?.recorded} label="Live" />
        <Tile failed={Boolean(counts.error)} value={counts.data?.by_agent} label="Said by an agent" />
        <Tile failed={Boolean(counts.error)} value={counts.data?.superseded} label="Superseded" />
        <Tile failed={Boolean(counts.error)} value={counts.data?.open_conflicts} label="Open conflicts" />
        {hasMap && (
          <>
            <Tile
              failed={Boolean(counts.error)}
              value={counts.data?.on_job}
              label="On a job"
              onClick={() => filter(setJob)("on")}
            />
            <Tile
              failed={Boolean(counts.error)}
              value={counts.data?.off_job}
              label="Not on a job yet"
              onClick={() => filter(setJob)("off")}
            />
          </>
        )}
      </div>

      <div className="flex flex-wrap gap-2">
        <Input
          value={text}
          onChange={(e) => setText(e.target.value)}
          placeholder="Search titles and text — e.g. review confidence ready"
          aria-label="Search decisions"
          className="min-w-0 flex-[1_1_260px]"
        />
        <FilterSelect label="Status" value={status} onChange={filter(setStatus)} options={STATUS_OPTIONS} />
        <FilterSelect label="Bot" value={who} onChange={filter(setWho)} options={BOT_OPTIONS} />
        <FilterSelect label="Scope" value={scope} onChange={filter(setScope)} options={SCOPE_OPTIONS} />
        <FilterSelect
          label="Repository"
          value={repo}
          onChange={filter(setRepo)}
          options={[{ value: ALL, label: "All repos" }, ...repos.map((r) => ({ value: r, label: r }))]}
          className="md:max-w-64"
        />
        {hasMap && <FilterSelect label="Job" value={job} onChange={chooseJob} options={jobOptions} className="md:max-w-64" />}
      </div>

      <div className="grid items-start gap-3.5 xl:grid-cols-[minmax(0,1fr)_420px]">
        <Card className="gap-0 overflow-hidden py-0">
          {page.error && <p className="p-3 text-sm text-destructive">{page.error}</p>}
          {!page.loading && !page.error && items.length === 0 && (
            <p className="p-3 text-sm text-muted-foreground">No records match these filters.</p>
          )}

          {items.length > 0 && (
            <>
              <div className="hidden overflow-x-auto lg:block">
                <table className="w-full border-collapse text-sm">
                  <thead>
                    <tr className="border-b text-left text-xs text-muted-foreground">
                      <th className="px-3 py-2 font-medium">Decision</th>
                      <th className="px-3 py-2 font-medium">Bot</th>
                      <th className="px-3 py-2 font-medium">Author</th>
                      {hasMap && <th className="px-3 py-2 font-medium">Job</th>}
                      <th className="px-3 py-2 font-medium">Decided</th>
                      <th className="px-3 py-2 font-medium">Scope</th>
                      <th className="px-3 py-2 font-medium">Status</th>
                    </tr>
                  </thead>
                  <tbody>
                    {items.map((obj) => (
                      <tr
                        key={obj.id}
                        onClick={() => open(obj.id)}
                        className={cn(
                          "cursor-pointer border-b align-top last:border-0 hover:bg-blue-50 dark:hover:bg-blue-950/40",
                          obj.id === activeId && "bg-blue-50 dark:bg-blue-950/40",
                        )}
                      >
                        <td className="px-3 py-2.5 [overflow-wrap:anywhere]">
                          <button
                            type="button"
                            className="text-left font-semibold hover:underline"
                            onClick={(e) => {
                              e.stopPropagation()
                              open(obj.id)
                            }}
                          >
                            <DecisionTitle obj={obj} />
                          </button>
                          <div className="mt-0.5 text-xs text-muted-foreground">{metaLine(obj)}</div>
                        </td>
                        <td className="px-3 py-2.5">
                          <BotCell who={whoOf(obj)} />
                        </td>
                        <td className="px-3 py-2.5 [overflow-wrap:anywhere]">
                          <AuthorCell who={whoOf(obj)} />
                        </td>
                        {hasMap && (
                          <td className="px-3 py-2.5">
                            <JobPill jobs={jobsOf(obj.id)} error={jobsRun.error} />
                          </td>
                        )}
                        <td className="whitespace-nowrap px-3 py-2.5">{decisionDate(decidedAt(obj))}</td>
                        <td className="px-3 py-2.5">
                          <ScopePill scope={obj.scope} />
                        </td>
                        <td className="px-3 py-2.5">
                          <StatusPill status={obj.status} />
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>

              <div className="lg:hidden">
                {items.map((obj) => (
                  <button
                    type="button"
                    key={obj.id}
                    onClick={() => open(obj.id)}
                    className={cn(
                      "block w-full border-b p-3 text-left [overflow-wrap:anywhere] last:border-0",
                      obj.id === activeId && "bg-blue-50 dark:bg-blue-950/40",
                    )}
                  >
                    <div className="font-semibold">
                      <DecisionTitle obj={obj} />
                    </div>
                    <div className="mt-1 flex items-center gap-1.5 text-xs">
                      <ProfileIcon who={whoOf(obj)} />
                      <span className="min-w-0">
                        <span className="text-muted-foreground">Bot: </span>
                        {BOT_LABELS[whoOf(obj).kind]}
                        <span className="text-muted-foreground"> · Author: </span>
                        <AuthorCell who={whoOf(obj)} />
                      </span>
                    </div>
                    {hasMap && (
                      <div className="mt-0.5 text-xs">
                        <span className="text-muted-foreground">Job: </span>
                        <JobPill jobs={jobsOf(obj.id)} error={jobsRun.error} />
                      </div>
                    )}
                    <div className="mt-0.5 text-xs text-muted-foreground">
                      {decisionDate(decidedAt(obj))}
                    </div>
                    <div className="mt-1 flex gap-1.5">
                      <StatusPill status={obj.status} />
                      <ScopePill scope={obj.scope} />
                    </div>
                  </button>
                ))}
              </div>
            </>
          )}

          <div className="flex items-center justify-between border-t px-3 py-2.5 text-xs text-muted-foreground">
            <span>
              {page.loading ? "Loading…" : `${count(first)}–${count(last)} of ${count(total)}`}
            </span>
            <span className="flex items-center gap-1">
              <Button
                variant="link"
                size="sm"
                className="h-auto px-0 text-xs"
                disabled={shown === 0 || page.loading}
                onClick={() => setOffset(Math.max(0, shown - PAGE_SIZE))}
              >
                Previous
              </Button>
              ·
              <Button
                variant="link"
                size="sm"
                className="h-auto px-0 text-xs"
                disabled={last >= total || page.loading}
                onClick={() => setOffset(shown + PAGE_SIZE)}
              >
                Next
              </Button>
            </span>
          </div>
        </Card>

        <div ref={detailRef} className="xl:sticky xl:top-3">
          {activeId ? (
            <DecisionDetail
              key={`${activeId}:${refreshKey}`}
              objectId={activeId}
              preview={activeRow ? previewOf(activeRow, userId) : undefined}
              isAdmin={isAdmin}
              onChanged={refresh}
              zoomLink={hasMap}
              afterWho={
                hasMap ? (
                  <MapSection
                    jobs={jobsOf(activeId)}
                    error={jobsRun.error}
                    hasTicket={activeRow ? Boolean(activeRow.ticket) : undefined}
                  />
                ) : undefined
              }
            />
          ) : (
            <Card className="p-4 text-sm text-muted-foreground">Pick a record to see what it says.</Card>
          )}
        </div>
      </div>
    </div>
  )
}
