import { useState } from "react"
import { Link } from "react-router"

import { Button } from "@/components/ui/button"
import { Card } from "@/components/ui/card"
import { registryApi, type DecisionNotice } from "@/lib/api/registry"
import { useAuth } from "@/lib/auth"
import { decisionPath } from "@/lib/decision-links"
import { useAsync } from "@/lib/hooks"

const EFFECTS: Record<DecisionNotice["relation"], string> = {
  narrows: "narrowed",
  widens: "widened",
  reverses: "replaced",
}

const keyOf = (notice: DecisionNotice) => `${notice.new_id} ${notice.old_id}`

/** Changes other people confirmed to the reader's decisions, until dismissed. */
export function DecisionNotices() {
  const { user } = useAuth()
  // A new account starts afresh: what one reader dismissed, another may not have.
  return <ReaderNotices key={user?.id} />
}

function ReaderNotices() {
  const notices = useAsync(() => registryApi.notices(), [])
  const [dismissed, setDismissed] = useState<ReadonlySet<string>>(new Set())
  const [failed, setFailed] = useState(false)
  const items = (notices.data?.items ?? []).filter((notice) => !dismissed.has(keyOf(notice)))
  if (items.length === 0) return null

  const dismiss = async (notice: DecisionNotice) => {
    try {
      await registryApi.dismissNotice(notice)
      setFailed(false)
      setDismissed((known) => new Set(known).add(keyOf(notice)))
    } catch {
      setFailed(true)
    }
  }

  return (
    <Card role="region" aria-label="Changes to your decisions" className="gap-2 p-4">
      <h2 className="text-sm font-semibold">Changes to your decisions</h2>
      <ul className="space-y-2">
        {items.map((notice) => (
          <li key={keyOf(notice)} className="flex items-start justify-between gap-3 text-sm">
            <span>
              {notice.by} {EFFECTS[notice.relation]}{" "}
              <Link className="underline" to={decisionPath(notice.old_id)}>
                {notice.old_title || notice.old_id}
              </Link>{" "}
              with{" "}
              <Link className="underline" to={decisionPath(notice.new_id)}>
                {notice.new_title || notice.new_id}
              </Link>
              .
            </span>
            <Button
              variant="ghost"
              size="sm"
              aria-label={`Dismiss the change to ${notice.old_title || notice.old_id}`}
              onClick={() => void dismiss(notice)}
            >
              Dismiss
            </Button>
          </li>
        ))}
      </ul>
      {failed && <p className="text-sm text-destructive">Could not dismiss it. Try again.</p>}
    </Card>
  )
}
