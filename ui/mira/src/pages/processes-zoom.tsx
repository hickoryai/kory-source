import { useLayoutEffect, useMemo, useRef, useState } from "react"
import { Link, useLocation, useSearchParams } from "react-router"

import { PlanZoom } from "@/components/plan-zoom/plan-zoom"
import { itemId, STATE_MARK } from "@/components/plan-zoom/model"
import { useZoomTravel } from "@/components/plan-zoom/travel"
import { TimeWindow, usePlanWindow } from "@/components/plan-zoom/time-window"
import type { ZoomGraph, ZoomItem } from "@/components/plan-zoom/types"
import { Skeleton } from "@/components/ui/skeleton"
import { rowId, usePlanGraph, type PlanGraph } from "@/lib/api/plan-graph"
import { registryApi } from "@/lib/api/registry"
import { decisionPath, workPath } from "@/lib/decision-links"
import { useAsync } from "@/lib/hooks"

import { jobNodeId, placedShare, processesGraph } from "./processes-model"
import { useOlder } from "./zoom-older"

export function ProcessesZoom() {
  const [chosen, choose] = usePlanWindow()
  // A link from a decision: ``?decision=``. The read answers which row it opens.
  const [params, setParams] = useSearchParams()
  const visit = useLocation().key
  const link = params.get("decision") ?? ""
  // An older finished ticket is only in the whole graph. This holds the visit of
  // the link that asked for it, so the saved choice stays.
  const [wide, setWide] = useState("")
  if (wide && wide !== visit) setWide("")
  const widened = link !== "" && wide === visit
  const shownWindow = widened ? "all" : chosen
  const { data, loading, error, retrying, retry } = usePlanGraph(shownWindow, link)
  const { older, all, decisionRows, open, error: olderError } = useOlder(data)
  const graph = useMemo(() => (data ? processesGraph(data, older) : null), [data, older])
  // Picking a window leaves the link behind.
  const pickWindow = (v: string) => {
    if (link)
      setParams(
        (prev) => {
          const next = new URLSearchParams(prev)
          next.delete("decision")
          return next
        },
        { replace: true },
      )
    setWide("")
    choose(v)
  }
  // Until the read for this link is in, ``data`` may answer another one.
  const answer = link && data?.linked?.decision === link ? data.linked.row : null
  const target = answer && graph?.items.has(answer) ? answer : undefined
  const missed = Boolean(graph && answer !== null && !target)
  if (missed && answer && !widened && data!.window === chosen && chosen !== "all") setWide(visit)
  if (!data || !graph) {
    return (
      <div className="space-y-2" aria-busy={loading}>
        <TimeWindow value={shownWindow} onChange={pickWindow} />
        {loading && !retrying ? (
          <Skeleton className="h-[520px] w-full" />
        ) : (
          <ReadError retrying={retrying} onRetry={retry}>Could not load the processes. {error}</ReadError>
        )}
      </div>
    )
  }
  if (!data.maps.length) {
    return (
      <div className="space-y-2" aria-busy={loading}>
        <TimeWindow value={shownWindow} onChange={pickWindow} />
        {error && <ReadError retrying={retrying} onRetry={retry}>Could not load that time window. {error}</ReadError>}
        <div className="rounded-[6px] border bg-card p-7 text-center text-muted-foreground">
          <p className="font-medium text-foreground">No map imported yet</p>
          <p className="mt-1 text-sm">An admin loads a map file, and the processes show here.</p>
        </div>
      </div>
    )
  }
  const share = placedShare(graph)
  // No row at all, or none even in all time.
  const gone = missed && (answer === "" || (shownWindow === "all" && data.window === "all"))
  return (
    <div className="space-y-2" aria-busy={loading}>
      <TimeWindow value={shownWindow} onChange={pickWindow} shown={data.window} />
      {gone && (
        <p className="text-[13px] text-muted-foreground" role="status">That decision's ticket is not in this view.</p>
      )}
      {error && <ReadError retrying={retrying} onRetry={retry}>Could not load that time window. {error}</ReadError>}
      {olderError && <p className="text-sm text-destructive" role="alert">Could not load the older work. {olderError}</p>}
      {share.open > 0 && (
        <p className="text-[13px] text-muted-foreground">
          <b className="font-mono text-foreground">{share.placed.toLocaleString("en-US")}</b> of{" "}
          <b className="font-mono text-foreground">{share.open.toLocaleString("en-US")}</b> open tickets have a job.
        </p>
      )}
      <PlanZoom
        graph={graph}
        label="Zoomable map of processes and their work"
        onOlder={open}
        // A link with no ticket here closes the one an earlier link opened.
        start={target ? itemId(target) : gone ? graph.root : undefined}
        startVisit={visit}
        decisions={decisionRows}
        renderItem={(item) => <TicketPage item={item} graph={graph} data={all!} />}
      />
    </div>
  )
}

