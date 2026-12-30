import { useMemo, useState } from "react"

import { PlanZoom } from "@/components/plan-zoom/plan-zoom"
import { many } from "@/components/plan-zoom/model"
import { TimeWindow, usePlanWindow } from "@/components/plan-zoom/time-window"
import { Skeleton } from "@/components/ui/skeleton"
import { usePlanGraph } from "@/lib/api/plan-graph"
import { roadmapApi } from "@/lib/api/roadmap"
import { localDay } from "@/lib/date-window"
import { useAsync } from "@/lib/hooks"

import { ReadError, TicketPage } from "./processes-zoom"
import { fmt } from "./roadmap-model"
import { roadmapGraph } from "./roadmap-zoom-model"
import { useOlder } from "./zoom-older"

export function RoadmapZoomView({ roadmap }: { roadmap: string }) {
  const [chosen, choose] = usePlanWindow()
  const { data, loading, error, retrying, retry } = usePlanGraph(chosen)
  const { older, decisionRows, open, error: olderError } = useOlder(data)
  // The graph on screen; its milestones are read again with it.
  const snapshot = older.full ?? data
  const found = useAsync(
    async () => (snapshot ? { ...(await roadmapApi.milestones(roadmap)), snapshot } : null),
    [roadmap, snapshot],
  )
  // The read of another roadmap is still on screen until this one's arrives.
  const held = found.data?.roadmap.key === roadmap ? found.data : null
  const milestones = held?.milestones ?? null
  const current = held?.snapshot === snapshot
  const [unfolded, setUnfolded] = useState(false)
  const built = useMemo(() => {
    if (!data) return null
    // Dates read for an earlier graph fold nothing: the names stay, the dates wait.
    const dated = current ? milestones : (milestones?.map((m) => ({ ...m, date: null })) ?? null)
    return roadmapGraph(data, { roadmap, milestones: dated, older, unfolded })
  }, [data, roadmap, milestones, current, older, unfolded])
  if (!data || !built) {
    return (
      <div className="space-y-2" aria-busy={loading}>
        <TimeWindow value={chosen} onChange={choose} />
        {loading && !retrying ? (
          <Skeleton className="h-[520px] w-full" />
        ) : (
          <ReadError retrying={retrying} onRetry={retry}>Could not load the roadmap zoom. {error}</ReadError>
        )}
      </div>
    )
  }
  const { graph, detail, folded } = built
  const asOf = localDay(new Date(detail.as_of * 1000))
  return (
    <div className="space-y-2" aria-busy={loading}>
      <TimeWindow value={chosen} onChange={choose} shown={data.window} />
      {error && <ReadError retrying={retrying} onRetry={retry}>Could not load that time window. {error}</ReadError>}
      {olderError && <p className="text-sm text-destructive" role="alert">Could not load the older work. {olderError}</p>}
      {found.error && <p className="text-sm text-destructive" role="alert">Could not load the milestones. {found.error}</p>}
      {milestones && milestones.length > 0 && (
        <ul className="flex flex-wrap gap-x-3.5 gap-y-1 text-[13px]" aria-label="Milestones">
          {milestones.map((m) => (
            <li key={m.key}>
              ◇ {m.name} <span className="text-muted-foreground">{m.date ? fmt(m.date, asOf) : "no date"}</span>
            </li>
          ))}
        </ul>
      )}
      <PlanZoom
        graph={graph}
        label="Zoomable map of the roadmap and its work"
        onOlder={open}
        decisions={decisionRows}
        renderItem={(item) => <TicketPage item={item} graph={graph} data={detail} markIdle />}
      />
      {folded.length > 0 && (
        <div className="rounded-[6px] border bg-card px-2.5 py-2 text-[13px] text-muted-foreground">
          <button type="button" className="w-full text-left font-medium" aria-expanded={unfolded} onClick={() => setUnfolded(!unfolded)}>
            {unfolded ? "▾" : "▸"} Finished earlier · {many(folded.length, "initiative")}
          </button>
          {unfolded && <p className="mt-1 break-words">Shown above, muted: {folded.map((i) => i.name).join(", ")}.</p>}
        </div>
      )}
    </div>
  )
}
