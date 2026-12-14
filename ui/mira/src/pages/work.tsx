import { useEffect, useState } from "react"
import { Link, useNavigate, useParams } from "react-router"

import { DecisionDetail, DecisionTitle } from "@/components/dashboard/decision-detail"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
} from "@/components/ui/select"
import { Sheet, SheetContent, SheetHeader, SheetTitle } from "@/components/ui/sheet"
import {
  registryApi,
  type RegistryObject,
  type WorkComment,
  type WorkItem,
  type WorkQuery,
  type WorkStatus,
  type WorkView,
} from "@/lib/api/registry"
import { useAuth } from "@/lib/auth"
import { plainTitle, previewOf, titlePending } from "@/lib/decision-format"
import { isTicketKey, workKey, workKeyLabel, workPath } from "@/lib/decision-links"
import { useAsync, useDocumentTitle } from "@/lib/hooks"
import { cn } from "@/lib/utils"
import { ROBOT, agentName, initials, whoOf, type Who } from "@/lib/who"

// Kory Source Work page (fork-owned; see FORK.md). Work imported from a
// tracker or filed by agents, grouped by status, Linear style. Each item has
// its own page at /work/<ticket>, listing the decisions it records; a decision
// slides in the Decisions page's own panel over it.

const PAGE_SIZE = 50
const ANY = "any"

const VIEWS: { value: WorkQuery["view"]; label: string }[] = [
  { value: "all", label: "All" },
  { value: "active", label: "Active" },
  { value: "backlog", label: "Backlog" },
  { value: "mine", label: "My work" },
]

const STATUS_ORDER: WorkStatus[] = ["progress", "review", "todo", "backlog", "done", "canceled"]
const STATUS_NAMES: Record<WorkStatus, string> = {
  progress: "In Progress",
  review: "In Review",
  todo: "Todo",
  backlog: "Backlog",
  done: "Done",
  canceled: "Canceled",
}

// Linear's priority numbers: 0 none, 1 urgent, 2 high, 3 medium, 4 low.
const PRIORITY_NAMES = ["No priority", "Urgent", "High", "Medium", "Low"]

const DECISION_STATUS: Record<string, string> = {
  recorded: "Live",
  superseded: "Superseded",
  retired: "Retired",
}

const KIND_SHORT: Record<string, string> = {
  decision: "Decision",
  work: "Work",
  document: "Document",
}

// ── icons ─────────────────────────────────────────────────────────────

function StatusIcon({ status, className }: { status: WorkStatus; className?: string }) {
  const common = { width: 14, height: 14, viewBox: "0 0 14 14", className: cn("shrink-0", className) }
  switch (status) {
    case "progress":
      return (
        <svg {...common} aria-hidden="true">
          <circle cx="7" cy="7" r="6" fill="none" stroke="#f2c94c" strokeWidth="1.6" />
          <path d="M7 3a4 4 0 0 1 0 8z" fill="#f2c94c" />
        </svg>
      )
    case "review":
      return (
        <svg {...common} aria-hidden="true">
          <circle cx="7" cy="7" r="6" fill="none" stroke="#0f9d58" strokeWidth="1.6" />
          <path d="M7 3a4 4 0 1 1-4 4h4z" fill="#0f9d58" />
        </svg>
      )
    case "todo":
      return (
        <svg {...common} aria-hidden="true">
          <circle cx="7" cy="7" r="6" fill="none" stroke="#8a8f98" strokeWidth="1.6" />
        </svg>
      )
    case "backlog":
      return (
        <svg {...common} aria-hidden="true">
          <circle cx="7" cy="7" r="6" fill="none" stroke="#8a8f98" strokeWidth="1.6" strokeDasharray="2 2" />
        </svg>
      )
    case "done":
      return (
        <svg {...common} aria-hidden="true">
          <circle cx="7" cy="7" r="7" fill="#5e6ad2" />
          <path d="M4 7.2l2 2 4-4.2" stroke="#fff" strokeWidth="1.6" fill="none" />
        </svg>
      )
    case "canceled":
      return (
        <svg {...common} aria-hidden="true">
          <circle cx="7" cy="7" r="7" fill="#8a8f98" />
          <path d="M4.8 4.8l4.4 4.4M9.2 4.8l-4.4 4.4" stroke="#fff" strokeWidth="1.6" />
        </svg>
      )
  }
}

