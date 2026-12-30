import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react"
import { useSearchParams } from "react-router"

import { Button } from "@/components/ui/button"
import { Sheet, SheetContent, SheetHeader, SheetTitle } from "@/components/ui/sheet"
import { Skeleton } from "@/components/ui/skeleton"
import { useAsync, useDocumentTitle } from "@/lib/hooks"
import {
  processMapApi,
  type JobDetail,
  type MapDetail,
  type MapGaps,
  type MapJobNode,
  type RaciLetter,
} from "@/lib/api/process-map"
import { cn } from "@/lib/utils"

import {
  LENSES,
  LETTERS,
  LETTER_NAME,
  differingRoles,
  flowOf,
  gapLabel,
  isJob,
  jobRaci,
  legendFor,
  matches,
  swatchOf,
  type FlowGroup,
  type Lens,
  type Swatch,
} from "./map-model"
import { ProcessesZoom } from "./processes-zoom"

// Colors the map uses. Set here so the page needs no new global token. Accountable
// is the app's own --raci-a.
const PALETTE =
  "[--raci-r:#2c6ac0] [--raci-c:#3f7a4a] [--raci-i:#8b948a] [--ok:#2f8a3d] [--violet:#6f52c4] [--empty:#dcdfd4] " +
  "dark:[--raci-r:#6ea8f0] dark:[--raci-c:#9cc29f] dark:[--raci-i:#69766b] dark:[--ok:#5fae6a] dark:[--violet:#b79cf0] dark:[--empty:#262f29]"

const LETTER_CLASS: Record<RaciLetter, string> = {
  A: "bg-[var(--raci-a)] text-attention-ink dark:text-black",
  R: "bg-[var(--raci-r)]/20 text-[var(--raci-r)] ring-1 ring-inset ring-[var(--raci-r)]",
  C: "bg-[var(--raci-c)]/15 text-[var(--raci-c)]",
  I: "text-[var(--raci-i)] ring-1 ring-inset ring-border",
}

/** One or more RACI letters. The list is the model; one letter is today's case. */
export function Letters({ letters, className }: { letters: RaciLetter[]; className?: string }) {
  return (
    <span className={cn("inline-flex gap-0.5", className)} data-letters={letters.join("")}>
      {letters.map((l) => (
        <span
          key={l}
          title={LETTER_NAME[l]}
          className={cn(
            "inline-grid size-[18px] place-items-center rounded-[5px] font-mono text-[11px] font-semibold",
            LETTER_CLASS[l],
          )}
        >
          {l}
        </span>
      ))}
    </span>
  )
}

const seg = "inline-flex max-w-full flex-wrap overflow-hidden rounded-[5px] border bg-card"
const segBtn =
  "h-8 px-3 text-xs font-medium text-muted-foreground whitespace-nowrap border-l border-t -mt-px first:border-l-0 aria-pressed:bg-accent aria-pressed:text-foreground"
const field = "h-8 min-w-0 rounded-[5px] border bg-card px-2.5 text-[13px]"
const card = "rounded-[6px] border bg-card"

function Segmented({
  value,
  options,
  onChange,
  label,
}: {
  value: string
  options: [string, string][]
  onChange: (v: string) => void
  label: string
}) {
  return (
    <div className={seg} role="group" aria-label={label}>
      {options.map(([v, l]) => (
        <button key={v} type="button" className={segBtn} aria-pressed={value === v} onClick={() => onChange(v)}>
          {l}
        </button>
      ))}
    </div>
  )
}

function Square({ swatch, said, dim, size = 17 }: { swatch: Swatch; said: boolean; dim?: boolean; size?: number }) {
  return (
    <span
      className={cn("inline-block shrink-0 rounded-[4px]", said && "outline-dashed outline-[1.5px] -outline-offset-[1.5px] outline-muted-foreground", dim && "opacity-20")}
      style={{ background: swatch.color, width: size, height: size }}
    >
      <span className="sr-only">{swatch.label}{said ? ", said by an agent, not confirmed" : ""}</span>
    </span>
  )
}

type PageView = "map" | "zoom"
/** The view a bare page address opens. */
const DEFAULT_VIEW = "map" as PageView
// A link that carries one of these was made for the Map view.
const MAP_PARAMS = ["map", "view", "by", "lens", "brand", "q", "role", "job", "panel", "open"]

