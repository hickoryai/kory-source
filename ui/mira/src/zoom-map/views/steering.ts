import type { PlanZoomProps } from "../engine/plan-zoom"

/** What a host passes through a view to the engine, to steer it. */
export interface ViewProps extends Pick<PlanZoomProps, "start" | "startVisit" | "onController" | "mark" | "proposed" | "slot"> {
  /** A new number reads the data again, keeping the place on screen: after the host files a ticket. */
  revision?: number
}
