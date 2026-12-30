import { Suspense, lazy, useEffect, useState } from "react"
import { Link, useNavigate, useParams, useSearchParams } from "react-router"

import { DecisionDetail, DecisionTitle } from "@/components/dashboard/decision-detail"
import { Avatar, Pill, PriorityIcon, StatusIcon, WhoMark, WorkRow } from "@/components/dashboard/work-row"
import { Button } from "@/components/ui/button"
import { PlaceControls, JobField } from "@/components/dashboard/work-job"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
} from "@/components/ui/select"
import { Segmented } from "@/components/ui/segmented"
import { Sheet, SheetContent, SheetHeader, SheetTitle } from "@/components/ui/sheet"
import { Skeleton } from "@/components/ui/skeleton"
import { Textarea } from "@/components/ui/textarea"
import {
  WorkEditConflict,
  registryApi,
  type RegistryObject,
  type WorkComment,
  type WorkItem,
  type WorkQuery,
  type WorkStatus,
  type WorkView,
} from "@/lib/api/registry"
import { processMapApi } from "@/lib/api/process-map"
import { useAuth } from "@/lib/auth"
import { plainTitle, previewOf, titlePending } from "@/lib/decision-format"
import { isTicketKey, workKey, workKeyLabel, workPath } from "@/lib/decision-links"
import { useAsync, useDocumentTitle } from "@/lib/hooks"
import { cn } from "@/lib/utils"
import { jobOptions, groupByJob } from "@/lib/work-job"
import { PRIORITY_NAMES, STATUS_NAMES, TONES, dueDate, priorityName } from "@/lib/work-format"
import { localShortDate } from "@/lib/local-time"
import { agentName, whoOf, type Who } from "@/lib/who"

// Kory Source Work page (fork-owned; see FORK.md). Work imported from a
// tracker or filed by agents, grouped by status, Linear style. Each item has
// its own page at /work/<ticket>, listing the decisions it records; a decision
// slides in the Decisions page's own panel over it.

// The zoom canvas loads with the Zoom view, not with the list.
const WorkZoom = lazy(() => import("./work-zoom").then((m) => ({ default: m.WorkZoom })))

// The markdown renderer loads with the first ticket page, not with the app.
const LazyMarkdown = lazy(() => import("@/components/dashboard/markdown").then((m) => ({ default: m.Markdown })))

function Markdown(props: { text: string; className?: string; compact?: boolean }) {
  return (
    <Suspense fallback={<div className={cn("text-[13px] whitespace-pre-wrap break-words", props.className)}>{props.text}</div>}>
      <LazyMarkdown {...props} />
    </Suspense>
  )
}

const PAGE_SIZE = 50
const ANY = "any"

const VIEWS: { value: WorkQuery["view"]; label: string }[] = [
  { value: "all", label: "All" },
  { value: "active", label: "Active" },
  { value: "backlog", label: "Backlog" },
  { value: "mine", label: "My work" },
]

/** The "To place" button is a list of its own, not one of the server's views. */
const TO_PLACE = "toplace"
type ViewKey = WorkQuery["view"] | typeof TO_PLACE

const STATUS_ORDER: WorkStatus[] = ["progress", "review", "todo", "backlog", "done", "canceled"]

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

/** "title", "description", or "title and description", for an Activity line. */
function editedFields(changed: string[]): string {
  const names = changed.map((f) => (f === "title" ? "title" : "description"))
  return [...new Set(names)].join(" and ")
}

function commentWho(c: WorkComment): Who {
  if (c.author_kind === "agent") return { kind: "agent", name: agentName(c.agent_attribution) }
  if (c.author_kind === "human") return { kind: "person", name: c.author || "A person" }
  return { kind: "unknown", name: c.author || "Unknown author" }
}

function decisionTone(status: string): keyof typeof TONES {
  return status === "recorded" ? "ok" : "neutral"
}

