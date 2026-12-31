/** What the zoom engine draws: a prepared node set, its items and a level list. */

export type ZoomState = "progress" | "review" | "todo" | "done" | "canceled"

/** One box: the actual work at the bottom of the zoom. */
export interface ZoomItem {
  /** Names this item among all of them; not for showing. */
  key: string
  /** What a reader sees for it. Two items can share one. */
  name: string
  title: string
  state: ZoomState
  /** Days since it was opened; null when unknown. */
  age: number | null
  /** When it last moved, epoch seconds; null when unknown. */
  moved: number | null
  /** Key of the item it is part of. */
  parent?: string
  prUrl?: string
  decisionIds: string[]
  /** Ids this item links across to: node ids, or the ids of band chips. */
  links: string[]
  /** `new` is not filed yet: a dashed box, counted in no total. `filed` has just been filed. */
  proposed?: "new" | "filed"
  /** The ticket key a host filed it under. */
  filedKey?: string
  /** The `id` of the host's proposal this box or ticket answers. */
  proposalId?: string
  /** Added by the host, not read with the node set: there is no page to open. */
  noPage?: boolean
}

/** A ticket a host wants drawn at a place. The engine files nothing. */
export interface ProposedTicket {
  /** The host's own name for this proposal, kept from New to Filed. Its box is `t:new:ID`. */
  id: string
  /** Node id of the place it would go. */
  place: string
  title: string
  /** Its ticket key, once the host has filed it. */
  ticket?: string
}

/** A mark a node set writes into its own words, for the legend. */
export interface ZoomMark {
  mark: string
  word: string
}

export interface ZoomChip {
  /** A node id when tapping it can travel there, else any id items link to. */
  id: string
  label: string
}

/** A Why or Where band: chips, one line of text, or why it is empty. */
export interface ZoomBand {
  text?: string
  empty?: string
  chips?: ZoomChip[]
}

/** A state word the server decided, shown in place of the one read from the items. */
export interface ZoomStatus {
  mark: string
  word: string
  tone: string
}

/** A second mark on a box, beside its status. */
export interface ZoomFlag {
  mark: string
  word: string
  /** `idle` is drawn on the box itself; `mute` is said in words only. */
  tone: "idle" | "mute"
  /** How loud the box's edge and header are. Without it the flag is text only. */
  strength?: 1 | 2 | 3
}

export interface ZoomNode {
  id: string
  /** Key into the level list. */
  level: string
  title: string
  parent: string | null
  /** Empty at the last group level, where items are drawn as cards. */
  children: string[]
  /** Keys of every item under this node. */
  items: string[]
  why: ZoomBand
  where: ZoomBand
  /** Items with no place: drawn apart, dashed and colored by age. */
  loose?: boolean
  /** Root panels in different clusters that share items are tied by a line. */
  cluster?: string
  /** A date (YYYY-MM-DD) after which unfinished work is late. */
  due?: string
  /** Finished items the time window left out of `items`. */
  leftOut?: number
  /** `leftOut` is a floor: the groups' counts overlap. */
  leftOutAtLeast?: boolean
  /** Columns to lay children in, when the node set wants a fixed number. */
  columns?: number
  /** Shown in the What band when the node holds nothing. */
  emptyNote?: string
  status?: ZoomStatus
  flag?: ZoomFlag
  /** No work inside the time window: drawn muted. `leftOut` of it can then be opened. */
  quiet?: boolean
}

export interface ZoomLevel {
  key: string
  label: string
}

export interface ZoomGraph {
  root: string
  nodes: Map<string, ZoomNode>
  items: Map<string, ZoomItem>
  /** Outermost first; the last one names the item itself. */
  levels: ZoomLevel[]
  /** When the node set was read, epoch seconds. */
  asOf: number
  /** Legend entries of this node set's flags. */
  flags?: ZoomFlag[]
  /** Legend entries of the marks this node set writes into bands and chips. */
  marks?: ZoomMark[]
}

export type BandKey = "why" | "what" | "where" | "how"
export const BANDS: [BandKey, string][] = [
  ["why", "Why"],
  ["what", "What"],
  ["where", "Where"],
  ["how", "How"],
]
