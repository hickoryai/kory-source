import { registryApi, type AnchorGroup } from "@/lib/api/registry"

export const ANCHOR_PAGE = 100

/** The most the route returns at once. */
const WIDEST_READ = 200

/** For one click, all of them counted. A list that moves on every read must not keep the page reading. */
const MOST_READS = 6

/** Minimum local context to retain when a recovered edge's path changes. */
const MIN_BOUNDARY_CONTEXT = 2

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

interface Name {
  key: string
  repoKey: string
  anchorId: string
  path: string
  /** No other record has this name. Two stored paths of one record can share an index id. */
  own: boolean
}

/** A name for each record, in list order. The index id outlasts a rename of the file or symbol. */
function recordNames(items: AnchorGroup[]): Name[] {
  return items.flatMap((a) => {
    const anchor = a.anchor_id ? [a.anchor_id] : [a.path, a.qualified_name]
    const repo = [a.repo_platform, a.repo]
    const repoKey = JSON.stringify(repo)
    return a.objects.map((o) => ({
      key: JSON.stringify([...repo, ...anchor, o.id]),
      repoKey,
      anchorId: a.anchor_id,
      path: a.path,
      own: !a.anchor_id,
    }))
  })
}

function sameStoredFile(a: Name, b: Name): boolean {
  return a.repoKey === b.repoKey && a.path === b.path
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

/** A record of `seen` in an answer: its index in `seen`, its place in `rows`, and if it is likely that record. */
interface Match {
  index: number
  at: number
  sure: boolean
  /** The answer holds a record with a name of its own, so no new row before the match is overlooked. */
  tied: boolean
  /** Keep this boundary before later lookalikes or new rows. */
  beforeGap?: boolean
}

function containsPage(seen: Name[], rows: Name[], start: number): boolean {
  return start >= 0 && seen.every((name, index) => name.key === rows[start + index]?.key)
}

/** A contiguous stretch of surviving rows that spans the displayed page in order. */
function survivingPage(seen: Name[], rows: Name[], edge: number): Name[] {
  let index = seen.length - 1
  for (let at = edge; at >= 0 && index >= 0; at--) {
    // A pair of lookalikes can have the same offsets in both reads. Require most of the displayed page.
    if (seen[0].key === rows[at].key && edge - at + 1 > seen.length / 2) return rows.slice(at, edge + 1)
    while (index >= 0 && seen[index].key !== rows[at].key) index--
    index--
  }
  return []
}

/**
 * Finds the last record of `seen` that `rows` still holds. Both run toward the wanted page.
 *
 * A record with a name of its own is where its name is. After the last of those,
 * a name can also belong to a lookalike, so those records are matched in order.
 *
 * A row that was not on screen ends the match, because lookalikes could follow it.
 * Only if the edge is then at `expected`, where the count puts it, was that row
 * added among the records on screen.
 */
function locate(seen: Name[], rows: Name[], expected: number): Match | null {
  const found = locateByKey(seen, rows, expected)
  const last = seen.length - 1
  if (!found || found.tied || found.index !== last || rows[found.at].path === seen[last].path) return found

  // A later key-only match can obscure the original edge, even within one run.
  // An exact stored path can identify a lone survivor in that comparison.
  const earlier = match(seen, rows, -1, 0, found.at, -1, true)
  return earlier ? { ...earlier, sure: true, beforeGap: true } : found
}

function locateByKey(seen: Name[], rows: Name[], expected: number): Match | null {
  const places = new Map(rows.map((row, at) => [row.key, at]))
  const pivot = seen.reduce((found, name, index) => (name.own && places.has(name.key) ? index : found), -1)
  const start = pivot < 0 ? 0 : places.get(seen[pivot].key)! + 1

  const edge = seen[seen.length - 1]
  const across = match(seen, rows, pivot, start, rows.length, expected)
  if (across?.sure && across.index === seen.length - 1 && across.at === expected) return across

  const names = new Set(seen.map((name) => name.key))
  const runEnd = (from: number) => {
    let to = from
    while (to < rows.length && names.has(rows[to].key)) to++
    return to
  }
  if (pivot >= 0) return match(seen, rows, pivot, start, runEnd(start)) ?? { index: pivot, at: start - 1, sure: true, tied: true }

  let from = 0
  while (from < rows.length && !names.has(rows[from].key)) from++
  const to = runEnd(from)
  const first = match(seen, rows, pivot, from, to)
  if (!first || containsPage(seen, rows, first.at + 1 - seen.length)) return first

  // The whole displayed page can disambiguate an initial run of lookalikes. A partial run can still hide a new row.
  const continuation = new Map<string, { first: number; last: number }>()
  for (let index = first.index + 1; index < seen.length; index++) {
    const key = seen[index].key
    const previous = continuation.get(key)
    continuation.set(key, { first: previous?.first ?? index, last: index })
  }
  let continuesAcrossGap = false
  let edgeAcrossGap = false
  let earliest = Infinity
  for (let at = to + 1; at + seen.length <= rows.length; at++) {
    if (containsPage(seen, rows, at)) {
      const completeEdge = at + seen.length - 1
      const complete = { index: seen.length - 1, at: completeEdge, sure: true, tied: false }
      if (first.index === seen.length - 1 && rows[first.at].path !== edge.path &&
          seen.every((name, index) => name.path === rows[at + index].path)) return complete
      const coversMost = first.score > seen.length / 2
      // A suffix can be a run of lookalikes. Weigh its ordered matches against
      // how much closer the complete page ends to the count-adjusted edge.
      const completeAdvantage = Math.abs(first.at - expected) - Math.abs(completeEdge - expected)
      const reachesEdge = first.index === seen.length - 1 &&
        (coversMost || first.score > Math.max(2, completeAdvantage))
      if (reachesEdge || (coversMost && (first.startsAtLead || edgeAcrossGap)) || continuesAcrossGap) {
        return { ...first, beforeGap: true }
      }
      return complete
    }
    if (rows[at].key === edge.key) edgeAcrossGap = true
    const indexes = continuation.get(rows[at].key)
    if (indexes) {
      if (indexes.last > earliest) continuesAcrossGap = true
      earliest = Math.min(earliest, indexes.first)
    }
  }
  return first
}

interface SequenceMatch extends Match {
  score: number
  startsAtLead: boolean
}

/**
 * Matches the records of `seen` after `pivot` with the rows `from` up to `to`, as a sequence.
 *
 * The order of the list never changes. So each record found counts for a sequence,
 * and each row it jumps over counts against it. A tie goes to the edge at `expected`,
 * then to the earlier place: that can repeat a record, but a later one could miss some.
 */
function match(
  seen: Name[], rows: Name[], pivot: number, from: number, to: number, expected = -1, requireStoredSuffix = false,
): SequenceMatch | null {
  const names = new Set(seen.map((name) => name.key))
  // What it costs to begin at each row. Rows before the page on screen cost nothing, but only if it does not hold them.
  const begin: number[] = []
  let cost = 0
  for (let at = from; at < to; at++) {
    begin[at] = -cost
    if (pivot >= 0 || names.has(rows[at].key)) cost++
  }
  let best: SequenceMatch | null = null
  // After a pivot, a sequence must be better than none.
  let most = pivot < 0 ? -Infinity : 0
  // The best score of a sequence that ends before this record of `seen`, by the row it ends at.
  const ends: number[] = new Array(rows.length).fill(-Infinity)
  const leads: boolean[] = new Array(rows.length).fill(false)
  for (let index = pivot + 1; index < seen.length; index++) {
    let before = -Infinity
    let beforeLeads = false
    for (let at = from; at < to; at++) {
      const ended = ends[at]
      const endedAtLead = leads[at]
      if (rows[at].key === seen[index].key && (!requireStoredSuffix || rows[at].path === seen[index].path)) {
        const score = 1 + Math.max(begin[at], before)
        const startsAtLead = index === 0 || (before >= begin[at] && beforeLeads)
        if (score > ended || (score === ended && startsAtLead)) {
          ends[at] = score
          leads[at] = startsAtLead
        }
        const wins = (index === seen.length - 1 && at === expected) || (best !== null && at < best.at)
        if ((!requireStoredSuffix || index === seen.length - 1) && (score > most || (score === most && wins))) {
          most = score
          best = { index, at, score, startsAtLead, sure: pivot >= 0 || score > 1 || seen.length === 1, tied: pivot >= 0 }
        }
      }
      before -= 1
      if (ended > before || (ended === before && endedAtLead)) {
        before = ended
        beforeLeads = endedAtLead
      }
    }
  }
  return best
}

/**
 * The first page, or the one beside the page on screen.
 *
 * The route cuts pages by position, so a record saved or removed since the last
 * read moves the edge: the record on screen next to the wanted page. Each read
 * therefore also covers the edge. If it is not where it was, the page looks
 * where the new count puts it, then around its old place, then a page to each side. If it is gone, the
 * nearest record on screen that is left takes its place. That record and the
 * page come from one answer, so nothing between them is missed. A place from an
 * older answer only says where to look.
 */
export async function readAnchorPage({ shown, forward }: WantedPage, isOpen: () => boolean): Promise<AnchorPage> {
  if (!shown) return { ...(await registryApi.anchors(ANCHOR_PAGE, 0)), offset: 0 }

  // Toward the wanted page, so the edge is the last one.
  const toward = (names: Name[]) => (forward ? names : names.reverse())
  const seen = toward(recordNames(shown.items))
  const last = seen.length - 1
  const start = forward ? shown.offset + last : shown.offset
  const ownEdge = seen[last].own

  /** Where the page beside `edge` starts. After the last record comes the last page again. */
  const pageFrom = (edge: number, total: number) =>
    Math.max(0, !forward ? Math.min(edge, total) - ANCHOR_PAGE : edge + 1 < total ? edge + 1 : total - ANCHOR_PAGE)
  /**
   * The widest read for the page beside `edge`. It covers the whole page on screen too, so
   * no new row among those records is overlooked. An edge that was found by a name of its
   * own needs no such care: the wanted page is in the middle, in case the list moves again.
   */
  const around = (edge: number, total: number, certain = false) => {
    const spare = WIDEST_READ - ANCHOR_PAGE
    return { limit: WIDEST_READ, from: Math.max(0, pageFrom(edge, total) - (certain ? spare / 2 : forward ? spare : 0)) }
  }

  // If the edge has a name of its own, it alone shows that nothing moved.
  let next = ownEdge
    ? { limit: ANCHOR_PAGE + 1, from: forward ? start : Math.max(0, start - ANCHOR_PAGE) }
    : around(start, shown.total)
  const tried = new Set<string>()
  let sideProbe = false
  let gap: { edge: number; boundary: Name; before: Name[]; after: Name } | undefined
  let verifying: { edge: number; survivors: Name[] } | undefined
  // The nearest record that an answer held, and its place then. If that answer ended before the edge can come, also where that is.
  let nearest: { rank: number; edge: number; ahead?: number } | null = null
  let settling = false
  let everFound = false

  for (let left = MOST_READS; left > 0; left--) {
    const { limit, from } = next
    const fromSide = sideProbe
    const pending = verifying
    verifying = undefined
    sideProbe = false
    tried.add(`${limit}:${from}`)
    const page = await registryApi.anchors(limit, from)
    if (!isOpen() || page.total === 0) return { ...page, offset: 0 }
    const { total } = page
    const rows = toward(recordNames(page.items))
    const end = from + rows.length
    const placeOf = (at: number) => (forward ? from + at : end - 1 - at)
    /** The page beside `edge`, when this answer holds all of it. */
    const beside = (edge: number): AnchorPage | null => {
      const first = pageFrom(edge, total)
      const stop = Math.min(first + ANCHOR_PAGE, total)
      if (first < from || stop > end || first >= stop) return null
      return { items: cut(page.items, first - from, stop - from), total, offset: first }
    }

    /** Where the edge is in `rows` if it is at this place in the list. */
    const rowOf = (place: number) => (forward ? place - from : end - 1 - place)
    // If all changes were among the records on screen or behind them, only Next's edge moved.
    const expectedEdge = rowOf(forward ? start + total - shown.total : start)
    let found = locate(seen, rows, expectedEdge)
    if (gap) {
      const at = rowOf(gap.edge)
      const { boundary, before, after } = gap
      const current = rows[at]
      if (current?.key !== boundary.key || rows[at + 1]?.key !== after.key) {
        gap = undefined
      } else if (current.path !== boundary.path) {
        // The follow-up window can omit the far end of the saved sequence.
        // Check all of the overlap and require enough nearby rows to corroborate it.
        const visibleBefore = before.slice(Math.max(0, before.length - at))
        const liveBefore = rows.slice(at - visibleBefore.length, at)
        const earlierBoundary = found?.sure && found.index === last && found.at < at &&
          sameStoredFile(rows[found.at], boundary)
        const sameFile = (saved: Name) => sameStoredFile(saved, boundary)
        const matches = (saved: Name, row: Name | undefined) => {
          if (saved.key !== row?.key) return false
          const sibling = sameFile(saved) && saved.anchorId === boundary.anchorId
          if (sibling) return row.path === current.path
          return row.path === saved.path || (sameFile(saved) && row.path === current.path)
        }
        // An unchanged neighbor from another stored file corroborates a rename.
        const unchanged = (saved: Name, row: Name) => !sameFile(saved) && saved.key === row.key && saved.path === row.path
        const hasIndependentNeighbor = unchanged(after, rows[at + 1]) ||
          visibleBefore.some((saved, index) => unchanged(saved, liveBefore[index]))
        const hasContext = visibleBefore.length >= Math.min(MIN_BOUNDARY_CONTEXT, before.length) &&
          visibleBefore.length > 0 && hasIndependentNeighbor && matches(after, rows[at + 1]) &&
          visibleBefore.every((saved, index) => {
            const near = index >= visibleBefore.length - MIN_BOUNDARY_CONTEXT
            return near || sameFile(saved) ? matches(saved, liveBefore[index]) : saved.key === liveBefore[index].key
          })
        if (earlierBoundary || !hasContext) gap = undefined
      }
    }
    if (found?.beforeGap && !gap) {
      const boundary = rows[found.at]
      const after = rows[found.at + 1]
      let beforeStart = found.at
      let displayed = found.index - 1
      // Follow the displayed order so a copy beyond the page cannot extend the match. A copy can also
      // follow that order, so the match ends at a stored path that was on screen. A row before that end
      // can have a new path, because it was renamed. A record on screen at two paths can lose one, so
      // every place that still keeps the order counts, not only the nearest.
      for (let at = found.at - 1; at >= 0 && displayed >= 0; at--) {
        while (displayed >= 0 && seen[displayed].key !== rows[at].key) displayed--
        if (displayed < 0) break
        if (seen.slice(0, displayed + 1).some((name) => name.key === rows[at].key && name.path === rows[at].path)) beforeStart = at
        displayed--
      }
      beforeStart = Math.min(beforeStart, Math.max(0, found.at - MIN_BOUNDARY_CONTEXT))
      if (sameStoredFile(after, boundary) && rows.slice(beforeStart, found.at).every((row) => sameStoredFile(row, boundary))) {
        // Keep the nearest independent row and every sibling between it and the edge.
        while (beforeStart > 0 && sameStoredFile(rows[beforeStart], boundary)) beforeStart--
      }
      gap = {
        edge: placeOf(found.at),
        boundary,
        before: rows.slice(beforeStart, found.at),
        after,
      }
    }
    if (gap) {
      // A narrower read can omit the earlier sequence. Recheck the boundary before using that answer.
      const result = beside(gap.edge)
      if (result) return result
      next = around(gap.edge, total)
      continue
    }

    if (fromSide && nearest && found && !found.tied &&
        (found.index !== last || (found.at !== expectedEdge && !containsPage(seen, rows, found.at - last)))) {
      const edge = placeOf(found.at)
      if (found.index === last && pending?.edge === edge &&
          containsPage(pending.survivors, rows, found.at + 1 - pending.survivors.length)) {
        const result = beside(edge)
        if (result) return result
      }
      // A partial match may point to the displayed page. Read the whole sequence before replacing the fallback.
      const verify = around(placeOf(found.at + last - found.index), total)
      if (left > 2 && !tried.has(`${verify.limit}:${verify.from}`)) {
        const survivors = found.index === last ? survivingPage(seen, rows, found.at) : []
        if (survivors.length) verifying = { edge, survivors }
        next = verify
        sideProbe = true
        continue
      }
      found = null
    }
    // One record alone that can be a lookalike ranks last, and an answer with a record that cannot be one first.
    const rank = found?.sure ? found.index + 1 + (found.tied ? seen.length : 0) : 0
    /** This answer holds the nearest record, or a nearer one. One that can be a lookalike must be at the same place. */
    const holdsNearest = () =>
      !!found && !!nearest && (nearest.rank ? rank >= nearest.rank : rank > 0 || placeOf(found.at) === nearest.edge)
    if (found) {
      everFound = true
      if (found.index === last && found.sure) {
        // Rows right after the edge can look just like it. The edge is one of those only if its old place and the count agree.
        const expected = [start, start + total - shown.total].map(rowOf)
        while (found.at < Math.min(...expected) && rows[found.at + 1]?.key === seen[last].key) found.at++
      }
      const edge = placeOf(found.at)
      if ((found.index === last && found.sure) || (settling && holdsNearest())) {
        const result = beside(edge)
        if (result) return result
        nearest = { rank, edge }
        next = around(edge, total, ownEdge && found.index === last)
        settling = true
        continue
      }
      if (!nearest || (rank && rank >= nearest.rank)) {
        const ahead = found.at + last - found.index
        nearest = { rank, edge, ahead: ahead >= rows.length ? placeOf(ahead) : undefined }
      }
    }
    if (settling) {
      // The list moved again, and the record is not where it was. Look for it from the start.
      tried.clear()
      nearest = found && { rank, edge: placeOf(found.at) }
      settling = false
    }

    // The edge is not here. Look where the new count and its old place put it, then settle for the nearest one found.
    // The edge can be a page away even if a nearer answer still held some displayed rows.
    const places = [start + total - shown.total, start]
    if (nearest?.ahead !== undefined) places.push(nearest.ahead)
    const untried = (edges: number[]) => edges.map((edge) => around(edge, total)).find((r) => !tried.has(`${r.limit}:${r.from}`))
    const probe = untried(places)
    const adjacent = !probe ? untried([start + ANCHOR_PAGE, start - ANCHOR_PAGE]) : undefined
    const candidate = probe ?? adjacent
    if (candidate && left > 2) {
      next = candidate
      sideProbe = !!adjacent
    } else if (nearest) {
      const result = found && holdsNearest() ? beside(placeOf(found.at)) : null
      if (result) return result
      next = around(nearest.edge, total)
      settling = true
    } else if (everFound) {
      // It was here a moment ago, so its old place would be a guess.
      tried.clear()
      next = around(start, total)
    } else {
      // Nothing on screen is left, so the old place is all there is.
      const result = beside(start)
      if (result) return result
      next = around(start, total)
    }
  }
  throw new Error("The list kept changing while this page loaded. Try again.")
}
