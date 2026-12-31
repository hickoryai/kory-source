import { Link, useLocation, useSearchParams } from "react-router"

import { LinkContext } from "@/zoom-map/link-context"
import { ProcessesView } from "@/zoom-map/views/processes"

import { mapRead } from "./zoom-host"

export function ProcessesZoom() {
  // A link from a decision: ``?decision=``.
  const [params, setParams] = useSearchParams()
  const visit = useLocation().key
  const decision = params.get("decision") ?? ""
  const leave = () =>
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev)
        next.delete("decision")
        return next
      },
      { replace: true },
    )
  return (
    <LinkContext value={Link}>
      <ProcessesView read={mapRead} linked={decision ? { decision, visit, leave } : undefined} />
    </LinkContext>
  )
}
