import { useMemo, useState } from "react"

import { Skeleton } from "@/components/ui/skeleton"

import { withErrors, type MapRead } from "../data"
import { itemId } from "../engine/model"
import { PlanZoom } from "../engine/plan-zoom"
import { TimeWindow, usePlanWindow } from "../engine/time-window"
import { useGraphRead } from "../use-plan-graph"
import { placedShare, processesGraph } from "./processes-model"
import { ReadError, TicketPage } from "./ticket-page"
import type { ViewProps } from "./steering"
import { useOlder } from "./zoom-older"

export interface ProcessesProps extends ViewProps {
  read: MapRead
  /**
   * Open at the ticket a decision belongs to. `visit` is new for each follow of a link, and
   * `leave` must drop this prop: the reader has chosen a time window of their own.
   */
  linked?: { decision: string; visit: string; leave: () => void }
}

export function ProcessesView({ read: asked, linked, revision, start, startVisit, ...steering }: ProcessesProps) {
  const read = withErrors(asked)
  const [chosen, choose] = usePlanWindow()
  // A link from a decision. The read answers which row it opens.
  const link = linked?.decision ?? ""
  // Never empty: an empty `wide` below means that no link asked for the whole graph.
  const visit = linked?.visit || `decision:${link}`
  // An older finished ticket is only in the whole graph. This holds the visit of
  // the link that asked for it, so the saved choice stays.
  const [wide, setWide] = useState("")
  if (wide && wide !== visit) setWide("")
  const widened = link !== "" && wide === visit
  const shownWindow = widened ? "all" : chosen
  const { data, loading, error, retrying, retry } = useGraphRead(read.graph, shownWindow, link, revision)
  const { older, all, decisionRows, open, error: olderError } = useOlder(data, read.graph)
  const graph = useMemo(() => (data ? processesGraph(data, older) : null), [data, older])
  // Picking a window leaves the link behind.
  const pickWindow = (v: string) => {
    if (link) linked!.leave()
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
        {...steering}
        // A link with no ticket here closes the one an earlier link opened.
        start={target ? itemId(target) : gone ? graph.root : start}
        startVisit={target || gone || !start ? visit : startVisit}
        decisions={decisionRows}
        renderItem={(item) => <TicketPage item={item} graph={graph} data={all!} read={read.work} />}
      />
    </div>
  )
}
