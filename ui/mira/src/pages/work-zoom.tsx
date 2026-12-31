import { useCallback } from "react"
import { Link, useNavigate } from "react-router"

import { LinkContext } from "@/zoom-map/link-context"
import { WorkView } from "@/zoom-map/views/work"

import { mapRead } from "./zoom-host"

export function WorkZoom() {
  const navigate = useNavigate()
  const toProcesses = useCallback(() => navigate("/map?show=zoom"), [navigate])
  return (
    <LinkContext value={Link}>
      <WorkView read={mapRead} onBeyond={toProcesses} />
    </LinkContext>
  )
}