function PriorityIcon({ priority, className }: { priority: number; className?: string }) {
  const common = {
    width: 14,
    height: 14,
    viewBox: "0 0 14 14",
    className: cn("shrink-0 text-foreground", className),
  }
  if (priority === 1) {
    return (
      <svg {...common} aria-hidden="true">
        <rect x="1" y="1" width="12" height="12" rx="3" fill="#f2994a" />
        <rect x="6.2" y="3.5" width="1.6" height="4.5" fill="#fff" />
        <rect x="6.2" y="9" width="1.6" height="1.6" fill="#fff" />
      </svg>
    )
  }
  if (priority >= 2 && priority <= 4) {
    // High fills three bars, medium two, low one.
    const filled = 5 - priority
    return (
      <svg {...common} aria-hidden="true">
        {[
          { x: 1, y: 8, h: 5 },
          { x: 5.5, y: 5, h: 8 },
          { x: 10, y: 2, h: 11 },
        ].map((bar, i) => (
          <rect
            key={bar.x}
            x={bar.x}
            y={bar.y}
            width="3"
            height={bar.h}
            fill="currentColor"
            opacity={i < filled ? 1 : 0.3}
          />
        ))}
      </svg>
    )
  }
  return (
    <svg {...common} aria-hidden="true">
      {[1.5, 5.5, 9.5].map((x) => (
        <rect key={x} x={x} y="6.2" width="3" height="1.6" rx=".8" fill="currentColor" opacity=".45" />
      ))}
    </svg>
  )
}

function priorityName(item: Pick<RegistryObject, "priority" | "priority_label">): string {
  const p = item.priority ?? 0
  return item.priority_label || PRIORITY_NAMES[p] || PRIORITY_NAMES[0]
}

// ── people and agents ─────────────────────────────────────────────────

function Avatar({ name, className }: { name: string; className?: string }) {
  return (
    <span
      title={name}
      className={cn(
        "grid size-5 shrink-0 place-items-center rounded-full bg-[#5e6ad2] text-[10px] font-medium text-white",
        className,
      )}
    >
      {initials(name)}
    </span>
  )
}

function Robot({ name, className }: { name: string; className?: string }) {
  return (
    <span
      role="img"
      aria-label={name}
      title={name}
      className={cn("grid size-5 shrink-0 place-items-center text-[15px] leading-none", className)}
    >
      {ROBOT}
    </span>
  )
}

/** A person's avatar, the robot for an agent, or nothing when nobody is known. */
function WhoMark({ who }: { who: Who }) {
  if (who.kind === "agent") return <Robot name={who.name} />
  if (who.kind === "person") return <Avatar name={who.name} />
  return <span className="size-5 shrink-0" />
}

/** The row's avatar: its owner when it has one, else the agent that wrote it. */
function RowWho({ item }: { item: WorkItem }) {
  if (item.owner) return <Avatar name={item.owner} />
  const who = whoOf(item)
  return who.kind === "agent" ? <Robot name={who.name} /> : <span className="size-5" />
}

function commentWho(c: WorkComment): Who {
  if (c.author_kind === "agent") return { kind: "agent", name: agentName(c.agent_attribution) }
  if (c.author_kind === "human") return { kind: "person", name: c.author || "A person" }
  return { kind: "unknown", name: c.author || "Unknown author" }
}

// ── dates ─────────────────────────────────────────────────────────────

const SHORT = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", timeZone: "UTC" })
const LONG = new Intl.DateTimeFormat("en-US", {
  month: "short",
  day: "numeric",
  year: "numeric",
  timeZone: "UTC",
})
const EASTERN = new Intl.DateTimeFormat("en-US", {
  month: "short",
  day: "numeric",
  timeZone: "America/New_York",
})

/** A due date is a calendar date (``2026-12-12``), shown as written. */
function dueDate(iso: string | undefined, long = false): string {
  if (!iso) return ""
  const d = new Date(`${iso.slice(0, 10)}T00:00:00Z`)
  return Number.isNaN(d.getTime()) ? iso : (long ? LONG : SHORT).format(d)
}

