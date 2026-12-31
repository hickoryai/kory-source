import { createElement, useContext } from "react"

import { LinkContext, type MapLinkProps } from "./link-context"

export function MapLink(props: MapLinkProps) {
  return createElement(useContext(LinkContext), props)
}
