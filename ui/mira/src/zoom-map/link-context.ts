import { createContext, createElement, type ComponentType, type ReactNode } from "react"

export interface MapLinkProps {
  /** A path of Kory Source, such as `/work/lib-1` or `/decisions/ID`. */
  to: string
  className?: string
  children: ReactNode
}

const Anchor = ({ to, className, children }: MapLinkProps) => createElement("a", { className, href: to }, children)

/**
 * How the map draws a link to a page of Kory Source. A host with a router gives its own link;
 * without one the map draws a plain anchor.
 */
export const LinkContext = createContext<ComponentType<MapLinkProps>>(Anchor)

export { Anchor }
