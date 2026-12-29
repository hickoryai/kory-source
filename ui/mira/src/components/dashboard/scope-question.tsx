import { useEffect, useRef, useState } from "react"
import { Link } from "react-router"

import { Button } from "@/components/ui/button"
import { registryApi, type HeldScope } from "@/lib/api/registry"
import { decisionPath } from "@/lib/decision-links"

export const POLL_MS = 3000

/** The owner's switch of this decision to shared, while it waits. Nothing is shared until an
 *  agent of theirs has compared it and, when it changes another author's decision, they agree. */
export function ScopeQuestion({
  objectId,
  asked,
  onDone,
}: {
  objectId: string
  /** What the switch answered just now; without it, one that already waits is looked up. */
  asked: HeldScope | null
  /** The switch was made or dropped. */
  onDone: () => void
}) {
  const [held, setHeld] = useState(asked)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [ended, setEnded] = useState(false)
  const done = useRef(onDone)
  useEffect(() => {
    done.current = onDone
  })

  useEffect(() => {
    let stopped = false
    let timer: number | undefined
    let waiting = asked !== null
    const read = async () => {
      try {
        const now = (await registryApi.scopeQuestion(objectId)).held
        // One that ended is either made, or void because a compared decision changed.
        const made = now === null && waiting && (await registryApi.detail(objectId)).scope !== "personal"
        if (stopped) return
        setHeld(now)
        if (now === null) {
          if (made) done.current()
          else setEnded(waiting)
          return
        }
        waiting = true
        if (now.challenge === "ask_person") return
      } catch {
        if (stopped || !waiting) return
      }
      timer = window.setTimeout(() => void read(), POLL_MS)
    }
    if (asked?.challenge !== "ask_person") void read()
    return () => {
      stopped = true
      window.clearTimeout(timer)
    }
  }, [objectId, asked])

  if (ended) {
    return (
      <p className="mt-2 text-sm">
        Not shared. A decision that was being compared changed meanwhile. Change the scope again to share it.
      </p>
    )
  }
  if (held === null) return null

  const answer = async (choice: "keep" | "supersede") => {
    setBusy(true)
    setError(null)
    try {
      await registryApi.answerScopeQuestion(objectId, held.id, choice)
      setHeld(null)
      onDone()
    } catch (err) {
      setError(err instanceof Error ? err.message : "Request failed")
    } finally {
      setBusy(false)
    }
  }

  const comparing = held.challenge === "compare"
  return (
    <div role="region" aria-label="Sharing this decision" className="mt-2 rounded-md border p-3 text-sm">
      {comparing ? (
        <p>
          Not shared yet. Another person built this area, so one of your agents is comparing the decision with
          theirs. If no agent answers within a few minutes, the decision is shared without the check.
        </p>
      ) : (
        <>
          <p>Not shared yet. Sharing this decision changes decisions in an area that you did not build:</p>
          <ul className="my-2 space-y-2">
            {held.changes.map((change) => (
              <li key={change.decision_id}>
                <Link className="underline" to={decisionPath(change.decision_id)}>
                  {change.title || change.decision_id}
                </Link>
                {change.author && ` by ${change.author}`}. {change.effect}
                {change.decision_clause && (
                  <span className="block text-xs text-muted-foreground">
                    It says “{change.decision_clause}”. Yours says “{change.text_clause}”.
                  </span>
                )}
              </li>
            ))}
          </ul>
          <p>If you share it, it applies to everyone and the earlier authors are told.</p>
        </>
      )}
      <div className="mt-2 flex flex-wrap gap-2">
        {!comparing && (
          <Button size="sm" disabled={busy} onClick={() => void answer("supersede")}>
            Share it anyway
          </Button>
        )}
        <Button size="sm" variant="outline" disabled={busy} onClick={() => void answer("keep")}>
          Keep it Personal
        </Button>
      </div>
      {error && <p className="mt-2 text-xs text-destructive">{error}</p>}
    </div>
  )
}