function eventDate(epoch: number | undefined): string {
  return epoch && epoch > 0 ? EASTERN.format(new Date(epoch * 1000)) : ""
}

// ── small parts ───────────────────────────────────────────────────────

const PILL = "inline-flex items-center whitespace-nowrap rounded-full px-2 py-px text-[11px]"
const TONES = {
  neutral: "border text-muted-foreground",
  ok: "bg-green-100 text-green-700 dark:bg-green-950 dark:text-green-400",
  agent: "bg-yellow-100 text-yellow-700 dark:bg-yellow-950 dark:text-yellow-400",
  bad: "bg-red-100 text-red-700 dark:bg-red-950 dark:text-red-400",
}

function Pill({ tone = "neutral", children }: { tone?: keyof typeof TONES; children: React.ReactNode }) {
  return <span className={cn(PILL, TONES[tone])}>{children}</span>
}

function DecisionPills({ item }: { item: WorkItem }) {
  const { by_person, by_agent } = item.decision_counts
  return (
    <span className="flex items-center gap-1">
      {by_person > 0 && <Pill tone="ok">{by_person === 1 ? "1 decision" : `${by_person} decisions`}</Pill>}
      {by_agent > 0 && <Pill tone="agent">{`${by_agent} by agents`}</Pill>}
      {item.blocked && <Pill>blocked</Pill>}
    </span>
  )
}

function decisionTone(status: string): keyof typeof TONES {
  return status === "recorded" ? "ok" : "neutral"
}

