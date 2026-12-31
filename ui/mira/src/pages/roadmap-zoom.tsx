import { Link } from "react-router"

import { LinkContext } from "@/zoom-map/link-context"
import { RoadmapView } from "@/zoom-map/views/roadmap"

import { mapRead } from "./zoom-host"

export function RoadmapZoomView({ roadmap }: { roadmap: string }) {
  return (
    <LinkContext value={Link}>
      <RoadmapView read={mapRead} roadmap={roadmap} />
    </LinkContext>
  )
}
