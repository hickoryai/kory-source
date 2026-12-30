/** A group's decisions in the side list: what each says, who decided it and when. */
import { Link } from "react-router"

import type { PlanGraph } from "@/lib/api/plan-graph"
import { decisionDate, PENDING_TITLE } from "@/lib/decision-format"
import { decisionPath } from "@/lib/decision-links"
import { ROBOT, whoOf } from "@/lib/who"

import { decisionsOf } from "./model"
import type { ZoomItem } from "./types"

/** Long lists are cut here; the groups themselves draw every box. */
export const SHEET_ROWS = 200

export function MoreRows({ total, zoomable }: { total: number; zoomable: boolean }) {
  if (total <= SHEET_ROWS) return null
  return (
    <li className="text-muted-foreground">
      {(total - SHEET_ROWS).toLocaleString("en-US")} more not listed.{zoomable && " Zoom in to reach them."}
    </li>
  )
}

export function DecisionRows({
  items,
  decisions,
  zoomable,
}: {
  items: ZoomItem[]
  decisions: PlanGraph["decision_rows"]
  zoomable: boolean
}) {
  const all = [...decisionsOf(items)]
  return (
    <>
      {all.slice(0, SHEET_ROWS).map(([id, tied]) => {
        const obj = decisions?.[id]
        const who = obj && whoOf(obj)
        const t = tied[0]!
        return (
          <li key={id} className="[overflow-wrap:anywhere]">
            <Link className="font-semibold underline underline-offset-2" to={decisionPath(id)}>
              {!obj ? (
                `Decision ${t.decisionIds.indexOf(id) + 1} on ${t.name}`
              ) : obj.plain_title_written === false ? (
                <span className="font-normal text-muted-foreground italic">{PENDING_TITLE}</span>
              ) : (
                obj.plain_title
              )}
            </Link>
            {obj && who && (
              <p>
                {who.kind === "agent" && `${ROBOT} `}
                {who.name} · {decisionDate(obj.source_created_at || obj.created_at)}
              </p>
            )}
            <p className="text-muted-foreground">
              On {t.name}
              {tied.length > 1 && ` and ${tied.length - 1} more`} · {t.title}
            </p>
          </li>
        )
      })}
      <MoreRows total={all.length} zoomable={zoomable} />
    </>
  )
}
