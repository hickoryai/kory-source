/** What Kory Source passes the map package: its own reads and its router's link. */
import { planGraphApi } from "@/lib/api/plan-graph"
import { registryApi } from "@/lib/api/registry"
import { roadmapApi } from "@/lib/api/roadmap"
import type { MapRead } from "@/zoom-map/data"

export const mapRead: MapRead = {
  graph: (window, decision) => (decision ? planGraphApi.graph(window, decision) : planGraphApi.graph(window)),
  work: (id) => registryApi.work(id),
  milestones: (roadmap) => roadmapApi.milestones(roadmap),
}
