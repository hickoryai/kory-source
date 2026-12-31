import { useState } from "react"

import { useAsync } from "@/lib/hooks"

import type { MapRead } from "./data"

/**
 * The one place the planning views read their data. `retry` reads the same window again, and so
 * does a new `revision`, with what is on screen staying until the new read arrives.
 * The failure it answers stays in `error` while it runs, so its button stays on screen.
 */
export function useGraphRead(graph: MapRead["graph"], window?: string, decision?: string, revision?: number) {
  const [attempt, setAttempt] = useState(0)
  const read = useAsync(() => (decision ? graph(window, decision) : graph(window)), [window, decision, attempt, revision])
  const [failed, setFailed] = useState<{ read: string; error: string } | null>(null)
  // A new revision is a new read, so an error of the one before it does not come back.
  const reading = `${window} ${decision ?? ""} ${revision ?? ""}`
  // Forget it for another read, so that coming back does not show it again.
  if (failed && failed.read !== reading) setFailed(null)
  const retrying = read.loading && failed !== null && failed.read === reading
  const retry = () => {
    if (read.error === null) return
    setFailed({ read: reading, error: read.error })
    setAttempt((n) => n + 1)
  }
  return { ...read, error: retrying ? failed.error : read.error, retrying, retry }
}
