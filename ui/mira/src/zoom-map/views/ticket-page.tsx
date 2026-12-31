import { useLayoutEffect, useRef } from "react"

import { Skeleton } from "@/components/ui/skeleton"
import { decisionPath, workPath } from "@/lib/decision-links"
import { useAsync } from "@/lib/hooks"

import { rowId, type MapRead, type PlanGraph } from "../data"
import { STATE_MARK } from "../engine/model"
import { useZoomTravel } from "../engine/travel"
import type { ZoomGraph, ZoomItem } from "../engine/types"
import { MapLink } from "../map-link"
import { jobNodeId } from "./processes-model"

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
        <MapLink className="underline underline-offset-2" to={`/map?${new URLSearchParams({ show: "map", map: mapKey, job: ref.slice(mapKey.length + 1) })}`}>
          {job?.title ?? ref}
        </MapLink>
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
  read,
  markIdle,
}: {
  item: ZoomItem
  graph: ZoomGraph
  data: PlanGraph
  read: MapRead["work"]
  /** Mark an idle roadmap item. Only the roadmap's own view does. */
  markIdle?: boolean
}) {
  const travel = useZoomTravel()
  // The graph sends no descriptions or decision wording; the Work read does.
  const detail = useAsync(() => read(item.key), [item.key])
  const work = detail.data?.work
  const text = work ? work[work.description_field ?? "body"]?.trim() : ""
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
          <MapLink className="underline underline-offset-2" to={workPath({ id: item.key, ticket: ticket?.id ? undefined : item.name })}>Open In Work</MapLink>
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
                <MapLink className="underline underline-offset-2" to={decisionPath(id)}>{wording.get(id) ?? `Decision ${i + 1}`}</MapLink>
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
