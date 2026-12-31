import { useMemo } from "react"

import { Skeleton } from "@/components/ui/skeleton"

import { withErrors, type MapRead } from "../data"
import { PlanZoom } from "../engine/plan-zoom"
import { TimeWindow, usePlanWindow } from "../engine/time-window"
import { useGraphRead } from "../use-plan-graph"
import type { ViewProps } from "./steering"
import { ReadError, TicketPage } from "./ticket-page"
import { workGraph } from "./work-model"

export interface WorkProps extends ViewProps {
  read: MapRead
  /** Zooming out past the root: the host shows its Processes view. */
  onBeyond?: () => void
}

export function WorkView({ read: asked, onBeyond, revision, ...steering }: WorkProps) {
  const read = withErrors(asked)
  const [chosen, choose] = usePlanWindow()
  const { data, loading, error, retrying, retry } = useGraphRead(read.graph, chosen, undefined, revision)
  const graph = useMemo(() => (data ? workGraph(data) : null), [data])
  return (
    <div className="space-y-2" aria-busy={loading}>
      <TimeWindow value={chosen} onChange={choose} shown={data?.window} />
      {data && graph ? (
        <>
          {error && <ReadError retrying={retrying} onRetry={retry}>Could not load that time window. {error}</ReadError>}
          <PlanZoom
            graph={graph}
            label="Zoomable view of the work by state"
            beyond={onBeyond}
            {...steering}
            decisions={data.decision_rows}
            renderItem={(item) => <TicketPage item={item} graph={graph} data={data} read={read.work} />}
          />
        </>
      ) : loading && !retrying ? (
        <Skeleton className="h-[520px] w-full" />
      ) : (
        <ReadError retrying={retrying} onRetry={retry}>Could not load the work. {error}</ReadError>
      )}
    </div>
  )
}
