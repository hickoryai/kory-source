import { createContext, useContext } from "react"

/** Travel inside the canvas from an item's page: to a node, or `t:KEY` for an item. */
export const TravelContext = createContext<(id: string) => void>(() => {})
export const useZoomTravel = () => useContext(TravelContext)