/** A failed graph read, with a way to ask for it again. */
export function ReadError({ retrying, onRetry, children }: { retrying: boolean; onRetry: () => void; children: React.ReactNode }) {
  const button = useRef<HTMLButtonElement>(null)
  // The read worked and this goes away: hand a focused Retry on to the chosen time window.
  useLayoutEffect(() => {
    const retryButton = button.current!
    return () => {
      if (document.activeElement !== retryButton) return
      retryButton.closest("[aria-busy]")?.querySelector<HTMLElement>('[aria-pressed="true"]')?.focus()
    }
  }, [])
  return (
    <p className="text-sm text-destructive" role="alert">
      {children}{" "}
      <button
        ref={button}
        type="button"
        className="underline underline-offset-2 aria-disabled:opacity-60"
        aria-disabled={retrying}
        onClick={retrying ? undefined : onRetry}
      >
        {retrying ? "Retrying…" : "Retry"}
      </button>
    </p>
  )
}

function Band({ name, children }: { name: string; children: React.ReactNode }) {
  return (
    <section className="grid grid-cols-[44px_minmax(0,1fr)] gap-2.5 border-b px-3 py-3 text-[13px] @min-[600px]:grid-cols-[64px_minmax(0,1fr)] @min-[600px]:px-3.5">
      <h3 className="text-xs font-semibold text-muted-foreground">{name}</h3>
      <div className="min-w-0 space-y-1.5 break-words">{children}</div>
    </section>
  )
}

/** A job a ticket sits on: a box of this canvas, else the job's panel on the Map. */
function JobPlace({ id, graph, data }: { id: string; graph: ZoomGraph; data: PlanGraph }) {
  const travel = useZoomTravel()
  const node = graph.nodes.get(id)
  const ref = id.slice(jobNodeId("").length)
  const mapKey = ref.slice(0, ref.indexOf("/"))
  const map = data.maps.find((m) => m.key === mapKey)
  const job = map?.jobs.find((j) => j.id === ref)
  return (
    <p>
      {node ? (
        <button type="button" className="text-left underline underline-offset-2" onClick={() => travel(id)}>{node.title}</button>
      ) : (
        <Link className="underline underline-offset-2" to={`/map?${new URLSearchParams({ show: "map", map: mapKey, job: ref.slice(mapKey.length + 1) })}`}>
          {job?.title ?? ref}
        </Link>
      )}{" "}
      <small className="text-muted-foreground">{node ? node.where.text : [map?.name, job?.activity].filter(Boolean).join(" · ")}</small>
    </p>
  )
}

