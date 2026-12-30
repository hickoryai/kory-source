/** How far back the planning views show finished tickets, and the choice this browser keeps. */
import { useState } from "react"

import { Segmented } from "@/components/ui/segmented"

const WINDOWS = [
  ["30", "30 Days", "from the last 30 days"],
  ["90", "90 Days", "from the last 90 days"],
  ["365", "1 Year", "from the last year"],
  ["all", "All Time", "from all time"],
] as const

export type PlanWindow = (typeof WINDOWS)[number][0]

const KEY = "kory-plan-window"
const isWindow = (v: unknown): v is PlanWindow => WINDOWS.some(([w]) => w === v)

function saved(): PlanWindow {
  try {
    const v = window.localStorage.getItem(KEY)
    return isWindow(v) ? v : "90"
  } catch {
    return "90"
  }
}

// eslint-disable-next-line react-refresh/only-export-components
export function usePlanWindow(): [PlanWindow, (v: string) => void] {
  const [chosen, setChosen] = useState(saved)
  const choose = (v: string) => {
    if (!isWindow(v)) return
    setChosen(v)
    try {
      window.localStorage.setItem(KEY, v)
    } catch {
      // A browser that refuses storage keeps the choice for this page only.
    }
  }
  return [chosen, choose]
}

/**
 * `shown` is the window of the data on screen, which lags `value` while a new one loads.
 * With no data there is none, and the buttons stay so another window can be picked.
 */
export function TimeWindow({ value, onChange, shown }: { value: PlanWindow; onChange: (v: string) => void; shown?: string }) {
  const words = WINDOWS.find(([w]) => w === shown)?.[2]
  return (
    <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1.5">
      <Segmented label="Finished Ticket Time Window" value={value} options={WINDOWS.map(([w, l]) => [w, l])} onChange={onChange} />
      {shown && (
        <p className="text-[13px] text-muted-foreground" aria-live="polite">
          Showing finished tickets <b className="font-semibold text-foreground">{words ?? shown}</b>. Open tickets always show.
        </p>
      )}
    </div>
  )
}