/** The page holds two views: the Map, and the zoomable Processes view. */
export function MapPage() {
  const [params, setParams] = useSearchParams()
  const show = params.get("show")
  const view: PageView =
    show === "map" || show === "zoom" ? show : MAP_PARAMS.some((k) => params.has(k)) ? "map" : DEFAULT_VIEW
  const map = view === "map"
  // When a bare address would not open the Map, pin it, so clearing the Map's
  // last filter does not leave it.
  useEffect(() => {
    if (!map || show === "map" || DEFAULT_VIEW === "map") return
    setParams((prev) => new URLSearchParams([...prev, ["show", "map"]]), { replace: true })
  }, [map, show, setParams])
  const viewSwitch = (
    <Segmented
      label="Page View"
      value={view}
      options={[["map", "Map"], ["zoom", "Zoom"]]}
      onChange={(v) => {
        if (v !== view) setParams(v === DEFAULT_VIEW ? {} : { show: v })
      }}
    />
  )
  if (map) {
    return (
      <>
        <div className="mx-auto flex w-full max-w-[1500px] justify-end px-4 pt-4 md:px-6">{viewSwitch}</div>
        <MapScreen />
      </>
    )
  }
  return <ProcessesScreen viewSwitch={viewSwitch} />
}

function ProcessesScreen({ viewSwitch }: { viewSwitch: ReactNode }) {
  useDocumentTitle("Processes")
  return (
    <div className="mx-auto w-full max-w-[1500px] space-y-3 p-4 md:p-6">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">Processes</h1>
          <p className="mt-1 text-sm text-muted-foreground">By what the company runs.</p>
        </div>
        {viewSwitch}
      </div>
      <ProcessesZoom />
    </div>
  )
}

function MapScreen() {
  useDocumentTitle("Map")
  const [params, setParams] = useSearchParams()
  const set = useCallback(
    (patch: Record<string, string | null>) =>
      setParams(
        (prev) => {
          const next = new URLSearchParams(prev)
          for (const [k, v] of Object.entries(patch)) {
            if (v) next.set(k, v)
            else next.delete(k)
          }
          return next
        },
        { replace: true },
      ),
    [setParams],
  )

  const list = useAsync(() => processMapApi.list(), [])
  const requested = params.get("map") ?? ""
  const maps = list.data
  // A link to a map that is not in the list opens the first map instead.
  const key = maps?.some((m) => m.key === requested) ? requested : (maps?.[0]?.key ?? "")
  const stale = Boolean(maps && requested && requested !== key)
  useEffect(() => {
    if (stale) set({ map: null, open: null, job: null, role: null, brand: null, panel: null })
  }, [stale, set])
  const [reload, setReload] = useState(0)
  const detail = useAsync<MapDetail | null>(() => (key ? processMapApi.get(key) : Promise.resolve(null)), [key, reload])

  const view = params.get("view") === "grid" ? "grid" : "cards"
  const by = params.get("by") === "role" ? "role" : "flow"
  const lens = (LENSES.some((l) => l.value === params.get("lens")) ? params.get("lens") : "work") as Lens
  const brand = params.get("brand") ?? ""
  const q = params.get("q") ?? ""
  const role = params.get("role") ?? ""
  const jobId = params.get("job") ?? ""
  const gapsOpen = params.get("panel") === "gaps"
  const openProc = params.get("open") ?? ""

  const ready = detail.data && detail.data.map.key === key
  if (list.loading || (key && !ready && !detail.error)) {
    return (
      <div className="space-y-4 p-4 md:p-6" aria-busy="true">
        <Skeleton className="h-8 w-40" />
        <Skeleton className="h-40 w-full" />
      </div>
    )
  }
  if (list.error || detail.error) {
    return (
      <div className="p-4 md:p-6" role="alert">
        <h1 className="text-2xl font-semibold tracking-tight">Map</h1>
        <p className="mt-2 text-sm text-destructive">Could not load the map. {list.error ?? detail.error}</p>
      </div>
    )
  }
  const map = ready ? detail.data : null
  if (!list.data?.length || !map) {
    return (
      <div className="space-y-2 p-4 md:p-6">
        <h1 className="text-2xl font-semibold tracking-tight">Map</h1>
        <div className={cn(card, "p-7 text-center text-muted-foreground")}>
          <p className="font-medium text-foreground">No map imported yet</p>
          <p className="mt-1 text-sm">An admin loads a map file, and the company map shows here.</p>
        </div>
      </div>
    )
  }

  return (
    <MapView
      key={map.map.key}
      map={map}
      maps={list.data}
      state={{ view, by, lens, brand, q, role, jobId, gapsOpen, openProc }}
      set={set}
      onConfirmed={() => setReload((n) => n + 1)}
    />
  )
}

