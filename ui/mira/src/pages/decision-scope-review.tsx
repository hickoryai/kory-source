import { useState } from "react"
import { Link } from "react-router"

import { Button } from "@/components/ui/button"
import { Card } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import {
  registryApi,
  type ScopeReview,
  type ScopeReviewDecision,
} from "@/lib/api/registry"
import { useAuth } from "@/lib/auth"
import { SCOPE_LABELS } from "@/lib/decision-format"
import { decisionPath } from "@/lib/decision-links"
import { useAsync } from "@/lib/hooks"

const REASONS: Record<string, string> = {
  replacement_link: "It replaces or is replaced by another decision.",
  open_conflict: "It has an open conflict.",
  area_challenge: "A question about its area is open.",
  scope_already_corrected: "Somebody already chose its scope.",
  same_text_by_another: "Another person's decision says the same.",
  no_public_wording: "Nobody else may read its wording.",
  names_a_person: "Its wording names a person.",
}

const decisions = (n: number) => `${n} ${n === 1 ? "decision" : "decisions"}`
const same = (typed: string, text: string) =>
  typed.trim().split(/\s+/).join(" ").replace(/\.+$/, "").toLowerCase() === text.toLowerCase()

/** The reader's own older decisions that would become Personal, until they answer. */
export function DecisionScopeReview() {
  const { user } = useAuth()
  // A new account starts afresh: it must never see what the last one was asked.
  return <ReaderReview key={user?.id} />
}

function ReaderReview() {
  const [version, setVersion] = useState(0)
  const reload = () => setVersion((n) => n + 1)
  const reviews = useAsync(() => registryApi.scopeReview(), [version])
  if (reviews.error)
    return (
      <Card role="region" aria-label="Your older decisions" className="gap-2 p-4 text-sm">
        <p>Could not check whether any of your older decisions wait for your answer.</p>
        <Button variant="outline" size="sm" className="self-start" onClick={reload}>
          Retry
        </Button>
      </Card>
    )
  return (
    <>
      {(reviews.data?.items ?? []).map((item) =>
        item.state === "approved" ? (
          <Card
            key={`${item.run} ${item.approval}`}
            role="region"
            aria-label="Approved changes to your older decisions"
            className="p-4 text-sm"
          >
            <p>
              You approved making {decisions(item.count)} Personal. The change is not made yet.
              Until then everyone can still read {item.count === 1 ? "it" : "them"}.
            </p>
            <p className="text-muted-foreground [overflow-wrap:anywhere]">
              Run <code>{item.run}</code>, approval <code>{item.approval}</code>
            </p>
          </Card>
        ) : (
          <Review key={`${item.run} ${item.digest}`} item={item} onAnswered={reload} />
        ),
      )}
    </>
  )
}

function Review({ item, onAnswered }: { item: ScopeReview; onAnswered: () => void }) {
  const [typed, setTyped] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const total = item.candidates.length
  const some = item.examples.length < total
  const shared = (item.outcomes.product ?? 0) + (item.outcomes.unclear ?? 0)

  const answer = async (send: () => Promise<unknown>) => {
    setBusy(true)
    setError("")
    try {
      await send()
      onAnswered()
    } catch {
      setError("Your answer was not saved. This preview may be out of date.")
    } finally {
      setBusy(false)
    }
  }

  return (
    <Card role="region" aria-label="Your older decisions" className="gap-3 p-4 text-sm">
      <div className="space-y-1">
        <h2 className="text-sm font-semibold">Your older decisions</h2>
        {item.state === "waiting" && (
          <p>
            {decisions(total)} of yours {total === 1 ? "looks" : "look"} like your own preference.
            If you approve, only you and admins can read {total === 1 ? "it" : "them"}. Nothing has
            changed yet.
          </p>
        )}
        {item.state === "out_of_date" && (
          <p>
            Some of these decisions changed after this preview was made, so it can no longer be
            approved. They stay as they are. A new preview can ask you again.
          </p>
        )}
        {item.state === "nothing" && <p>None of your older decisions would change.</p>}
        <dl className="flex flex-wrap gap-x-4 gap-y-1 text-muted-foreground">
          <Count label="Would become Personal" n={total} />
          <Count label="Stay shared" n={shared} />
          <Count label="Changed since" n={item.changed_since_preview} />
        </dl>
      </div>

      {total > 0 && (
        <div className="space-y-2">
          <h3 className="font-medium">{some ? "Examples" : "What would change"}</h3>
          <Decisions items={some ? item.examples : item.candidates} change />
          {some && (
            <details>
              <summary className="cursor-pointer py-1">All {total} that would change</summary>
              <Decisions items={item.candidates} change />
            </details>
          )}
        </div>
      )}
      {item.unclear.length > 0 && (
        <details>
          <summary className="cursor-pointer py-1">
            {item.unclear.length} unclear, {item.unclear.length === 1 ? "stays" : "stay"} shared
          </summary>
          <Decisions items={item.unclear} />
        </details>
      )}

      {item.approve_with && (
        <label className="block space-y-1">
          <span>
            To approve, type{" "}
            <code className="select-all [overflow-wrap:anywhere]">{item.approve_with}</code>
          </span>
          <Input
            value={typed}
            onChange={(event) => setTyped(event.target.value)}
            aria-label="Your approval"
            autoComplete="off"
            spellCheck={false}
          />
        </label>
      )}
      <div className="flex flex-col gap-2 sm:flex-row">
        {item.approve_with && (
          <Button
            className="w-full sm:w-auto"
            disabled={busy || !same(typed, item.approve_with)}
            onClick={() => void answer(() => registryApi.approveScopeReview(item, typed))}
          >
            Approve {total} {total === 1 ? "change" : "changes"}
          </Button>
        )}
        <Button
          variant="outline"
          className="w-full sm:w-auto"
          disabled={busy}
          onClick={() => void answer(() => registryApi.declineScopeReview(item))}
        >
          {item.state === "waiting" ? "Keep shared" : "Dismiss"}
        </Button>
      </div>
      {error && (
        <p role="alert" className="text-destructive">
          {error}{" "}
          <button type="button" className="underline" onClick={onAnswered}>
            Reload it
          </button>
        </p>
      )}
    </Card>
  )
}

function Count({ label, n }: { label: string; n: number }) {
  if (!n) return null
  return (
    <div className="flex gap-1">
      <dt>{label}:</dt>
      <dd>{n}</dd>
    </div>
  )
}

function Decisions({ items, change = false }: { items: ScopeReviewDecision[]; change?: boolean }) {
  return (
    <ul className="max-h-96 space-y-2 overflow-y-auto">
      {items.map((item) => (
        <li
          key={item.decision_id}
          className="flex flex-col gap-0.5 sm:flex-row sm:justify-between sm:gap-4"
        >
          <div className="min-w-0 [overflow-wrap:anywhere]">
            <Link className="underline" to={decisionPath(item.decision_id)}>
              {item.title || item.decision_id}
            </Link>
            {item.summary && <p className="text-muted-foreground">{item.summary}</p>}
            {!change && (
              <p className="text-muted-foreground">
                {REASONS[item.reason] ?? "It is not clearly a preference."}
              </p>
            )}
          </div>
          <span className="shrink-0 text-muted-foreground">
            {SCOPE_LABELS[item.scope] ?? item.scope}
            {change && " → Personal"}
          </span>
        </li>
      ))}
    </ul>
  )
}
