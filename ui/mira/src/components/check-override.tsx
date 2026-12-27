import { useEffect, useState } from "react"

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

const when = (seconds: number) => new Date(seconds * 1000).toLocaleString()

export function CheckOverrideCard() {
  const loaded = useAsync(() => registryApi.checkOverride())
  const [changed, setChanged] = useState<CheckOverride | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const state = changed ?? loaded.data

  // The server turns the checks back on by itself. Read its state again then.
  const expires = state?.on ? state.expires_at : null
  useEffect(() => {
    if (!expires) return
    const wait = Math.max(1000, expires * 1000 - Date.now() + 1000)
    // A longer timer than a browser can hold fires at once. A page is not open for 24 days.
    if (wait > 2 ** 31 - 1) return
    const timer = setTimeout(() => {
      registryApi.checkOverride().then(setChanged, () => setError("Could not read the switch again."))
    }, wait)
    return () => clearTimeout(timer)
  }, [expires])

  const set = async (on: boolean) => {
    setBusy(true)
    setError("")
    try {
      setChanged(await registryApi.setCheckOverride(on))
    } catch (err) {
      setError(err instanceof Error ? err.message : "The switch was not changed.")
    } finally {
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
