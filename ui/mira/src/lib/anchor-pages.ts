import { registryApi, type AnchorGroup } from "@/lib/api/registry"

export const ANCHOR_PAGE = 100

/** The most the route returns at once. */
const WIDEST_READ = 200

/** For one click, all of them counted. A list that moves on every read must not keep the page reading. */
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
  return items.flatMap((a) => {
    const anchor = a.anchor_id ? [a.anchor_id] : [a.path, a.qualified_name]
    return a.objects.map((o) => JSON.stringify([a.repo_platform, a.repo, ...anchor, o.id]))
  })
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

/**
 * Finds the records of `seen` in `rows` as a sequence, both in the same order.
 *
 * One name can come twice: two stored paths of a record can resolve to one
 * symbol. The order of the list never changes, so the longest common sequence
 * tells them apart. Returns the last record of `seen` that it holds, at its
 * earliest place, and how many it holds.
 */
function follow(seen: string[], rows: string[]): { index: number; at: number; count: number } | null {
  const longest = [new Array<number>(rows.length + 1).fill(0)]
  for (const key of seen) {
    const above = longest[longest.length - 1]
    const line = [0]
    rows.forEach((row, n) => line.push(row === key ? above[n] + 1 : Math.max(above[n + 1], line[n])))
    longest.push(line)
  }
  let i = seen.length
  let j = rows.length
  const count = longest[i][j]
  if (!count) return null
  while (longest[i][j - 1] === count) j--
  while (longest[i - 1][j] === count) i--
  return { index: i - 1, at: j - 1, count }
}

/**
 * The first page, or the one beside the page on screen.
 *
 * The route cuts pages by position, so a record saved or removed since the last
 * read moves the edge: the record on screen next to the wanted page. Each read
 * therefore also covers the edge. If it is not where it was, the page looks
 * around its old place, then where the new count puts it. If it is gone, the
 * nearest record on screen that is left takes its place. The edge and the page
 * come from one answer, so nothing between them is missed.
 */
export async function readAnchorPage({ shown, forward }: WantedPage, isOpen: () => boolean): Promise<AnchorPage> {
  if (!shown) return { ...(await registryApi.anchors(ANCHOR_PAGE, 0)), offset: 0 }

  // Toward the wanted page, so the edge is the last one.
  const toward = (keys: string[]) => (forward ? keys : keys.reverse())
  const seen = toward(recordKeys(shown.items))
  const start = forward ? shown.offset + seen.length - 1 : shown.offset
  const edgeGroup = forward ? shown.items.at(-1) : shown.items[0]

  /** Where the page beside `edge` starts. After the last record comes the last page again. */
  const pageFrom = (edge: number, total: number) =>
    Math.max(0, !forward ? edge - ANCHOR_PAGE : edge + 1 < total ? edge + 1 : total - ANCHOR_PAGE)
  /** The widest read, with the page beside `edge` in its middle in case the list moves again. */
  const around = (edge: number, total: number) => ({
    limit: WIDEST_READ,
    from: Math.max(0, pageFrom(edge, total) - (WIDEST_READ - ANCHOR_PAGE) / 2),
  })

  // A record without an index id has a name of its own, so the edge alone shows that nothing moved.
  let next = edgeGroup?.anchor_id
    ? around(start, shown.total)
    : { limit: ANCHOR_PAGE + 1, from: forward ? start : Math.max(0, start - ANCHOR_PAGE) }
  const tried = new Set<string>()
  // The nearest record found so far: its index in `seen` and its place in the list.
  let best = { index: -1, edge: start }
  let total = shown.total

  for (let left = MOST_READS; left > 0; left--) {
    const { limit, from } = next
    tried.add(`${limit}:${from}`)
    const page = await registryApi.anchors(limit, from)
    if (!isOpen() || page.total === 0) return { ...page, offset: 0 }
    total = page.total
    const rows = recordKeys(page.items)
    const end = from + rows.length
    /** The page beside `edge`, when this answer holds all of it. */
    const beside = (edge: number): AnchorPage | null => {
      const first = pageFrom(edge, total)
      const last = Math.min(first + ANCHOR_PAGE, total)
      if (first < from || last > end || first >= last) return null
      return { items: cut(page.items, first - from, last - from), total, offset: first }
    }

    const found = follow(seen, toward(rows))
    if (found) {
      const edge = forward ? from + found.at : end - 1 - found.at
      if (found.index >= best.index) best = { index: found.index, edge }
      // One record alone could be a lookalike, unless its name is its own.
      const sure = !edgeGroup?.anchor_id || found.count > 1 || seen.length === 1
      if (found.index === seen.length - 1 && sure) {
        const result = beside(edge)
        if (result) return result
        next = around(edge, total)
        continue
      }
    }
    // The edge is not here. Look where it can be, then settle for the nearest one found, or its old place.
    const probe = [around(start, total), around(start + total - shown.total, total)].find((r) => !tried.has(`${r.limit}:${r.from}`))
    if (probe && left > 2) {
      next = probe
      continue
    }
    const result = beside(best.edge)
    if (result) return result
    next = around(Math.min(best.edge, total - 1), total)
  }
  throw new Error("The list kept changing while this page loaded. Try again.")
}
