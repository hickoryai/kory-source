import { useMemo, useState } from "react"

import { PlanZoom } from "@/components/plan-zoom/plan-zoom"
import { many } from "@/components/plan-zoom/model"
import { TimeWindow, usePlanWindow } from "@/components/plan-zoom/time-window"
import { Skeleton } from "@/components/ui/skeleton"
import { usePlanGraph } from "@/lib/api/plan-graph"
import { roadmapApi } from "@/lib/api/roadmap"
import { localDay } from "@/lib/date-window"
import { useAsync } from "@/lib/hooks"

import { TicketPage } from "./processes-zoom"
import { fmt } from "./roadmap-model"
import { roadmapGraph } from "./roadmap-zoom-model"
import { useOlder } from "./zoom-older"

export function RoadmapZoomView({ roadmap }: { roadmap: string }) {
  const [chosen, choose] = usePlanWindow()
  const { data, loading, error } = usePlanGraph(chosen)
  const { older, open, error: olderError } = useOlder(data)
  const found = useAsync(() => roadmapApi.milestones(roadmap), [roadmap, older.full?.as_of])
  // The read of another roadmap is still on screen until this one's arrives.
  const milestones = found.data?.roadmap.key === roadmap ? found.data.milestones : null
  const [unfolded, setUnfolded] = useState(false)
  const built = useMemo(
    () => (data ? roadmapGraph(data, { roadmap, milestones, older, unfolded }) : null),
    [data, roadmap, milestones, older, unfolded],
  )
  if (!data || !built) {
    return (
      <div className="space-y-2" aria-busy={loading}>
        <TimeWindow value={chosen} onChange={choose} />
        {loading ? (
          <Skeleton className="h-[520px] w-full" />
        ) : (
          <p className="text-sm text-destructive" role="alert">Could not load the roadmap zoom. {error}</p>
        )}
      </div>
    )
  }
  const { graph, detail, folded } = built
  const asOf = localDay(new Date(detail.as_of * 1000))
  return (
    <div className="space-y-2" aria-busy={loading}>
      <TimeWindow value={chosen} onChange={choose} shown={data.window} />
      {error && <p className="text-sm text-destructive" role="alert">Could not load that time window. {error}</p>}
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