function FilterChip({
  label,
  value,
  onChange,
  options,
  anyLabel,
}: {
  label: string
  value: string
  onChange: (value: string) => void
  options: { value: string; label: string }[]
  /** When set, the unfiltered choice is named, and shows as the value. */
  anyLabel?: string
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
        {!anyLabel && <SelectItem value={ANY}>Any {label.toLowerCase()}</SelectItem>}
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

  // The list is the default; `show=zoom` opens the zoomable view.
  const [params, setParams] = useSearchParams()
  const zoom = !routeKey && params.get("show") === "zoom"
  const viewSwitch = (
    <Segmented
      label="Page View"
      value={zoom ? "zoom" : "list"}
      options={[["list", "List"], ["zoom", "Zoom"]]}
      onChange={(v) => {
        if ((v === "zoom") !== zoom) setParams(v === "zoom" ? { show: v } : {})
      }}
    />
  )
  const onList = !routeKey && !zoom

  const [view, setView] = useState<ViewKey>("mine")
  const [text, setText] = useState("")
  const [q, setQ] = useState("")
  const [team, setTeam] = useState(ANY)
  const [status, setStatus] = useState(ANY)
  const [priority, setPriority] = useState(ANY)
  const [owner, setOwner] = useState(ANY)
  const [hasDecisions, setHasDecisions] = useState(ANY)
  const [repo, setRepo] = useState(ANY)
  const [job, setJob] = useState(ANY)
  const [groupBy, setGroupBy] = useState<"status" | "job">("status")
  const [mapKey, setMapKey] = useState("")
  const [offset, setOffset] = useState(0)
  // Bumped after a placement, so the list and its counts read again.
  const [placedTick, setPlacedTick] = useState(0)

  // With no map imported the job controls stay hidden and the page is as before.
  const maps = useAsync(() => (onList ? processMapApi.list() : Promise.resolve(null)), [onList])
  const mapList = maps.data ?? []
  const activeMap = mapList.find((m) => m.key === mapKey)?.key ?? mapList[0]?.key ?? ""
  const [detailAttempt, setDetailAttempt] = useState(0)
  const mapDetail = useAsync(
    () => (activeMap && onList ? processMapApi.get(activeMap) : Promise.resolve(null)),
    [activeMap, onList, detailAttempt],
  )
  const options = jobOptions(mapDetail.data)
  const mapped = mapList.length > 0
  const byJob = mapped && groupBy === "job"

  useEffect(() => {
    const timer = window.setTimeout(() => {
      setQ(text.trim())
      setOffset(0)
    }, 300)
    return () => window.clearTimeout(timer)
  }, [text])

  const query: WorkQuery = {
    q,
    view: view === TO_PLACE ? "all" : view,
    team: team === ANY ? undefined : team,
    status: status === ANY ? undefined : (status as WorkStatus),
    priority: priority === ANY ? undefined : Number(priority),
    owner: owner === ANY ? undefined : owner,
    has_decisions: hasDecisions === ANY ? undefined : hasDecisions === "yes",
    repo: repo === ANY ? undefined : repo,
    ...(mapped && activeMap ? { map: activeMap } : {}),
    // A job filter asks for placed work; the To place list is work with none.
    job: mapped && view !== TO_PLACE && job !== ANY ? job : undefined,
    placed: mapped && view === TO_PLACE ? "no" : undefined,
    group: byJob ? "job" : undefined,
    limit: PAGE_SIZE,
    offset,
  }
  // A ticket's own page reads only that ticket; the list loads when it is shown.
  const deps = [onList, q, view, team, status, priority, owner, hasDecisions, repo, job, groupBy, activeMap, mapped, placedTick]
  const counts = useAsync(() => (onList ? registryApi.workCounts(query) : Promise.resolve(null)), deps)
  const page = useAsync(() => (onList ? registryApi.workPage(query) : Promise.resolve(null)), [...deps, offset])

  if (routeKey) return <WorkTicketPage key={routeKey} routeKey={routeKey} />
  if (zoom) {
    return (
      <div className="mx-auto w-full max-w-[1500px] space-y-3 p-4 md:p-6">
        <div className="flex flex-wrap items-end justify-between gap-3">
          <div>
            <h1 className="text-2xl font-semibold tracking-tight">Work</h1>
            <p className="mt-1 text-sm text-muted-foreground">By what is being built.</p>
          </div>
          {viewSwitch}
        </div>
        <Suspense fallback={<Skeleton className="h-[520px] w-full" aria-busy="true" />}>
          <WorkZoom />
        </Suspense>
      </div>
    )
  }

  const items = page.data?.items ?? []
  const total = page.data?.total ?? 0

  const filter = (setter: (value: string) => void) => (value: string) => {
    setter(value)
    setOffset(0)
  }

  // Rows arrive ordered by status group, so each group is one run of rows.
  const groups: { status: WorkStatus; rows: WorkItem[] }[] = []
  for (const item of byJob ? [] : items) {
    const last = groups[groups.length - 1]
    if (last && last.status === item.status_group) last.rows.push(item)
    else groups.push({ status: item.status_group, rows: [item] })
  }
  // After a placement the list reads again; if that emptied the last page, step back one.
  const placedDone = () => {
    if (offset > 0 && items.length <= 1) setOffset(Math.max(0, offset - PAGE_SIZE))
    setPlacedTick((n) => n + 1)
  }
  const first = items.length === 0 ? 0 : offset + 1
  const last = offset + items.length
  const facets = counts.data

  return (
    <div className="p-0">
      <section className="min-w-0 overflow-hidden border-y bg-background">
        <div className="flex flex-wrap items-center gap-2 border-b px-4 py-2.5">
          <h1 className="mr-2 text-[15px] font-semibold">Work</h1>
          {viewSwitch}
          {[...VIEWS, ...(mapped ? [{ value: TO_PLACE as ViewKey, label: "To place" }] : [])].map((v) => (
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
              {v.value === TO_PLACE && facets && <span className="ml-1 tabular-nums">{facets.to_place}</span>}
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
          {mapped && mapList.length > 1 && (
            <FilterChip
              label="Map"
              anyLabel={activeMap}
              value={activeMap}
              onChange={(v) => {
                setMapKey(v === ANY ? "" : v)
                setJob(ANY)
                setOffset(0)
              }}
              options={mapList.map((m) => ({ value: m.key, label: m.name || m.key }))}
            />
          )}
          {mapped && view !== TO_PLACE && (
            <FilterChip label="Job" value={job} onChange={filter(setJob)} options={options} />
          )}
          {mapped ? (
            <FilterChip
              label="Group by"
              value={groupBy}
              onChange={(v) => {
                setGroupBy(v === "job" ? "job" : "status")
                setOffset(0)
              }}
              options={[
                { value: "status", label: "Status" },
                { value: "job", label: "Job" },
              ]}
              anyLabel="Status"
            />
          ) : (
            <span className="inline-flex h-7 items-center gap-1 rounded-md border border-dashed px-2.5 text-xs text-muted-foreground">
              Group by <b className="font-medium text-foreground">Status</b>
            </span>
          )}
        </div>

        {maps.error && (
          <p role="alert" className="px-4 py-3 text-sm text-destructive">
            Could not load the process maps, so job controls are hidden: {maps.error}
          </p>
        )}
        {mapDetail.error && (
          <p role="alert" className="px-4 py-3 text-sm text-destructive">
            Could not load the jobs of this map: {mapDetail.error}{" "}
            <button type="button" className="underline" onClick={() => setDetailAttempt((n) => n + 1)}>
              Retry
            </button>
          </p>
        )}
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

        {byJob &&
          groupByJob(items).map((process) => (
            <div key={process.id} data-process={process.title}>
              <div className="flex items-center gap-2 border-b bg-muted px-4 py-1.5 text-[13px] font-semibold">
                {process.title}
              </div>
              {process.jobs.map((j) => (
                <div key={j.key} data-job={j.key}>
                  {j.key !== "-" && j.key !== "none" && (
                    <div className="flex items-baseline gap-2 border-b bg-fill px-4 py-1 pl-7 text-xs font-medium">
                      {j.title}
                      {j.activity && <span className="font-normal text-muted-foreground">{j.activity}</span>}
                    </div>
                  )}
                  {j.rows.map((item) => (
                    <div key={item.id}>
                      <WorkRow item={item} />
                      {view === TO_PLACE && mapped && (
                        <PlaceControls
                          item={item}
                          mapKey={activeMap}
                          options={options}
                          onDone={placedDone}
                        />
                      )}
                    </div>
                  ))}
                </div>
              ))}
            </div>
          ))}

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
              <div key={item.id}>
                <WorkRow item={item} />
                {view === TO_PLACE && mapped && (
                  <PlaceControls item={item} mapKey={activeMap} options={options} onDone={placedDone} />
                )}
              </div>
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
    <div className="p-0">
      <div className="overflow-hidden border-y bg-background">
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
          <WorkDetail
            view={detail.data}
            onOpenDecision={setDecisionId}
            onSaved={() => setRefreshKey((key) => key + 1)}
          />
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
  "flex items-center gap-2 rounded-md px-1.5 py-1 text-[13px] text-foreground hover:bg-row-hover"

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

export type RelationGroup = { kind: string; items: RegistryObject[] }

/** A ticket's relations, one group per kind. A related ticket is the Work list's own row. */
export function Relations({ groups, onOpen }: { groups: RelationGroup[]; onOpen: (id: string) => void }) {
  const shown = groups.filter((g) => g.items.length > 0)
  return (
    <div className="border-b py-3">
      <h3 className="mb-2 px-[18px] text-[11px] font-medium tracking-wider text-muted-foreground uppercase">
        Relations
      </h3>
      {shown.length === 0 ? (
        <p className="px-[18px] text-[13px] text-muted-foreground">No parent, blockers or related work.</p>
      ) : (
        shown.map((group) => (
          <div key={group.kind} data-relation-kind={group.kind}>
            <div className="flex items-center gap-2 border-y bg-muted px-4 py-1 text-xs font-semibold">
              {group.kind}
              <span className="font-normal text-muted-foreground">{group.items.length}</span>
            </div>
            {group.items.map((obj) =>
              obj.kind === "work" && "status_group" in obj ? (
                <WorkRow key={obj.id} item={obj as WorkItem} className="last:border-b-0" />
              ) : (
                <div key={obj.id} className="px-2.5 py-0.5">
                  <RelationLink kind={KIND_SHORT[obj.kind] ?? obj.kind} obj={obj} onOpen={onOpen} />
                </div>
              ),
            )}
          </div>
        ))
      )}
    </div>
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
    entries.push({
      key: `c:${c.id}`,
      at: c.created_at,
      who,
      text: (
        <>
          <span className="font-medium">{who.name}</span> commented:
          <Markdown text={c.body} compact className="mt-1" />
        </>
      ),
    })
  }
  for (const [i, e] of (view.edits ?? []).entries()) {
    const who: Who = e.editor_kind === "agent" ? { kind: "agent", name: e.editor } : { kind: "person", name: e.editor }
    entries.push({
      key: `edit:${i}`,
      at: e.at,
      who,
      text: (
        <>
          <span className="font-medium">{e.editor}</span> edited the {editedFields(e.changed?.length ? e.changed : [e.field])}
          {e.written_to === "linear" ? " in Linear and here." : "."}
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
function WorkDetail({
  view,
  onOpenDecision,
  onSaved,
}: {
  view: WorkView
  onOpenDecision: (id: string) => void
  onSaved: () => void
}) {
  const work = view.work
  const parent = view.dependencies.parent
  const writer = whoOf(work)
  const prs = prLinks([...view.implementation.prs, work.pr].filter(Boolean), work.repo)
  const field = work.description_field ?? "body"
  const description = work[field] ?? ""
  const relations: RelationGroup[] = [
    { kind: "Parent", items: parent ? [parent] : [] },
    { kind: "Children", items: view.children },
    { kind: "Blocks", items: view.dependencies.blocks },
    { kind: "Blocked by", items: view.dependencies.blocked_by },
    { kind: "Related", items: view.dependencies.relates },
    { kind: "Documents", items: view.documents },
  ]
  const isLinear = work.source_system === "linear"
  const editable = work.source_system === "" || isLinear
  const [editing, setEditing] = useState(false)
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
        {editing ? (
          <WorkEditor
            workKey={workKey(work)}
            title={work.title}
            text={description}
            isLinear={isLinear}
            onCancel={() => setEditing(false)}
            onSaved={() => {
              setEditing(false)
              onSaved()
            }}
          />
        ) : (
          <div className="mt-1.5 flex items-start gap-3">
            <h1 className="min-w-0 flex-1 text-xl font-semibold break-words">{work.title}</h1>
            {editable && (
              <Button variant="outline" size="sm" onClick={() => setEditing(true)}>
                Edit
              </Button>
            )}
          </div>
        )}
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
        <JobField item={work} onChanged={onSaved} />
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
        {!editing && (
          <Section title={field === "goal" ? "Goal" : field === "summary" ? "Summary" : "Description"}>
            {description ? (
              <Markdown text={description} />
            ) : (
              <p className="text-[13px] text-muted-foreground">No description yet.</p>
            )}
          </Section>
        )}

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

        <Relations groups={relations} onOpen={onOpenDecision} />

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
                {e.text} <span className="text-xs text-muted-foreground">{localShortDate(e.at)}</span>
              </div>
            </div>
          ))}
        </Section>
      </div>
    </div>
  )
}

// ── the editor ────────────────────────────────────────────────────────

/**
 * A ticket's title and description as raw markdown. A ticket copied from
 * Linear is saved to Linear first and stored here only once Linear accepts it.
 * If the text changed since the editor opened, both versions are shown and
 * nothing is saved until the person chooses.
 */
export function WorkEditor({
  workKey: key,
  title,
  text,
  isLinear,
  onCancel,
  onSaved,
}: {
  workKey: string
  title: string
  text: string
  isLinear: boolean
  onCancel: () => void
  onSaved: () => void
}) {
  const [draftTitle, setDraftTitle] = useState(title)
  const [draftText, setDraftText] = useState(text)
  const [base, setBase] = useState({ title, text })
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [conflict, setConflict] = useState<{ title: string; text: string } | null>(null)
  const where = isLinear ? "Linear" : "Kory Source"

  async function save(against = base) {
    setSaving(true)
    setError(null)
    try {
      await registryApi.editWorkText(key, {
        title: draftTitle,
        text: draftText,
        base_title: against.title,
        base_text: against.text,
      })
      onSaved()
    } catch (err) {
      if (err instanceof WorkEditConflict) {
        setConflict(err.current)
      } else {
        setError(err instanceof Error ? err.message : String(err))
      }
    } finally {
      setSaving(false)
    }
  }

  return (
    <form
      className="mt-2 space-y-2"
      onSubmit={(e) => {
        e.preventDefault()
        void save()
      }}
    >
      <Input
        aria-label="Title"
        value={draftTitle}
        onChange={(e) => setDraftTitle(e.target.value)}
        className="text-base font-semibold"
      />
      <Textarea
        aria-label="Description (markdown)"
        value={draftText}
        onChange={(e) => setDraftText(e.target.value)}
        spellCheck
        className="min-h-[320px] font-mono text-[13px] leading-relaxed"
      />
      {conflict && (
        <div role="alert" className="space-y-2 rounded-md border border-warn-edge bg-warn-fill p-3 text-[13px]">
          <p className="font-medium">
            This ticket changed in {where} since you opened the editor. Nothing was saved.
          </p>
          <div className="grid gap-2 md:grid-cols-2">
            <div className="min-w-0">
              <p className="mb-1 text-xs text-muted-foreground">Now in {where}</p>
              {conflict.title !== base.title && <p className="mb-1 font-medium">{conflict.title}</p>}
              <pre className="max-h-64 overflow-auto rounded bg-background p-2 text-xs whitespace-pre-wrap">{conflict.text}</pre>
            </div>
            <div className="min-w-0">
              <p className="mb-1 text-xs text-muted-foreground">Your text (still in the editor)</p>
              <pre className="max-h-64 overflow-auto rounded bg-background p-2 text-xs whitespace-pre-wrap">{draftText}</pre>
            </div>
          </div>
          <div className="flex flex-wrap gap-2">
            <Button
              type="button"
              size="sm"
              disabled={saving}
              onClick={() => {
                const now = conflict
                setBase(now)
                setConflict(null)
                void save(now)
              }}
            >
              Save mine over it
            </Button>
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={saving}
              onClick={() => {
                setBase(conflict)
                setDraftTitle(conflict.title)
                setDraftText(conflict.text)
                setConflict(null)
              }}
            >
              Start from theirs
            </Button>
          </div>
        </div>
      )}
      {error && (
        <p role="alert" className="text-[13px] text-destructive">
          {error}
        </p>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <Button type="submit" size="sm" disabled={saving || !draftTitle.trim() || conflict !== null}>
          {saving ? "Saving…" : "Save"}
        </Button>
        <Button type="button" size="sm" variant="ghost" disabled={saving} onClick={onCancel}>
          Cancel
        </Button>
        <span className="text-xs text-muted-foreground">
          Markdown.{" "}
          {isLinear ? "Saved to Linear first, then here; if Linear refuses, nothing is saved." : "Saved here."}
        </span>
      </div>
    </form>
  )
}
