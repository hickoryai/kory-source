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
  const [error, setError] = useState<{ id: string; message: string } | null>(null)
  const [ended, setEnded] = useState(false)
  const done = useRef(onDone)
  // Set while an answer is sent and after it was taken, so that no poll speaks over it.
  const answering = useRef<"no" | "sent" | "taken">("no")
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
        // One that ended was made, or was dropped through an agent, or is out of date.
        const made = now === null && waiting && (await registryApi.detail(objectId)).scope !== "personal"
        if (stopped || answering.current === "taken") return
        if (answering.current === "no") {
          setHeld(now)
          if (now === null) {
            if (made) done.current()
            else setEnded(waiting)
            return
          }
          waiting = true
        }
      } catch (err) {
        if (stopped || answering.current === "taken") return
        // Gone, or no longer theirs to read. Any other failure is tried again.
        if (
          answering.current === "no" &&
          err instanceof Error &&
          /^API error 40[34]\b/.test(err.message)
        ) {
          setHeld(null)
          return
        }
      }
      timer = window.setTimeout(() => void read(), POLL_MS)
    }
    void read()
    return () => {
      stopped = true
      window.clearTimeout(timer)
    }
  }, [objectId, asked])

  if (ended) {
    return (
      <p className="mt-2 text-sm">
        Not shared. The question was answered elsewhere, or it ended. To share the decision, change its scope again.
      </p>
    )
  }
  if (held === null) return null

  const answer = async (choice: "keep" | "supersede") => {
    answering.current = "sent"
    setBusy(true)
    setError(null)
    try {
      await registryApi.answerScopeQuestion(objectId, held.id, choice)
      answering.current = "taken"
      setHeld(null)
      onDone()
    } catch (err) {
      answering.current = "no"
      setError({ id: held.id, message: err instanceof Error ? err.message : "Request failed" })
    } finally {
      setBusy(false)
    }
  }

  const audience = held.scope === "org" ? "Organization" : "Repository"
  const comparing = held.challenge === "compare"
  return (
    // Keyed, so that a press begun on one question never answers another that a poll put here.
    <div
      key={held.id}
      role="region"
      aria-label="Sharing this decision"
      className="mt-2 rounded-md border p-3 text-sm"
    >
      {comparing ? (
        <p>
          Not shared yet. Another person built this area, so one of your agents is comparing the decision with
          theirs. If no agent answers within a few minutes, the decision is shared without the check.
        </p>
      ) : (
        <>
          <p>
            Not shared yet. Changing the scope from Personal to {audience} changes decisions in an area that you
            did not build:
          </p>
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
      {error?.id === held.id && <p className="mt-2 text-xs text-destructive">{error.message}</p>}
    </div>
  )
}
