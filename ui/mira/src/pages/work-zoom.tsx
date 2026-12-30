import { useCallback, useMemo } from "react"
import { useNavigate } from "react-router"

import { PlanZoom } from "@/components/plan-zoom/plan-zoom"
import { TimeWindow, usePlanWindow } from "@/components/plan-zoom/time-window"
import { Skeleton } from "@/components/ui/skeleton"
import { usePlanGraph } from "@/lib/api/plan-graph"

import { ReadError, TicketPage } from "./processes-zoom"
import { workGraph } from "./work-model"

export function WorkZoom() {
  const [chosen, choose] = usePlanWindow()
  const { data, loading, error, retrying, retry } = usePlanGraph(chosen)
  const graph = useMemo(() => (data ? workGraph(data) : null), [data])
  const navigate = useNavigate()
  const toProcesses = useCallback(() => navigate("/map?show=zoom"), [navigate])
  return (
    <div className="space-y-2" aria-busy={loading}>
      <TimeWindow value={chosen} onChange={choose} shown={data?.window} />
      {data && graph ? (
        <>
          {error && <ReadError retrying={retrying} onRetry={retry}>Could not load that time window. {error}</ReadError>}
          <PlanZoom
            graph={graph}
            label="Zoomable view of the work by state"
            beyond={toProcesses}
            decisions={data.decision_rows}
            renderItem={(item) => <TicketPage item={item} graph={graph} data={data} />}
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