/** One ticket, in the same four bands as every group above it. */
export function TicketPage({
  item,
  graph,
  data,
  markIdle,
}: {
  item: ZoomItem
  graph: ZoomGraph
  data: PlanGraph
  /** Mark an idle roadmap item. Only the roadmap's own view does. */
  markIdle?: boolean
}) {
  const travel = useZoomTravel()
  // The graph sends no descriptions or decision wording; the Work read does.
  const detail = useAsync(() => registryApi.work(item.key), [item.key])
  const work = detail.data?.work
  const text = work ? (work[work.description_field ?? "body"] as string | undefined)?.trim() : ""
  const wording = new Map((detail.data?.decisions ?? []).map((d) => [d.id, d.title]))
  const ticket = data.tickets.find((t) => rowId(t) === item.key)
  const roadmap = new Map(data.roadmaps.flatMap((r) => r.items.map((i) => [i.key, i] as const)))
  const epic = item.parent ? data.epics.find((e) => rowId(e) === item.parent) : undefined
  const jobs = item.links.filter((l) => l.startsWith("j:"))
  const go = (id: string, label: string) => (
    <button type="button" className="text-left underline underline-offset-2" onClick={() => travel(id)}>{label}</button>
  )
  const state = STATE_MARK[item.state]
  const source = /^https?:\/\//.test(work?.source_url ?? "") ? work!.source_url : ""
  return (
    <>
      <Band name="Why">
        {ticket?.items?.length ? (
          ticket.items.map((ref) => (
            <p key={ref}>
              {roadmap.get(ref)?.title ?? ref}{" "}
              {markIdle && roadmap.get(ref)?.idle && <small className="font-semibold" style={{ color: "var(--pz-idle)" }}>! Idle </small>}
              <small className="text-muted-foreground">{roadmap.get(ref)?.word}</small>
            </p>
          ))
        ) : (
          <p className="text-muted-foreground">On no roadmap item. A roadmap place is optional.</p>
        )}
        {epic && graph.items.has(rowId(epic)) && <p>Part of the epic {go(`t:${rowId(epic)}`, epic.title)}</p>}
        {epic && !graph.items.has(rowId(epic)) && <p>Part of the epic {epic.title}</p>}
      </Band>
      <Band name="What">
        <h2 className="text-[17px] leading-snug font-semibold">{item.title}</h2>
        <p>
          {state.mark} {item.name} · {state.word}
          {item.moved ? ` · moved ${new Date(item.moved * 1000).toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" })}` : ""}
        </p>
        {detail.loading ? (
          <Skeleton className="h-10 w-full" />
        ) : detail.error ? (
          <p className="text-muted-foreground">The description could not be loaded.</p>
        ) : (
          <p className="whitespace-pre-wrap">{text ? (text.length > 500 ? `${text.slice(0, 500)}…` : text) : "The ticket has no description."}</p>
        )}
      </Band>
      <Band name="Where">
        {jobs.length ? (
          jobs.map((id) => <JobPlace key={id} id={id} graph={graph} data={data} />)
        ) : (
          <p>
            <b>No place yet.</b> No job in any map holds this ticket.{item.age !== null && ` Opened ${item.age} days ago.`}
          </p>
        )}
      </Band>
      <Band name="How">
        <p>
          <Link className="underline underline-offset-2" to={workPath({ id: item.key, ticket: ticket?.id ? undefined : item.name })}>Open In Work</Link>
        </p>
        {source && (
          <p>
            <a className="underline underline-offset-2" href={source} target="_blank" rel="noreferrer noopener">
              {work!.source_system === "linear" ? "Open In Linear" : "Open Source"} ↗
            </a>
          </p>
        )}
        {item.prUrl ? (
          <p>
            <a className="underline underline-offset-2" href={item.prUrl} target="_blank" rel="noreferrer noopener">Pull request ↗</a>{" "}
            <small className="text-muted-foreground">{ticket?.pr?.state}</small>
          </p>
        ) : (
          <p className="text-muted-foreground">No pull request linked.</p>
        )}
        {item.decisionIds.length ? (
          <ul className="list-disc space-y-1 pl-4">
            {item.decisionIds.map((id, i) => (
              <li key={id}>
                <Link className="underline underline-offset-2" to={decisionPath(id)}>{wording.get(id) ?? `Decision ${i + 1}`}</Link>
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-muted-foreground">No decision recorded on this ticket.</p>
        )}
      </Band>
    </>
  )
}
