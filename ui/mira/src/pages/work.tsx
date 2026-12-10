import { useEffect, useRef, useState } from "react"
import { Link, useNavigate, useParams } from "react-router"

import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
} from "@/components/ui/select"
import {
  registryApi,
  type RegistryObject,
  type WorkComment,
  type WorkItem,
  type WorkQuery,
  type WorkStatus,
  type WorkView,
} from "@/lib/api/registry"
import { decisionPath, workPath } from "@/lib/decision-links"
import { useAsync, useDocumentTitle } from "@/lib/hooks"
import { cn } from "@/lib/utils"
import { ROBOT, agentName, initials, whoOf, type Who } from "@/lib/who"

// Kory Source Work page (fork-owned; see FORK.md). Work imported from a
// tracker or filed by agents, grouped by status, Linear style, with the
// decisions each item records. Each decision opens on the Decisions page.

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
  approved: "In effect",
  proposed: "Proposed",
  superseded: "Superseded",
  retired: "Retired",
  rejected: "Rejected",
}

const KIND_SHORT: Record<string, string> = {
  decision: "Decision",
  rule: "Rule",
  constraint: "Constraint",
  requirement: "Req.",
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
  proposed: "bg-yellow-100 text-yellow-700 dark:bg-yellow-950 dark:text-yellow-400",
  bad: "bg-red-100 text-red-700 dark:bg-red-950 dark:text-red-400",
}

function Pill({ tone = "neutral", children }: { tone?: keyof typeof TONES; children: React.ReactNode }) {
  return <span className={cn(PILL, TONES[tone])}>{children}</span>
}

function DecisionPills({ item }: { item: WorkItem }) {
  const { in_effect, proposed } = item.decision_counts
  return (
    <span className="flex items-center gap-1">
      {in_effect > 0 && <Pill tone="ok">{in_effect === 1 ? "1 decision" : `${in_effect} decisions`}</Pill>}
      {proposed > 0 && <Pill tone="proposed">{`${proposed} proposed`}</Pill>}
      {item.blocked && <Pill>blocked</Pill>}
    </span>
  )
}