function FilterChip({
  label,
  value,
  onChange,
  options,
}: {
  label: string
  value: string
  onChange: (value: string) => void
  options: { value: string; label: string }[]
}) {
  const chosen = options.find((o) => o.value === value && value !== ANY)
  return (
    <Select value={value} onValueChange={onChange}>
      <SelectTrigger
        aria-label={label}
        size="sm"
        className={cn(
          "h-7 w-auto gap-1 rounded-md border-dashed px-2.5 text-xs text-muted-foreground shadow-none",
          chosen && "border-solid",
        )}
      >
        <span>{label}</span>
        {chosen && <b className="font-medium text-foreground">{chosen.label}</b>}
      </SelectTrigger>
      <SelectContent>
        <SelectItem value={ANY}>Any {label.toLowerCase()}</SelectItem>
        {options.map((o) => (
          <SelectItem key={o.value} value={o.value}>
            {o.label}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}

// ── the page ──────────────────────────────────────────────────────────

/**
 * ``/work`` is the list; ``/work/eng-123`` is that ticket's full page. Both
 * render here, so the list keeps its filters while a ticket is open.
 */
export function WorkPage() {
  const { workId: routeKey } = useParams()
  // A ticket's page is titled by its ticket; an old id link keeps "Work" until it redirects.
  useDocumentTitle(routeKey && isTicketKey(routeKey) ? workKeyLabel(routeKey) : "Work")

  const [view, setView] = useState<WorkQuery["view"]>("mine")
  const [text, setText] = useState("")
  const [q, setQ] = useState("")
  const [team, setTeam] = useState(ANY)
  const [status, setStatus] = useState(ANY)
  const [priority, setPriority] = useState(ANY)
  const [owner, setOwner] = useState(ANY)
  const [hasDecisions, setHasDecisions] = useState(ANY)
  const [repo, setRepo] = useState(ANY)
  const [offset, setOffset] = useState(0)

  useEffect(() => {
    const timer = window.setTimeout(() => {
      setQ(text.trim())
      setOffset(0)
    }, 300)
    return () => window.clearTimeout(timer)
  }, [text])

  const query: WorkQuery = {
    q,
    view,
    team: team === ANY ? undefined : team,
    status: status === ANY ? undefined : (status as WorkStatus),
    priority: priority === ANY ? undefined : Number(priority),
    owner: owner === ANY ? undefined : owner,
    has_decisions: hasDecisions === ANY ? undefined : hasDecisions === "yes",
    repo: repo === ANY ? undefined : repo,
    limit: PAGE_SIZE,
    offset,
  }
  const deps = [q, view, team, status, priority, owner, hasDecisions, repo]
  const counts = useAsync(() => registryApi.workCounts(query), deps)
  const page = useAsync(() => registryApi.workPage(query), [...deps, offset])

  if (routeKey) return <WorkTicketPage key={routeKey} routeKey={routeKey} />

  const items = page.data?.items ?? []
  const total = page.data?.total ?? 0

  const filter = (setter: (value: string) => void) => (value: string) => {
    setter(value)
    setOffset(0)
  }

  // Rows arrive ordered by status group, so each group is one run of rows.
  const groups: { status: WorkStatus; rows: WorkItem[] }[] = []
  for (const item of items) {
    const last = groups[groups.length - 1]
    if (last && last.status === item.status_group) last.rows.push(item)
    else groups.push({ status: item.status_group, rows: [item] })
  }
  const first = items.length === 0 ? 0 : offset + 1
  const last = offset + items.length
  const facets = counts.data

  return (
    <div className="p-0 md:p-4">
      <section className="min-w-0 overflow-hidden border-y bg-background md:rounded-lg md:border">
        <div className="flex flex-wrap items-center gap-2 border-b px-4 py-2.5">
          <h1 className="mr-2 text-[15px] font-semibold">Work</h1>
          {VIEWS.map((v) => (
            <button
              key={v.value}
              type="button"
              onClick={() => {
                setView(v.value)
                setOffset(0)
              }}
              className={cn(
                "rounded-md border px-2.5 py-1 text-[13px] text-muted-foreground",
                view === v.value && "bg-muted text-foreground",
              )}
              aria-pressed={view === v.value}
            >
              {v.label}
            </button>
          ))}
          <Input
            value={text}
            onChange={(e) => setText(e.target.value)}
            placeholder="Search work — title, id, text"
            aria-label="Search work"
            className="h-8 w-full text-[13px] sm:ml-auto sm:w-56"
          />
        </div>

        <div className="flex flex-wrap gap-1.5 border-b px-4 py-2">
          <FilterChip
            label="Team"
            value={team}
            onChange={filter(setTeam)}
            options={(facets?.teams ?? []).map((t) => ({ value: t, label: t }))}
          />
          <FilterChip
            label="Status"
            value={status}
            onChange={filter(setStatus)}
            options={STATUS_ORDER.map((s) => ({ value: s, label: STATUS_NAMES[s] }))}
          />
          <FilterChip
            label="Priority"
            value={priority}
            onChange={filter(setPriority)}
            options={[1, 2, 3, 4, 0].map((p) => ({ value: String(p), label: PRIORITY_NAMES[p] }))}
          />
          <FilterChip
            label="Owner"
            value={owner}
            onChange={filter(setOwner)}
            options={(facets?.owners ?? []).map((o) => ({ value: o, label: o }))}
          />
          <FilterChip
            label="Has decisions"
            value={hasDecisions}
            onChange={filter(setHasDecisions)}
            options={[
              { value: "yes", label: "Yes" },
              { value: "no", label: "No" },
            ]}
          />
          <FilterChip
            label="Repo"
            value={repo}
            onChange={filter(setRepo)}
            options={(facets?.repos ?? []).map((r) => ({ value: r, label: r }))}
          />
          <span className="inline-flex h-7 items-center gap-1 rounded-md border border-dashed px-2.5 text-xs text-muted-foreground">
            Group by <b className="font-medium text-foreground">Status</b>
          </span>
        </div>

        {page.error && <p className="px-4 py-3 text-sm text-destructive">{page.error}</p>}
        {!page.loading && !page.error && items.length === 0 && (
          <p className="px-4 py-3 text-sm text-muted-foreground">
            {view === "mine" ? "None of your work matches these filters. " : "No work matches these filters. "}
            {view === "mine" && (
              <button
                type="button"
                className="text-primary hover:underline"
                onClick={() => {
                  setView("all")
                  setOffset(0)
                }}
              >
                Show all work
              </button>
            )}
          </p>
        )}

        {groups.map((group) => (
          <div key={group.status}>
            <div className="flex items-center gap-2 border-b bg-muted px-4 py-1.5 text-[13px] font-semibold">
              <StatusIcon status={group.status} />
              {STATUS_NAMES[group.status]}
              <span className="font-normal text-muted-foreground">
                {facets?.by_status[group.status] ?? group.rows.length}
              </span>
            </div>
            {group.rows.map((item) => (
              <Link
                key={item.id}
                to={workPath(item)}
                className="grid w-full grid-cols-[16px_minmax(0,1fr)_auto] items-center gap-2.5 border-b px-4 py-1.5 text-left text-[13px] hover:bg-indigo-50 md:grid-cols-[18px_74px_16px_minmax(0,1fr)_auto_auto_64px] dark:hover:bg-indigo-950/40"
              >
                <PriorityIcon priority={item.priority ?? 0} className="hidden md:block" />
                <span className="hidden truncate text-muted-foreground tabular-nums md:block">
                  {item.ticket || item.id}
                </span>
                <span title={item.status_label}>
                  <StatusIcon status={item.status_group} />
                </span>
                <span className="truncate">{item.title}</span>
                <span className="hidden md:block">
                  <DecisionPills item={item} />
                </span>
                <span className="hidden md:block">
                  <RowWho item={item} />
                </span>
                <span className="text-right text-xs text-muted-foreground">{dueDate(item.due_date)}</span>
              </Link>
            ))}
          </div>
        ))}

        <div className="flex items-center justify-between px-4 py-2.5 text-xs text-muted-foreground">
          <span>{page.loading ? "Loading…" : `${first}–${last} of ${total}`}</span>
          <span className="flex items-center gap-1">
            <Button
              variant="link"
              size="sm"
              className="h-auto px-0 text-xs"
              disabled={offset === 0 || page.loading}
              onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
            >
              Previous
            </Button>
            ·
            <Button
              variant="link"
              size="sm"
              className="h-auto px-0 text-xs"
              disabled={last >= total || page.loading}
              onClick={() => setOffset(offset + PAGE_SIZE)}
            >
              Next
            </Button>
          </span>
        </div>
      </section>
    </div>
  )
}

// ── one ticket's page ─────────────────────────────────────────────────

/**
 * One work item's full page. A decision on it slides in the
 * Decisions page's own panel from the right; closing it shows the ticket again.
 * An old ``/work/<id>`` link, or a ticket key in another case, is replaced by
 * the canonical ``/work/eng-123`` address once the work loads.
 */
function WorkTicketPage({ routeKey }: { routeKey: string }) {
  const navigate = useNavigate()
  const { user } = useAuth()
  const [refreshKey, setRefreshKey] = useState(0)
  const [decisionId, setDecisionId] = useState<string | null>(null)
  const userId = user?.id ?? null
  const run = useAsync(
    async () => ({ userId, routeKey, view: await registryApi.work(routeKey) }),
    [routeKey, refreshKey, userId],
  )
  // Only a view read for this ticket and the account signed in now is shown.
  const current = run.data?.userId === userId && run.data?.routeKey === routeKey
  const detail = {
    data: current ? run.data!.view : null,
    loading: run.loading || (!current && !run.error),
    error: run.loading ? null : run.error,
  }
  const work = detail.data?.work
  const decisionRow = decisionId ? detail.data?.decisions.find((d) => d.id === decisionId) : undefined

  useEffect(() => {
    if (work && workKey(work) !== routeKey) navigate(workPath(work), { replace: true })
  }, [work, routeKey, navigate])

  return (
    <div className="p-0 md:p-4">
      <div className="overflow-hidden border-y bg-background md:rounded-lg md:border">
        <div className="flex items-center gap-2 border-b px-4 py-2.5 text-[13px]">
          <Link to="/work" className="text-muted-foreground hover:text-foreground">
            ← Work
          </Link>
        </div>
        {!detail.data && detail.loading ? (
          <p className="p-4 text-sm text-muted-foreground">Loading…</p>
        ) : !detail.data ? (
          <p className="p-4 text-sm text-destructive">{detail.error ?? "Not found"}</p>
        ) : (
          <WorkDetail view={detail.data} onOpenDecision={setDecisionId} />
        )}
      </div>

      {/* Not modal: the ticket stays in view beside the panel, as on the Decisions page. */}
      <Sheet modal={false} open={decisionId !== null} onOpenChange={(open) => !open && setDecisionId(null)}>
        <SheetContent
          side="right"
          aria-describedby={undefined}
          // A click on another decision switches the panel to it instead of closing it.
          onInteractOutside={(e) => {
            if (e.target instanceof Element && e.target.closest("[data-decision-link]")) e.preventDefault()
          }}
          className="gap-0 bg-card p-0 data-[side=right]:w-full data-[side=right]:sm:max-w-[440px]"
        >
          <SheetHeader className="shrink-0 border-b px-4 py-3.5">
            <SheetTitle>Decision</SheetTitle>
          </SheetHeader>
          {/* The body scrolls, so the header and its close button stay on screen. */}
          {decisionId && (
            <div className="min-h-0 flex-1 overflow-y-auto">
              <DecisionDetail
                key={`${decisionId}:${refreshKey}`}
                objectId={decisionId}
                preview={decisionRow ? previewOf(decisionRow, userId) : undefined}
                isAdmin={Boolean(user?.is_admin)}
                onChanged={() => setRefreshKey((key) => key + 1)}
                className="rounded-none ring-0"
              />
            </div>
          )}
        </SheetContent>
      </Sheet>
    </div>
  )
}

// ── the detail panel ──────────────────────────────────────────────────

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div className="border-b px-[18px] py-3">
      <h3 className="mb-2 text-[11px] font-medium tracking-wider text-muted-foreground uppercase">
        {title}
      </h3>
      {children}
    </div>
  )
}

const LINK_ROW =
  "flex items-center gap-2 rounded-md px-1.5 py-1 text-[13px] text-foreground hover:bg-indigo-50 dark:hover:bg-indigo-950/40"

function RecordLink({
  obj,
  label,
  tone,
  onOpen,
}: {
  obj: RegistryObject
  label?: string
  tone?: React.ReactNode
  onOpen: (id: string) => void
}) {
  return (
    <button
      type="button"
      data-decision-link
      onClick={() => onOpen(obj.id)}
      className={cn(LINK_ROW, "w-full text-left")}
    >
      <span className="min-w-[58px] text-xs text-muted-foreground">{label ?? KIND_SHORT[obj.kind] ?? obj.kind}</span>
      <DecisionTitle obj={obj} className="min-w-0 flex-1 truncate" />
      {tone ?? <Pill tone={decisionTone(obj.status)}>{DECISION_STATUS[obj.status] ?? obj.status}</Pill>}
      <span className="text-xs text-primary">Open →</span>
    </button>
  )
}

function workLabel(obj: RegistryObject): string {
  return obj.ticket ? `${obj.ticket} ${obj.title}` : obj.title
}

function RelationLink({
  kind,
  obj,
  onOpen,
}: {
  kind: string
  obj: RegistryObject
  onOpen: (id: string) => void
}) {
  const inner = (
    <>
      <span className="min-w-[58px] text-xs text-muted-foreground">{kind}</span>
      <span className="min-w-0 flex-1 truncate">{workLabel(obj)}</span>
    </>
  )
  if (obj.kind === "work") {
    return (
      <Link to={workPath(obj)} className={LINK_ROW}>
        {inner}
      </Link>
    )
  }
  if (obj.kind === "document") {
    return obj.source_url ? (
      <a href={obj.source_url} target="_blank" rel="noreferrer" className={LINK_ROW}>
        {inner}
      </a>
    ) : (
      <div className={LINK_ROW}>{inner}</div>
    )
  }
  return (
    <button
      type="button"
      data-decision-link
      className={cn(LINK_ROW, "w-full text-left")}
      onClick={() => onOpen(obj.id)}
    >
      {inner}
    </button>
  )
}

function shortRepo(repo: string): string {
  return repo.includes("/") ? repo.split("/").slice(1).join("/") : repo
}

function prLinks(urls: string[], repo: string): { href: string; repo: string; label: string }[] {
  const out: { href: string; repo: string; label: string }[] = []
  for (const raw of urls) {
    for (const part of raw.split(/[\s,]+/).filter(Boolean)) {
      const url = part.match(/^https?:\/\/[^/]+\/([^/]+\/[^/]+)\/pull\/(\d+)/)
      if (url) {
        out.push({ href: part, repo: shortRepo(url[1]), label: `#${url[2]}` })
        continue
      }
      const ref = part.match(/^(?:([\w.-]+\/[\w.-]+))?#?(\d+)$/)
      const owner = ref?.[1] || repo
      if (ref && owner) {
        out.push({ href: `https://github.com/${owner}/pull/${ref[2]}`, repo: shortRepo(owner), label: `#${ref[2]}` })
      }
    }
  }
  return out.filter((pr, i) => out.findIndex((o) => o.href === pr.href) === i)
}

type FeedEntry = { key: string; at: number; who: Who; text: React.ReactNode }

function feed(view: WorkView): FeedEntry[] {
  const work = view.work
  const entries: FeedEntry[] = []
  const writer = whoOf(work)
  const created = work.source_created_at && work.source_created_at > 0 ? work.source_created_at : work.created_at
  entries.push({
    key: "created",
    at: created,
    who: writer,
    text:
      writer.kind === "unknown" ? (
        "Recorded. Who wrote it is not known."
      ) : (
        <>
          {writer.name} wrote the description.
        </>
      ),
  })
  for (const c of view.comments) {
    const who = commentWho(c)
    const excerpt = c.body.length > 280 ? `${c.body.slice(0, 280)}…` : c.body
    entries.push({
      key: `c:${c.id}`,
      at: c.created_at,
      who,
      text: (
        <>
          <span className="font-medium">
              {who.name}
          </span>{" "}
          commented: <span className="whitespace-pre-wrap">{excerpt}</span>
        </>
      ),
    })
  }
  for (const ev of view.evidence) {
    const who = whoOf(ev)
    const decision = view.decisions.find((d) => d.id === ev.decision_id)
    entries.push({
      key: `e:${ev.id}`,
      at: ev.created_at,
      who,
      text: (
        <>
          {who.kind === "unknown" ? "Someone" : who.name} recorded a <b>{ev.result}</b> for{" "}
          {decision && !titlePending(decision) ? plainTitle(decision) : "a decision"}: {ev.method} at{" "}
          <span className="font-mono text-xs">{ev.tested_revision.slice(0, 12)}</span>.
        </>
      ),
    })
  }
  return entries.sort((a, b) => a.at - b.at)
}

/** A ticket's page body; ``onOpenDecision`` slides in a decision. */
function WorkDetail({ view, onOpenDecision }: { view: WorkView; onOpenDecision: (id: string) => void }) {
  const work = view.work
  const parent = view.dependencies.parent
  const writer = whoOf(work)
  const prs = prLinks([...view.implementation.prs, work.pr].filter(Boolean), work.repo)
  const description = work.goal || work.summary || work.body
  const relations: { kind: string; obj: RegistryObject }[] = [
    ...(parent ? [{ kind: "Parent", obj: parent }] : []),
    ...view.children.map((obj) => ({ kind: "Child", obj })),
    ...view.dependencies.blocks.map((obj) => ({ kind: "Blocks", obj })),
    ...view.dependencies.blocked_by.map((obj) => ({ kind: "Blocked by", obj })),
    ...view.dependencies.relates.map((obj) => ({ kind: "Relates", obj })),
    ...view.documents.map((obj) => ({ kind: "Document", obj })),
  ]
  const isLinear = work.source_system === "linear"

  return (
    <div className="grid lg:grid-cols-[minmax(0,1fr)_300px]">
      <div className="min-w-0 border-b px-[18px] py-3.5 lg:col-start-1 lg:row-start-1">
        <div className="text-xs text-muted-foreground">
          {parent ? (
            <Link to={workPath(parent)} className="hover:underline">
              {workLabel(parent)}
            </Link>
          ) : (
            "Work"
          )}
          {" › "}
          {work.ticket || work.id}
        </div>
        <h1 className="mt-1.5 text-xl font-semibold">{work.title}</h1>
      </div>

      <dl className="grid content-start grid-cols-[110px_minmax(0,1fr)] gap-x-2.5 gap-y-1.5 border-b px-[18px] py-3 text-[13px] lg:col-start-2 lg:row-span-2 lg:row-start-1 lg:border-b-0 lg:border-l">
        <dt className="text-muted-foreground">Status</dt>
        <dd className="flex items-center gap-1.5">
          <StatusIcon status={work.status_group} /> {work.status_label}
        </dd>
        <dt className="text-muted-foreground">Priority</dt>
        <dd className="flex items-center gap-1.5">
          <PriorityIcon priority={work.priority ?? 0} /> {priorityName(work)}
        </dd>
        <dt className="text-muted-foreground">Owner</dt>
        <dd className="flex min-w-0 items-center gap-1.5">
          {work.owner ? (
            <>
              <Avatar name={work.owner} /> <span className="truncate">{work.owner}</span>
            </>
          ) : (
            <span className="text-muted-foreground">Unassigned</span>
          )}
        </dd>
        <dt className="text-muted-foreground">Written by</dt>
        <dd className="flex min-w-0 items-center gap-1.5">
          <WhoMark who={writer} />
          <span className={cn("min-w-0", writer.kind === "unknown" && "text-muted-foreground")}>
            {writer.name}
          </span>
        </dd>
        <dt className="text-muted-foreground">Due</dt>
        <dd>{work.due_date ? dueDate(work.due_date, true) : <span className="text-muted-foreground">No due date</span>}</dd>
        <dt className="text-muted-foreground">Delivery</dt>
        <dd>
          <Pill>{work.delivery_state}</Pill>
        </dd>
        <dt className="text-muted-foreground">Repo</dt>
        <dd className="truncate">{work.repo || <span className="text-muted-foreground">None</span>}</dd>
        {work.source_url && (
          <>
            <dt className="text-muted-foreground">{isLinear ? "Linear" : "Source"}</dt>
            <dd>
              <a href={work.source_url} target="_blank" rel="noreferrer" className="text-primary">
                {isLinear ? "Open in Linear ↗" : "Open source ↗"}
              </a>
            </dd>
          </>
        )}
      </dl>

      <div className="min-w-0 lg:col-start-1 lg:row-start-2">
        <Section title={work.goal ? "Goal" : "Description"}>
          {description ? (
            <p className="text-[13px] whitespace-pre-wrap break-words">{description}</p>
          ) : (
            <p className="text-[13px] text-muted-foreground">No goal recorded.</p>
          )}
        </Section>

        <Section title="Decisions">
          {view.decisions.length === 0 ? (
            <p className="text-[13px] text-muted-foreground">No decisions recorded for this work yet.</p>
          ) : (
            view.decisions.map((d) => <RecordLink key={d.id} obj={d} onOpen={onOpenDecision} />)
          )}
        </Section>

        <Section title="Verification">
          {view.verification.length === 0 ? (
            <p className="text-[13px] text-muted-foreground">No decision has verification evidence yet.</p>
          ) : (
            view.verification.map((v) => (
              <RecordLink
                key={v.decision.id}
                obj={v.decision}
                label="Decision"
                onOpen={onOpenDecision}
                tone={
                  <Pill tone={v.latest_result === "pass" ? "ok" : v.latest_result === "fail" ? "bad" : "neutral"}>
                    {v.latest_result === "unverified" ? "not verified" : v.latest_result}
                  </Pill>
                }
              />
            ))
          )}
        </Section>

        <Section title="Relations">
          {relations.length === 0 ? (
            <p className="text-[13px] text-muted-foreground">No parent, blockers or related work.</p>
          ) : (
            relations.map((r) => <RelationLink key={`${r.kind}:${r.obj.id}`} kind={r.kind} obj={r.obj} onOpen={onOpenDecision} />)
          )}
        </Section>

        <Section title="Pull requests">
          {prs.length === 0 ? (
            <p className="text-[13px] text-muted-foreground">No pull request yet.</p>
          ) : (
            prs.map((pr) => (
              <a key={pr.href} href={pr.href} target="_blank" rel="noreferrer" className={LINK_ROW}>
                <span className="min-w-[58px] text-xs text-muted-foreground">{pr.repo}</span>
                <span className="min-w-0 flex-1 truncate">{pr.label}</span>
                <span className="text-xs text-primary">↗</span>
              </a>
            ))
          )}
        </Section>

        <Section title="Activity">
          {feed(view).map((e) => (
            <div key={e.key} className="flex gap-2 py-1.5 text-[13px]">
              <WhoMark who={e.who} />
              <div className="min-w-0 break-words">
                {e.text} <span className="text-xs text-muted-foreground">{eventDate(e.at)}</span>
              </div>
            </div>
          ))}
        </Section>
      </div>
    </div>
  )
}
