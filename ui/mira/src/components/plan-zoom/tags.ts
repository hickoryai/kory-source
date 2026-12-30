/** Where the chips of proposed and just filed boxes go. Pure: text is measured by the caller. */
import { clamp, type Box, type Measure, type Pose } from "./layout"

export interface Tag {
  key: string
  text: string
  x: number
  y: number
  w: number
  h: number
}
export interface Area {
  x: number
  y: number
  w: number
  h: number
}

export const TAG_HEIGHT = 16
/** A box wider than this is a card: its chip sits on its own top edge. */
const CARD = 40

const meets = (a: Area, b: Area) => a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h

/** What a reader reads on the panels: each title and each band that says something. */
export function written(P: Pose): Area[] {
  return P.panels.flatMap((p) => [
    { x: p.x, y: p.y, w: p.w, h: p.B.hd },
    ...Object.values(p.bands)
      .filter((v) => v.chips || v.text || v.empty)
      .map((v) => ({ x: p.x, y: v.y, w: p.w, h: v.h })),
  ])
}

/**
 * One chip for each proposed box, above a small box or else in the free room under it, clear of
 * the other boxes, of what is written and of each other. Where a panel has no such room, its
 * boxes share one chip that names them all.
 */
export function placeTags(P: Pose, measure: Measure): Tag[] {
  const read = written(P)
  const placed: (Tag & { panel: string; words: string[] })[] = []
  const wide = (text: string) => Math.min(P.width, Math.ceil(measure(text, 10.5, 600)) + 10)
  const sized = (b: Box, text: string, y: number) => {
    const w = wide(text)
    return { x: clamp(b.x + 2, 0, P.width - w), y, w, h: TAG_HEIGHT }
  }
  for (const b of P.boxes) {
    if (!b.item.proposed) continue
    const text = b.item.proposed === "new" ? "New" : `Filed ${b.item.name}`
    const put = (at: Area) => placed.push({ ...at, key: `${b.panel}|${b.item.key}`, text, panel: b.panel, words: [text] })
    if (b.w > CARD) {
      put(sized(b, text, Math.max(0, b.y - 5)))
      continue
    }
    const free = (at: Area) =>
      at.y >= 0 && at.y + at.h <= P.height && !placed.some((t) => meets(at, t)) && !read.some((r) => meets(at, r)) && !P.boxes.some((o) => o !== b && meets(at, o))
    const panel = P.by.get(b.panel)!
    const floor = panel.y + panel.B.hd + panel.B.why + panel.B.what
    let at = sized(b, text, b.y - TAG_HEIGHT - 1)
    for (let y = b.y + b.h + 1; !free(at) && y + TAG_HEIGHT <= floor; y++) at = sized(b, text, y)
    if (free(at)) {
      put(at)
      continue
    }
    const shared = placed.find((t) => t.panel === b.panel)
    if (!shared) {
      put(sized(b, text, clamp(b.y - TAG_HEIGHT - 1, 0, P.height - TAG_HEIGHT)))
      continue
    }
    shared.words.push(text)
    const news = shared.words.filter((w) => w === "New").length
    const keys = shared.words.filter((w) => w !== "New").map((w) => w.slice("Filed ".length))
    shared.text = [news ? (news > 1 ? `${news} New` : "New") : "", keys.length ? `Filed ${keys.join(", ")}` : ""].filter(Boolean).join(" · ")
    shared.w = wide(shared.text)
    shared.x = clamp(shared.x, 0, P.width - shared.w)
  }
  return placed.map(({ key, text, x, y, w, h }) => ({ key, text, x, y, w, h }))
}
