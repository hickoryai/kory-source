import type { PlanGraph } from "@/zoom-map/data"
import { useGraphRead } from "@/zoom-map/use-plan-graph"

import { fetchJson } from "./http"

// Kory Source planning graph read (fork-owned; see FORK.md). The shape is
// docs/plan-graph.md. Empty fields are left out of rows. The row types live with
// the map package, which draws them.

export { rowId, type PlanDecision, type PlanEpic, type PlanGraph, type PlanMap, type PlanRoadmap, type PlanTicket } from "@/zoom-map/data"

export const planGraphApi = {
  graph: (window = "90", decision = "") =>
    fetchJson<PlanGraph>(`/api/registry/plan/graph?${new URLSearchParams({ window, ...(decision ? { decision } : {}) })}`),
}

/** Kory Source's own planning read, for the hook the package also uses. */
export const usePlanGraph = (window?: string, decision?: string) =>
  useGraphRead((w, d) => (d ? planGraphApi.graph(w, d) : planGraphApi.graph(w)), window, decision)
