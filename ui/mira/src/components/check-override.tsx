import { useEffect, useRef, useState } from "react"

import { Button } from "@/components/ui/button"
import { Card } from "@/components/ui/card"
import { registryApi, type CheckOverride } from "@/lib/api/registry"
import { useAsync } from "@/lib/hooks"

// Kory Source decision checks (fork-owned; see FORK.md). The signed-in person's own
// switch past them, in force at once.

const NAMES: Record<string, string> = {
  switched_on: "Checks switched off",
  switched_off: "Checks switched on",
}

// The longest wait a browser timer can hold. A longer one would fire at once.
const LONGEST = 2 ** 31 - 1
const RETRY = 5000

const when = (seconds: number) => new Date(seconds * 1000).toLocaleString()

export function CheckOverrideCard() {
  const loaded = useAsync(() => registryApi.checkOverride())
  const [changed, setChanged] = useState<CheckOverride | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const state = changed ?? loaded.data
  // Counts the changes made here, so that a read that started before one is dropped.
  const changes = useRef(0)

  // The server turns the checks back on by itself. Read its state again then.
  const expires = state?.on ? state.expires_at : null
  useEffect(() => {
    if (!expires) return
    let timer: ReturnType<typeof setTimeout>
    let stopped = false
    const wait = (least: number) => {
      const left = expires * 1000 - Date.now() + 1000
      timer = setTimeout(left > LONGEST ? () => wait(1000) : read, Math.min(LONGEST, Math.max(least, left)))
    }
    const read = async () => {
      const before = changes.current
      // A click made this read old. Its change may fail, so the state must still be read again.
      const outdated = () => {
        if (!stopped && before !== changes.current) wait(RETRY)
        return stopped || before !== changes.current
      }
      try {
        const next = await registryApi.checkOverride()
        if (outdated()) return
        setError("")
        setChanged(next)
        // This clock can be ahead of the server's. Then the switch has not run out there yet.
        if (next.on && next.expires_at === expires) wait(RETRY)
      } catch {
        if (outdated()) return
        setError("Could not read the switch again.")
        wait(RETRY)
      }
    }
    wait(1000)
    return () => {
      stopped = true
      clearTimeout(timer)
    }
  }, [expires])

  const set = async (on: boolean) => {
    changes.current += 1
    setBusy(true)
    setError("")
    try {
      setChanged(await registryApi.setCheckOverride(on))
    } catch (err) {
      setError(err instanceof Error ? err.message : "The switch was not changed.")
    } finally {
      // A read that started while the change was on its way may hold the state before it.
      changes.current += 1
      setBusy(false)
    }
  }

  if (!state) {
    return loaded.error ? (
      <p className="text-sm text-destructive">Could not read the decision checks switch.</p>
    ) : null
  }
  return (
    <Card className="gap-2 p-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <p className="text-sm font-medium">
            Decision checks are {state.on ? "off" : "on"} for your work
          </p>
          <p className="text-sm text-muted-foreground">
            {state.on && state.expires_at ? `Back on at ${when(state.expires_at)}. ` : ""}
            Production data approval, access control and secrets always stay protected.
          </p>
        </div>
        <Button
          size="sm"
          variant={state.on ? "default" : "outline"}
          disabled={busy}
          onClick={() => void set(!state.on)}
        >
          {state.on ? "Switch checks on" : "Switch checks off"}
        </Button>
      </div>
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      {state.uses.length > 0 && (
        <details className="text-sm text-muted-foreground">
          <summary className="cursor-pointer">Recent uses ({state.uses.length})</summary>
          <ul className="mt-2 space-y-1">
            {state.uses.map((use, index) => (
              <li key={`${use.at}-${index}`}>
                {when(use.at)}: {NAMES[use.gate] ?? `${use.gate.replaceAll("_", " ")}, ${use.subject}`}
              </li>
            ))}
          </ul>
        </details>
      )}
    </Card>
  )
}