function decisionTone(status: string): keyof typeof TONES {
  return status === "approved" ? "ok" : status === "proposed" ? "proposed" : "neutral"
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

export function WorkPage() {
  useDocumentTitle("Work")
  const { workId: routeId } = useParams()
  const navigate = useNavigate()

  const [view, setView] = useState<WorkQuery["view"]>("all")
  const [text, setText] = useState("")
  const [q, setQ] = useState("")
  const [team, setTeam] = useState(ANY)
  const [status, setStatus] = useState(ANY)
  const [priority, setPriority] = useState(ANY)
  const [owner, setOwner] = useState(ANY)
  const [hasDecisions, setHasDecisions] = useState(ANY)
  const [repo, setRepo] = useState(ANY)
  const [offset, setOffset] = useState(0)
  const detailRef = useRef<HTMLDivElement>(null)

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

  const items = page.data?.items ?? []
  const total = page.data?.total ?? 0
  const activeId = routeId ?? items[0]?.id ?? null

  const filter = (setter: (value: string) => void) => (value: string) => {
    setter(value)
    setOffset(0)
  }

  const open = (id: string) => {
    navigate(workPath(id), { replace: true })
    // Below the wide layout the panel sits under the list; bring it into view.
    if (window.matchMedia("(max-width: 1279px)").matches) {
      window.setTimeout(() => detailRef.current?.scrollIntoView({ behavior: "smooth" }), 0)
    }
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
      <div className="grid overflow-hidden border-y bg-background md:rounded-lg md:border xl:grid-cols-[minmax(0,1fr)_440px]">
        <section className="min-w-0 xl:border-r">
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
            <p className="px-4 py-3 text-sm text-muted-foreground">No work matches these filters.</p>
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
                <button
                  type="button"
                  key={item.id}
                  onClick={() => open(item.id)}
                  aria-current={item.id === activeId ? "true" : undefined}
                  className={cn(
                    "grid w-full cursor-pointer grid-cols-[16px_minmax(0,1fr)_auto] items-center gap-2.5 border-b px-4 py-1.5 text-left text-[13px] hover:bg-indigo-50 md:grid-cols-[18px_74px_16px_minmax(0,1fr)_auto_auto_64px] dark:hover:bg-indigo-950/40",
                    item.id === activeId && "bg-indigo-50 dark:bg-indigo-950/40",
                  )}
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
                </button>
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

        <aside ref={detailRef} className="min-w-0 border-t xl:border-t-0">
          {activeId ? (
            <WorkDetail key={activeId} workId={activeId} onOpen={open} />
          ) : (
            <p className="p-4 text-sm text-muted-foreground">Pick a work item to see its decisions.</p>
          )}
        </aside>
      </div>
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

function RecordLink({ obj, label, tone }: { obj: RegistryObject; label?: string; tone?: React.ReactNode }) {
  return (
    <Link to={decisionPath(obj.id)} className={LINK_ROW}>
      <span className="min-w-[58px] text-xs text-muted-foreground">{label ?? KIND_SHORT[obj.kind] ?? obj.kind}</span>
      <span className="min-w-0 flex-1 truncate">{obj.title}</span>
      {tone ?? <Pill tone={decisionTone(obj.status)}>{DECISION_STATUS[obj.status] ?? obj.status}</Pill>}
      <span className="text-xs text-primary">Open →</span>
    </Link>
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
      <button type="button" className={cn(LINK_ROW, "w-full text-left")} onClick={() => onOpen(obj.id)}>
        {inner}
      </button>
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
    <Link to={decisionPath(obj.id)} className={LINK_ROW}>
      {inner}
    </Link>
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
    const req = view.requirements.find((r) => r.id === ev.requirement_id)
    entries.push({
      key: `e:${ev.id}`,
      at: ev.created_at,
      who,
      text: (
        <>
          {who.kind === "unknown" ? "Someone" : who.name} recorded a <b>{ev.result}</b> for{" "}
          {req ? req.title : "a requirement"}: {ev.method} at{" "}
          <span className="font-mono text-xs">{ev.tested_revision.slice(0, 12)}</span>.
        </>
      ),
    })
  }
  return entries.sort((a, b) => a.at - b.at)
}

function WorkDetail({ workId, onOpen }: { workId: string; onOpen: (id: string) => void }) {
  const detail = useAsync(() => registryApi.work(workId), [workId])

  if (detail.loading) return <p className="p-4 text-sm text-muted-foreground">Loading…</p>
  if (detail.error || !detail.data) {
    return <p className="p-4 text-sm text-destructive">{detail.error ?? "Not found"}</p>
  }
  const view = detail.data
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
    <div>
      <div className="border-b px-[18px] py-3.5">
        <div className="text-xs text-muted-foreground">
          {parent ? (
            <button type="button" className="hover:underline" onClick={() => onOpen(parent.id)}>
              {workLabel(parent)}
            </button>
          ) : (
            "Work"
          )}
          {" › "}
          {work.ticket || work.id}
        </div>
        <h2 className="mt-1.5 text-lg font-semibold">{work.title}</h2>
      </div>

      <dl className="grid grid-cols-[110px_minmax(0,1fr)] gap-x-2.5 gap-y-1.5 border-b px-[18px] py-3 text-[13px]">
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

      <Section title={work.goal ? "Goal" : "Description"}>
        {description ? (
          <p className="max-h-60 overflow-auto text-[13px] whitespace-pre-wrap">{description}</p>
        ) : (
          <p className="text-[13px] text-muted-foreground">No goal recorded.</p>
        )}
      </Section>

      <Section title="Decisions">
        {view.decisions.length === 0 ? (
          <p className="text-[13px] text-muted-foreground">No decisions recorded for this work yet.</p>
        ) : (
          view.decisions.map((d) => <RecordLink key={d.id} obj={d} />)
        )}
      </Section>

      <Section title="Requirements">
        {view.verification.length === 0 ? (
          <p className="text-[13px] text-muted-foreground">No requirements linked.</p>
        ) : (
          view.verification.map((v) => (
            <RecordLink
              key={v.requirement.id}
              obj={v.requirement}
              label="Req."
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
          relations.map((r) => <RelationLink key={`${r.kind}:${r.obj.id}`} kind={r.kind} obj={r.obj} onOpen={onOpen} />)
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
  )
}