interface ViewState {
  view: "cards" | "grid"
  by: "flow" | "role"
  lens: Lens
  brand: string
  q: string
  role: string
  jobId: string
  gapsOpen: boolean
  openProc: string
}

function MapView({
  map,
  maps,
  state,
  set,
  onConfirmed,
}: {
  map: MapDetail
  maps: { key: string; name: string }[]
  state: ViewState
  set: (patch: Record<string, string | null>) => void
  onConfirmed: () => void
}) {
  const { view, by, lens, brand, q, role, jobId, gapsOpen, openProc } = state
  const jobs = useMemo(() => map.nodes.filter(isJob), [map])
  const flow = useMemo(() => flowOf(map), [map])
  const lensOn = view === "cards" && by === "flow"
  const found = useMemo(() => jobs.filter((j) => matches(j, q)), [jobs, q])
  const system = map.map.system
  const gapJobs = jobs.filter((j) => j.gaps > 0).length
  const effectiveLens: Lens = lens
  const legend = role
    ? [
        ...LETTERS.map((l) => ({ color: `var(--raci-${l.toLowerCase()})`, label: LETTER_NAME[l] })),
        { color: "var(--empty)", label: "Not on this job" },
      ]
    : legendFor(effectiveLens, system)

  const swatch = (j: MapJobNode): Swatch => {
    if (role) {
      const l = jobRaci(j.raci, brand).get(role)?.[0]
      return l ? { color: `var(--raci-${l.toLowerCase()})`, label: LETTER_NAME[l] } : { color: "var(--empty)", label: "Not on this job" }
    }
    return swatchOf(j, effectiveLens, system)
  }
  const openJob = (j: MapJobNode) => set({ job: j.ext_id, role: role || null, panel: null })

  const placed = jobs.reduce((n, j) => n + j.open_work, 0)
  const decisions = jobs.reduce((n, j) => n + j.decisions, 0)

  return (
    <div className={cn("mx-auto w-full max-w-[1500px] space-y-3 p-4 md:p-6", PALETTE)} data-map-page>
      <div className="flex flex-wrap items-end gap-x-4 gap-y-3">
        <div className="min-w-[200px] flex-1 basis-full sm:basis-0">
          <h1 className="text-2xl font-semibold tracking-tight">Map</h1>
          <p className="mt-1 text-sm text-muted-foreground">
            What {map.map.name} does, who answers for it, and the work and decisions on each job.
          </p>
        </div>
        {maps.length > 1 && (
          <Segmented
            label="Map"
            value={map.map.key}
            options={maps.map((m) => [m.key, m.name])}
            onChange={(v) => set({ map: v, open: null, job: null, role: null, brand: null })}
          />
        )}
        <Button variant="outline" size="sm" onClick={() => set({ panel: "gaps", job: null })}>
          <span className="size-2 rounded-full bg-destructive" aria-hidden />
          {gapJobs} jobs with a gap
        </Button>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <Segmented
          label="View"
          value={view}
          options={[["cards", "Cards"], ["grid", "RACI grid"]]}
          onChange={(v) => set({ view: v === "grid" ? "grid" : null })}
        />
        <Segmented
          label="Arrange"
          value={by}
          options={[["flow", "By flow"], ["role", "By role"]]}
          onChange={(v) => {
            if (v === by) return
            set({ by: v === "role" ? "role" : null, view: null })
          }}
        />
        {lensOn && <select
          className={field}
          aria-label="Color the map by"
          value={lens}
          disabled={Boolean(role)}
          onChange={(e) => set({ lens: e.target.value === "work" ? null : e.target.value })}
        >
          {LENSES.map((l) => (
            <option key={l.value} value={l.value}>
              {role ? `Color: ${role}` : l.label}
            </option>
          ))}
        </select>}
        {map.variants.length > 0 && (
          <select className={field} aria-label="Brand" value={brand} onChange={(e) => set({ brand: e.target.value || null })}>
            <option value="">Standard RACI</option>
            {map.variants.map((v) => (
              <option key={v} value={v}>
                {v}
              </option>
            ))}
          </select>
        )}
        <span className="flex-1" />
        <input
          className={cn(field, "w-full sm:w-48")}
          placeholder="Find a job"
          aria-label="Find a job"
          value={q}
          onChange={(e) => set({ q: e.target.value || null })}
        />
      </div>

      <div className="flex flex-wrap items-center gap-x-3.5 gap-y-1.5 text-xs text-muted-foreground" aria-label="Legend">
        {lensOn && legend.map((s) => (
          <span key={s.label} className="inline-flex items-center gap-1.5">
            <i className="inline-block size-3 rounded-[3px]" style={{ background: s.color }} />
            {s.label}
          </span>
        ))}
        {lensOn && <span className="inline-flex items-center gap-1.5">
          <i className="inline-block size-3 rounded-[3px] outline-dashed outline-[1.5px] -outline-offset-[1.5px] outline-muted-foreground" />
          Said by an agent
        </span>}
        {role && (
          <button type="button" className="rounded-[5px] bg-muted px-2 py-0.5 text-foreground" onClick={() => set({ role: null })}>
            {role} ✕
          </button>
        )}
      </div>

      <p className="flex flex-wrap gap-x-4 text-[13px] text-muted-foreground">
        <span><b className="font-mono text-foreground">{jobs.length}</b> jobs</span>
        <span><b className="font-mono text-foreground">{placed}</b> open tickets placed</span>
        <span><b className="font-mono text-foreground">{decisions}</b> decisions reach a job</span>
      </p>

      {jobs.length === 0 ? (
        <div className={cn(card, "p-7 text-center text-muted-foreground")}>This map has no jobs yet.</div>
      ) : view === "grid" ? (
        <RaciGrid map={map} flow={flow} brand={brand} q={q} onJob={openJob} />
      ) : by === "role" ? (
        <RoleCards map={map} jobs={found} searching={q !== ""} brand={brand} onRole={(r) => set({ role: r, by: null, job: null, panel: null })} />
      ) : (
        <div>
          {flow.map((g) => (
            <section key={g.name}>
              <h2 className="mt-7 mb-3 flex items-baseline gap-2.5 text-[11px] font-semibold uppercase tracking-[0.1em]">
                {g.name}
                <span className="text-xs font-normal normal-case tracking-normal text-muted-foreground">{g.note}</span>
                <span className="h-px flex-1 bg-border" />
              </h2>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-[repeat(auto-fill,minmax(270px,1fr))]">
                {g.processes.map((p, i) => {
                  const open = openProc === p.node.id
                  const gp = p.jobs.filter((j) => j.gaps > 0).length
                  return (
                    <div key={p.node.id} className={cn(open && "sm:col-span-full")}>
                      <button
                        type="button"
                        aria-expanded={open}
                        data-process={p.node.title}
                        onClick={() => set({ open: open ? null : p.node.id })}
                        className={cn(card, "block w-full p-3.5 text-left hover:border-input", open && "ring-2 ring-primary")}
                      >
                        <span className="flex items-baseline gap-2">
                          <span className="font-mono text-[11px] text-muted-foreground">{String(i + 1).padStart(2, "0")}</span>
                          <span className="flex-1 text-sm font-semibold">{p.node.title}</span>
                          <span className="text-[11px] text-muted-foreground">{open ? "Close" : "Open"}</span>
                        </span>
                        <span className="my-2 flex flex-wrap gap-x-3.5 text-xs text-muted-foreground">
                          <span><b className="font-mono text-foreground">{p.jobs.length}</b> jobs</span>
                          <span><b className="font-mono text-foreground">{p.jobs.reduce((n, j) => n + j.open_work, 0)}</b> open tickets</span>
                          <span><b className="font-mono text-foreground">{p.jobs.reduce((n, j) => n + j.decisions, 0)}</b> decisions</span>
                          {gp > 0 && <span className="text-destructive"><b className="font-mono">{gp}</b> with a gap</span>}
                        </span>
                        <span className="flex flex-wrap gap-1">
                          {p.jobs.map((j) => (
                            <Square key={j.id} swatch={swatch(j)} said={j.said_by === "agent" && !j.confirmed_by} dim={!matches(j, q)} />
                          ))}
                        </span>
                      </button>
                      {open && (
                        <div className={cn(card, "mt-3 grid grid-cols-1 gap-2.5 p-3 sm:grid-cols-[repeat(auto-fill,minmax(280px,1fr))]")}>
                          {p.activities.map((a) => (
                            <div key={a.id} className="rounded-[6px] border bg-muted/40 px-2 pb-2">
                              <h3 className="mx-1 mt-2.5 mb-1 flex gap-2 text-xs font-semibold">
                                {a.name || "Jobs"}
                                <span className="font-normal text-muted-foreground">{a.jobs.length}</span>
                              </h3>
                              {a.jobs.map((j) => {
                                const raci = jobRaci(j.raci, brand)
                                const who = [...raci].find(([, ls]) => ls.includes("R"))?.[0] ?? [...raci].find(([, ls]) => ls.includes("A"))?.[0] ?? ""
                                return (
                                  <button
                                    key={j.id}
                                    type="button"
                                    data-job={j.ext_id}
                                    onClick={() => openJob(j)}
                                    className={cn(
                                      "grid w-full grid-cols-[14px_minmax(0,1fr)_auto_8px] items-center gap-2 rounded-[5px] px-1.5 py-1.5 text-left text-[13px] hover:bg-accent",
                                      !matches(j, q) && "opacity-35",
                                      jobId === j.ext_id && "bg-accent",
                                    )}
                                  >
                                    <Square swatch={swatch(j)} said={j.said_by === "agent" && !j.confirmed_by} size={12} />
                                    <span className="truncate">{j.title}</span>
                                    <span className="flex gap-2 whitespace-nowrap text-[11px] text-muted-foreground">
                                      {j.open_work > 0 && <span>{j.open_work} open</span>}
                                      {who && <span>{who}</span>}
                                    </span>
                                    {j.gaps > 0 ? <span className="size-2 rounded-full bg-destructive" title="Has a gap" /> : <span />}
                                  </button>
                                )
                              })}
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                  )
                })}
              </div>
            </section>
          ))}
        </div>
      )}

      <p className="flex flex-wrap items-center gap-x-3.5 gap-y-1.5 pt-4 text-xs text-muted-foreground">
        {map.last_import && <span>Last import by {map.last_import.actor || "unknown"} on {new Date(map.last_import.at * 1000).toLocaleDateString()}.</span>}
        <span>
          {jobs.length} jobs · {map.roles.length} roles{map.variants.length > 0 && ` · ${map.variants.length} brands`}
        </span>
      </p>

      <Sheet modal={false} open={Boolean(jobId || gapsOpen)} onOpenChange={(o) => !o && set({ job: null, panel: null })}>
        <SheetContent side="right" aria-describedby={undefined} className={cn("gap-0 bg-popover p-0 data-[side=right]:w-full data-[side=right]:sm:max-w-[460px]", PALETTE)}>
          <SheetHeader className="shrink-0 border-b px-4 py-3.5">
            <SheetTitle>{gapsOpen ? "Gaps on the Map" : "Job"}</SheetTitle>
          </SheetHeader>
          <div className="min-h-0 flex-1 overflow-y-auto p-4">
            {gapsOpen ? (
              <GapsPanel mapKey={map.map.key} onShowGaps={() => set({ panel: null, view: null, by: null, role: null, lens: "gap" })} />
            ) : jobId ? (
              <JobPanel key={jobId} mapKey={map.map.key} map={map} jobId={jobId} brand={brand} onBrand={(b) => set({ brand: b || null })} onConfirmed={onConfirmed} />
            ) : null}
          </div>
        </SheetContent>
      </Sheet>
    </div>
  )
}

function RaciGrid({
  map,
  flow,
  brand,
  q,
  onJob,
}: {
  map: MapDetail
  flow: FlowGroup[]
  brand: string
  q: string
  onJob: (j: MapJobNode) => void
}) {
  const byId = new Map(map.nodes.map((n) => [n.id, n]))
  const span = 4 + map.roles.length
  const rows = flow.flatMap((g) => g.processes)
  return (
    <div className="max-h-none min-h-[200px] overflow-auto rounded-[6px] border bg-card md:max-h-[calc(100vh-300px)]" data-raci-grid>
      <table className="w-max min-w-full border-separate border-spacing-0 text-xs">
        <thead>
          <tr>
            <th className="sticky top-0 left-0 z-30 min-w-[150px] max-w-[170px] border-b bg-card px-2 py-1 text-left font-medium text-muted-foreground sm:min-w-[220px] sm:max-w-[290px]">Job</th>
            {["Open", "Decisions", "Gap"].map((h) => (
              <th key={h} className="sticky top-0 z-20 border-b bg-card px-2 py-1 text-left font-medium text-muted-foreground">{h}</th>
            ))}
            {map.roles.map((r) => (
              <th key={r.id} title={r.name} className="sticky top-0 z-20 h-[118px] w-7 min-w-7 border-b bg-card px-[3px] py-1.5 align-bottom font-medium text-muted-foreground">
                <div className="max-h-[106px] overflow-hidden text-ellipsis text-[11px] [transform:rotate(180deg)] [writing-mode:vertical-rl]">{r.name}</div>
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((p) => {
            const js = p.jobs.filter((j) => matches(j, q))
            if (!js.length) return null
            return [
              <tr key={p.node.id}>
                <td colSpan={span} className="sticky left-0 border-b bg-muted px-2 py-1 text-xs font-semibold">
                  {p.node.title} <span className="font-normal text-muted-foreground">· {js.length} jobs</span>
                </td>
              </tr>,
              ...js.map((j) => {
                const raci = jobRaci(j.raci, brand)
                const diff = differingRoles(j.raci, brand)
                const agent = byId.get(j.id)?.said_by === "agent" && !j.confirmed_by
                return (
                  <tr key={j.id} data-job={j.ext_id} onClick={() => onJob(j)} className="cursor-pointer hover:[&>td]:bg-accent">
                    <td className="sticky left-0 z-10 max-w-[170px] min-w-[150px] border-b bg-card px-2 py-1 sm:max-w-[290px] sm:min-w-[220px]">
                      <div className="flex items-start gap-1.5">
                        {agent && <span className="mt-[3px] inline-block size-2.5 shrink-0 rounded-[3px] outline-dashed outline-[1.5px] -outline-offset-[1.5px] outline-muted-foreground" title="Said by an agent" />}
                        <button type="button" className="min-w-0 break-words text-left" onClick={(e) => { e.stopPropagation(); onJob(j) }}>{j.title}</button>
                      </div>
                    </td>
                    <td className="border-b px-2 py-1 text-right font-mono text-muted-foreground">{j.open_work || ""}</td>
                    <td className="border-b px-2 py-1 text-right font-mono text-muted-foreground">{j.decisions || ""}</td>
                    <td className="border-b px-1 py-1 text-center">{j.gaps > 0 && <span className="inline-block size-2 rounded-full bg-destructive" title="Has a gap" />}</td>
                    {map.roles.map((r) => (
                      <td key={r.id} className={cn("border-b px-[3px] py-1 text-center", diff.has(r.name) && "bg-primary/10")} data-role={r.name}>
                        {raci.has(r.name) && <Letters letters={raci.get(r.name)!} />}
                      </td>
                    ))}
                  </tr>
                )
              }),
            ]
          })}
        </tbody>
      </table>
    </div>
  )
}

function RoleCards({
  map,
  jobs,
  searching,
  brand,
  onRole,
}: {
  map: MapDetail
  jobs: MapJobNode[]
  searching: boolean
  brand: string
  onRole: (name: string) => void
}) {
  const groups = new Map<string, typeof map.roles>()
  for (const r of map.roles) groups.set(r.group, [...(groups.get(r.group) ?? []), r])
  const racis = jobs.map((j) => ({ j, raci: jobRaci(j.raci, brand) }))
  if (searching && jobs.length === 0) {
    return <div className={cn(card, "mt-4 p-7 text-center text-muted-foreground")}>No job matches this search.</div>
  }
  return (
    <div>
      {[...groups].map(([g, roles]) => (
        <section key={g}>
          <h2 className="mt-7 mb-3 flex items-baseline gap-2.5 text-[11px] font-semibold uppercase tracking-[0.1em]">
            {g || "Roles"}
            <span className="h-px flex-1 bg-border" />
          </h2>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-[repeat(auto-fill,minmax(270px,1fr))]">
            {roles.map((r) => {
              const cnt: Record<RaciLetter, number> = { A: 0, R: 0, C: 0, I: 0 }
              let open = 0
              for (const { j, raci } of racis) {
                const ls = raci.get(r.name)
                if (!ls) continue
                for (const l of ls) cnt[l]++
                if (ls.includes("A") || ls.includes("R")) open += j.open_work
              }
              const total = LETTERS.reduce((n, l) => n + cnt[l], 0)
              return (
                <button key={r.id} type="button" data-role-card={r.name} onClick={() => onRole(r.name)} className={cn(card, "block w-full p-3 text-left hover:border-input")}>
                  <span className="flex items-baseline gap-2">
                    <b className="flex-1 text-sm">{r.name}</b>
                    {r.people > 0 && <span className="text-[11px] text-muted-foreground">{r.people} people</span>}
                  </span>
                  <span className="my-2 flex h-1.5 overflow-hidden rounded-full bg-[var(--empty)]">
                    {LETTERS.map((l) => (
                      <i key={l} style={{ width: `${total ? (cnt[l] / total) * 100 : 0}%`, background: `var(--raci-${l.toLowerCase()})` }} />
                    ))}
                  </span>
                  <span className="flex flex-wrap items-center gap-x-2.5 text-xs text-muted-foreground">
                    {LETTERS.map((l) => (
                      <span key={l} className="inline-flex items-center gap-1">
                        <Letters letters={[l]} /> {cnt[l]}
                      </span>
                    ))}
                    <span className="ml-auto">{open} open tickets</span>
                  </span>
                </button>
              )
            })}
          </div>
        </section>
      ))}
    </div>
  )
}

/** The true total of a job's list, with how many of it the panel shows when the list is cut. */
const shownOf = (shown: number, total: number) =>
  total > shown ? `${total.toLocaleString()} · showing ${shown.toLocaleString()}` : total.toLocaleString()

function JobPanel({
  mapKey,
  map,
  jobId,
  brand,
  onBrand,
  onConfirmed,
}: {
  mapKey: string
  map: MapDetail
  jobId: string
  brand: string
  onBrand: (b: string) => void
  onConfirmed: () => void
}) {
  const [bump, setBump] = useState(0)
  const { data, loading, error } = useAsync<JobDetail>(() => processMapApi.job(mapKey, jobId), [mapKey, jobId, bump])
  const [confirming, setConfirming] = useState(false)
  // Set after a successful confirm; the button stays off until the job reloads.
  const [confirmed, setConfirmed] = useState(false)
  const [confirmError, setConfirmError] = useState("")

  if (loading && !data) return <Skeleton className="h-40 w-full" />
  if (error || !data) return <p className="text-sm text-destructive" role="alert">Could not load this job. {error}</p>

  const j = data.job
  const raci = jobRaci(data.raci, brand)
  const diff = differingRoles(data.raci, brand)
  const agent = j.said_by === "agent" && !j.confirmed_by
  const path = [...j.context].reverse().map((c) => c.title)
  const confirm = async () => {
    setConfirming(true)
    setConfirmError("")
    try {
      await processMapApi.confirmJob(mapKey, jobId)
      setConfirmed(true)
      setBump((n) => n + 1)
      onConfirmed()
    } catch (e) {
      setConfirmError(e instanceof Error ? e.message : "Could not confirm")
    } finally {
      setConfirming(false)
    }
  }
  const sec = "mt-5 mb-2 text-[11px] font-medium uppercase tracking-[0.06em] text-muted-foreground"
  return (
    <div className="space-y-1 text-[13px]" data-job-panel={j.ext_id}>
      {path.length > 0 && <div className="text-xs text-muted-foreground">{path.join(" › ")}</div>}
      <h2 className="text-[17px] font-semibold leading-snug">{j.title}</h2>
      <div className="flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
        {j.system && <span className="rounded-[5px] border px-1.5">{j.system}</span>}
        <span className="font-mono">{j.ext_id}</span>
      </div>
      {agent && (
        <div className="mt-3 flex items-center gap-2.5 rounded-[6px] border border-dashed p-2.5">
          <span className="flex-1">An agent wrote this job. No person has confirmed it.</span>
          <Button size="sm" onClick={confirm} disabled={confirming || confirmed}>Confirm as mine</Button>
        </div>
      )}
      {confirmError && <p className="text-xs text-destructive" role="alert">{confirmError}</p>}

      <h3 className={sec}>Who</h3>
      {map.variants.length > 0 && (
        <Segmented label="Brand" value={brand} options={[["", "Standard"], ...map.variants.map((v): [string, string] => [v, v])]} onChange={onBrand} />
      )}
      {raci.size === 0 ? (
        <div className="mt-2 rounded-[6px] border p-2.5 text-muted-foreground">No roles are named on this job yet.</div>
      ) : (
        <div className="mt-2 rounded-[6px] border p-2.5">
          {[...raci].map(([name, letters]) => (
            <div key={name} className="flex items-center gap-2 py-0.5">
              <Letters letters={letters} />
              <span>{name}</span>
              <span className="text-[11px] text-muted-foreground">{letters.map((l) => LETTER_NAME[l]).join(", ")}</span>
              {diff.has(name) && <span className="ml-auto text-[11px] text-primary">differs from the standard</span>}
            </div>
          ))}
        </div>
      )}

      {data.gaps.length > 0 && (
        <>
          <h3 className={sec}>Gaps</h3>
          {data.gaps.map((g, i) => (
            <div key={i} className="mb-2 rounded-[6px] border border-destructive/50 bg-destructive/10 p-2.5">
              <b>{gapLabel(map, g)}</b>
              {typeof g !== "string" && g.variant && <span className="ml-1.5 text-[11px] text-muted-foreground">in {g.variant}</span>}
            </div>
          ))}
        </>
      )}

      <h3 className={sec}>Work <span className="normal-case tracking-normal">{shownOf(data.work.length, data.work_total)}</span></h3>
      {data.work.length === 0 ? (
        <p className="text-xs text-muted-foreground">No ticket sits on this job.</p>
      ) : (
        data.work.map((w) => (
          <div key={w.id} className="flex gap-2 py-0.5"><span className="font-mono text-xs text-muted-foreground">{w.ticket}</span><span className="truncate">{w.title}</span><span className="ml-auto text-xs text-muted-foreground">{w.status}</span></div>
        ))
      )}

      <h3 className={sec}>Decisions <span className="normal-case tracking-normal">{shownOf(data.decisions.length, data.decisions_total)}</span></h3>
      {data.decisions.length === 0 ? (
        <p className="text-xs text-muted-foreground">No decision reaches this job yet.</p>
      ) : (
        <>
          {data.decisions.map((d) => (
            <div key={d.id} className="flex gap-2 py-0.5"><span className="truncate">{d.title}</span><span className="ml-auto font-mono text-xs text-muted-foreground">{d.ticket}</span></div>
          ))}
          <p className="mt-1 text-[11px] text-muted-foreground">A decision reaches a job through its ticket.</p>
        </>
      )}

      {data.refs.length > 0 && (
        <>
          <h3 className={sec}>Standards, numbers and terms</h3>
          {data.refs.map((r, i) => (
            <div key={i} className="flex items-baseline gap-2 py-0.5">
              <span className="w-16 shrink-0 text-[11px] capitalize text-muted-foreground">{r.kind}</span>
              {/^https?:\/\//.test(r.url) ? <a className="text-primary hover:underline" href={r.url} target="_blank" rel="noreferrer noopener">{r.title}</a> : <span>{r.title}</span>}
            </div>
          ))}
        </>
      )}

      <h3 className={sec}>What an agent is told</h3>
      <pre className="whitespace-pre-wrap break-words rounded-[6px] bg-muted p-2.5 font-mono text-[11.5px] leading-relaxed">
        {typeof data.agent_brief === "string" ? data.agent_brief : JSON.stringify(data.agent_brief, null, 2)}
      </pre>
    </div>
  )
}

function GapsPanel({ mapKey, onShowGaps }: { mapKey: string; onShowGaps: () => void }) {
  const { data, loading, error } = useAsync<MapGaps>(() => processMapApi.gaps(mapKey), [mapKey])
  if (loading) return <Skeleton className="h-32 w-full" />
  if (error || !data) return <p className="text-sm text-destructive" role="alert">Could not load the gaps. {error}</p>
  const row = (title: string, n: number, why: string, clickable = false) => (
    <button
      type="button"
      disabled={!clickable || n === 0}
      onClick={onShowGaps}
      className={cn("mb-2 block w-full rounded-[6px] border p-2.5 text-left", n > 0 && "border-destructive/50 bg-destructive/10")}
    >
      <span className="flex gap-2"><b className="flex-1">{title}</b><b className="font-mono">{n}</b></span>
      <span className="text-xs text-muted-foreground">{why}</span>
    </button>
  )
  const sec = "mt-5 mb-2 text-[11px] font-medium uppercase tracking-[0.06em] text-muted-foreground"
  return (
    <div className="text-[13px]" data-gaps-panel>
      <p className="text-xs text-muted-foreground">Each rule runs on a job's standard RACI, then on each brand variation.</p>
      <h3 className={sec}>RACI rules</h3>
      {data.rules.map((r) => row(r.label, r.jobs, "Jobs that break this rule. Tap to color the map by gaps.", true))}
      <h3 className={sec}>Not on the map</h3>
      {row("Work on no job of this map", data.work_on_no_job.total, "Work that nobody on the map answers for.")}
      {row("Decisions that reach no job", data.decisions_on_no_job.total, "A rule with no job has no Accountable role to keep it true.")}
    </div>
  )
}
