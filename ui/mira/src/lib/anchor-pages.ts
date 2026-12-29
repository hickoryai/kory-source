import { registryApi, type AnchorGroup } from "@/lib/api/registry"

export const ANCHOR_PAGE = 100

/** The most the route returns at once. */
const WIDEST_READ = 200

/** Enough for one large save. Records that move on every read must not keep the page reading. */
const MOST_READS = 6

export interface AnchorPage {
  items: AnchorGroup[]
  total: number
  offset: number
}

/** The page beside `shown`, or the first page. */
export interface WantedPage {
  shown?: AnchorPage
  forward?: boolean
}

/** A name for each record, in list order. The index id outlasts a rename of the file or symbol. */
function recordKeys(items: AnchorGroup[]): string[] {
  return items.flatMap((a) =>
    a.objects.map((o) => JSON.stringify([a.repo_platform, a.repo, ...(a.anchor_id ? [a.anchor_id] : [a.path, a.qualified_name]), o.id]),
    ),
  )
}

/** Records `from` up to `to`, still grouped by anchor. */
function cut(items: AnchorGroup[], from: number, to: number): AnchorGroup[] {
  let before = 0
  return items.flatMap((a) => {
    const objects = a.objects.slice(Math.max(0, from - before), Math.max(0, to - before))
    before += a.objects.length
    return objects.length ? [{ ...a, objects }] : []
  })
}

/** The page at `offset`. If the list got shorter than that, the last page it still has. */
async function readAt(offset: number, isOpen: () => boolean): Promise<AnchorPage> {
  let page = await registryApi.anchors(ANCHOR_PAGE, offset)
  while (isOpen() && offset > 0 && offset >= page.total) {
    offset = Math.max(0, page.total - ANCHOR_PAGE)
    page = await registryApi.anchors(ANCHOR_PAGE, offset)
  }
  return { ...page, offset }
}

/**
 * The first page, or the one beside the page on screen.
 *
 * The route cuts pages by position, so a record saved or removed since the last
 * read moves the edge. Each read therefore also asks for the edge record: the
 * one on screen next to the wanted page. If it is not where it was, the page
 * looks for it, or for the nearest one on screen that is left, and reads there.
 * The edge and the page come from one answer, so nothing between them is missed.
 */
export async function readAnchorPage({ shown, forward }: WantedPage, isOpen: () => boolean): Promise<AnchorPage> {
  if (!shown) return readAt(0, isOpen)
  // The records on screen, nearest to the wanted page first.
  const seen = recordKeys(shown.items)
  const start = forward ? shown.offset + seen.length - 1 : shown.offset
  if (forward) seen.reverse()

  const pageFrom = (edge: number) => (forward ? edge : Math.max(0, edge - ANCHOR_PAGE))
  let edge = start
  let from = pageFrom(edge)
  let limit = ANCHOR_PAGE + 1
  let misses = 0
  for (let reads = 0; reads < MOST_READS; reads++) {
    const page = await registryApi.anchors(limit, from)
    if (!isOpen() || page.total === 0) return { ...page, offset: 0 }
    const place = new Map<string, number>()
    recordKeys(page.items).forEach((key, n) => {
      // Two stored paths can resolve to one anchor. The record at the edge is the one meant.
      if (!place.has(key) || from + n === edge) place.set(key, n)
    })
    const nearest = seen.find((key) => place.has(key))
    if (nearest !== undefined) {
      const found = from + place.get(nearest)!
      if (found === edge && limit === ANCHOR_PAGE + 1) {
        if (!forward) return { items: cut(page.items, 0, ANCHOR_PAGE), total: page.total, offset: from }
        // Nothing comes after the edge any more.
        if (edge + 1 >= page.total) return readAt(Math.max(0, page.total - ANCHOR_PAGE), isOpen)
        return { items: cut(page.items, 1, ANCHOR_PAGE + 1), total: page.total, offset: edge + 1 }
      }
      edge = found
      from = pageFrom(edge)
      limit = ANCHOR_PAGE + 1
      continue
    }
    // Look on both sides of the old place, then where the new count says the edge went.
    misses += 1
    if (misses > 2) break
    const guess = misses === 1 ? start : start + page.total - shown.total
    from = Math.max(0, guess - ANCHOR_PAGE)
    limit = WIDEST_READ
  }
  // Too much changed to find the place again, so page by position.
  return readAt(forward ? start + 1 : Math.max(0, start - ANCHOR_PAGE), isOpen)
}
