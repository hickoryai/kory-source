import { useMemo } from "react"
import { Link } from "react-router"

import { PlanZoom } from "@/components/plan-zoom/plan-zoom"
import { STATE_MARK } from "@/components/plan-zoom/model"
import { useZoomTravel } from "@/components/plan-zoom/travel"
import type { ZoomGraph, ZoomItem } from "@/components/plan-zoom/types"
import { Skeleton } from "@/components/ui/skeleton"
import { rowId, usePlanGraph, type PlanGraph } from "@/lib/api/plan-graph"
import { registryApi } from "@/lib/api/registry"
import { decisionPath, workPath } from "@/lib/decision-links"
import { useAsync } from "@/lib/hooks"

import { placedShare, processesGraph } from "./processes-model"

export function ProcessesZoom() {
  const { data, loading, error } = usePlanGraph()
  const graph = useMemo(() => (data ? processesGraph(data) : null), [data])
  if (loading) return <Skeleton className="h-[520px] w-full" aria-busy="true" />
  if (error || !data || !graph) {
    return <p className="text-sm text-destructive" role="alert">Could not load the processes. {error}</p>
  }
  if (!data.maps.length) {
    return (
      <div className="rounded-[6px] border bg-card p-7 text-center text-muted-foreground">
        <p className="font-medium text-foreground">No map imported yet</p>
        <p className="mt-1 text-sm">An admin loads a map file, and the processes show here.</p>
      </div>
    )
  }
  const share = placedShare(graph)
  return (
    <div className="space-y-2">
      {share.open > 0 && (
        <p className="text-[13px] text-muted-foreground">
          <b className="font-mono text-foreground">{share.placed.toLocaleString("en-US")}</b> of{" "}
          <b className="font-mono text-foreground">{share.open.toLocaleString("en-US")}</b> open tickets have a job.
        </p>
      )}
      <PlanZoom
        graph={graph}
        label="Zoomable map of processes and their work"
        renderItem={(item) => <TicketPage item={item} graph={graph} data={data} />}
      />
    </div>
  )
}

function Band({ name, children }: { name: string; children: React.ReactNode }) {
  return (
    <section className="grid grid-cols-[44px_minmax(0,1fr)] gap-2.5 border-b px-3 py-3 text-[13px] sm:grid-cols-[64px_minmax(0,1fr)] sm:px-3.5">
      <h3 className="text-xs font-semibold text-muted-foreground">{name}</h3>
      <div className="min-w-0 space-y-1.5 break-words">{children}</div>
    </section>
  )
}

/** One ticket, in the same four bands as every group above it. */
function TicketPage({ item, graph, data }: { item: ZoomItem; graph: ZoomGraph; data: PlanGraph }) {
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
              {roadmap.get(ref)?.title ?? ref} <small className="text-muted-foreground">{roadmap.get(ref)?.word}</small>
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
          jobs.map((id) => (
            <p key={id}>
              {go(id, graph.nodes.get(id)!.title)} <small className="text-muted-foreground">{graph.nodes.get(id)!.where.text}</small>
            </p>
          ))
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
