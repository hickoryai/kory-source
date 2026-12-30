import { useCallback, useMemo, useState } from "react"

import { planGraphApi, type PlanGraph } from "@/lib/api/plan-graph"
import { useAsync } from "@/lib/hooks"

import { olderRows, type Older } from "./zoom-older-rows"

const NONE: ReadonlySet<string> = new Set()

/**
 * The older boxes a reader opened in `data`. The whole graph is read once, when the first
 * group is opened, and again for each newer windowed read. A whole graph older than `data` is
 * not used. A new time window closes the groups again.
 */
export function useOlder(data: PlanGraph | null) {
  const window = data?.window ?? ""
  const [asked, setAsked] = useState({ window, ids: NONE })
  // Forget the opened groups, so that coming back to a window finds them closed.
  if (asked.window !== window) setAsked({ window, ids: NONE })
  const opened = asked.window === window ? asked.ids : NONE
  const wanted = opened.size > 0
  const [attempt, setAttempt] = useState(0)
  const full = useAsync(() => (wanted ? planGraphApi.graph("all") : Promise.resolve(null)), [wanted, window, data?.as_of, attempt])
  const failed = full.error !== null
  const open = useCallback(
    (id: string) => {
      // A tap after a failed read asks again.
      if (failed) setAttempt((n) => n + 1)
      setAsked((prev) => ({ window, ids: new Set([...(prev.window === window ? prev.ids : []), id]) }))
    },
    [window, failed],
  )
  const current = wanted && data && full.data && full.data.as_of >= data.as_of ? full.data : null
  const older = useMemo<Older>(() => ({ full: current, opened }), [current, opened])
  /** `data` with the opened rows, for an older ticket's own page. */
  const all = useMemo(() => {
    if (!data || !older.full) return data
    return { ...data, tickets: [...data.tickets, ...olderRows(data, older)] }
  }, [data, older])
  return { older, all, open, error: wanted ? full.error : null }
}
