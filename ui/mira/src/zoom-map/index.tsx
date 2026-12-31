/**
 * The zoom map as one package: the engine and its Roadmap, Processes and Work views.
 * The host passes every read in `read`; nothing here makes a request or needs a router.
 * Each export draws itself inside `.kory-map`, which `map.css` of the built package styles.
 */
import type { ComponentType, ReactNode } from "react"

import { PlanZoom, type PlanZoomProps } from "./engine/plan-zoom"
import { Anchor, LinkContext, type MapLinkProps } from "./link-context"
import { ProcessesView, type ProcessesProps } from "./views/processes"
import { RoadmapView, type RoadmapProps } from "./views/roadmap"
import { WorkView, type WorkProps } from "./views/work"

export interface HostProps {
  /** The host's own link for a path of Kory Source; a plain anchor when left out. */
  link?: ComponentType<MapLinkProps>
}

// The provider is always there, so that giving or dropping `link` keeps the map mounted.
function Surface({ link = Anchor, children }: HostProps & { children: ReactNode }) {
  return (
    <div className="kory-map">
      <LinkContext value={link}>{children}</LinkContext>
    </div>
  )
}

export const RoadmapMap = ({ link, ...props }: RoadmapProps & HostProps) => (
  <Surface link={link}>
    <RoadmapView {...props} />
  </Surface>
)

export const ProcessesMap = ({ link, ...props }: ProcessesProps & HostProps) => (
  <Surface link={link}>
    <ProcessesView {...props} />
  </Surface>
)

export const WorkMap = ({ link, ...props }: WorkProps & HostProps) => (
  <Surface link={link}>
    <WorkView {...props} />
  </Surface>
)

/** The engine alone, for a node set the host has prepared itself. */
export const ZoomMap = ({ link, ...props }: PlanZoomProps & HostProps) => (
  <Surface link={link}>
    <PlanZoom {...props} />
  </Surface>
)

export type { ZoomController } from "./engine/controller"
export type { PlanZoomProps } from "./engine/plan-zoom"
export type { ProposedTicket, ZoomGraph, ZoomItem, ZoomNode } from "./engine/types"
export type { MapRead, PlanDecision, PlanEpic, PlanGraph, PlanMap, PlanRoadmap, PlanTicket, RoadmapMilestone, TicketDetail } from "./data"
export type { MapLinkProps } from "./link-context"
export type { ProcessesProps } from "./views/processes"
export type { RoadmapProps } from "./views/roadmap"
export type { ViewProps } from "./views/steering"
export type { WorkProps } from "./views/work"
