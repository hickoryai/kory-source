// The Calendar: two weeks, month, quarter and year, and the day panel behind "more".

import { useCallback, useState, type ReactNode } from "react"

import type { Group, Milestone } from "@/lib/api/roadmap"
import { roadmapViewsApi, type CalendarData, type ViewItem } from "@/lib/api/roadmap-views"

import { dayNumber, fmt, glyphOf, monthName, plural, useRoadmap } from "./roadmap-model"
import { Glyph, Pick } from "./roadmap-parts"
import { isoOf, monthOf, periodOf, SCALES, useStamped, weekdayIndex, yearOf, type Period, type Scale } from "./roadmap-views-model"

const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
/** The most entries a day box shows before it says how many more there are. */
const MOST = { week: 9, month: 4 }
/** Marks closer than this many pixels share one. */
const NEAR = 15

const milestoneGlyph = (m: Milestone) => (
  <Glyph name={m.deliverables && m.in_use === m.deliverables ? "msdone" : "ms"} kind="milestone" />
)

const tip = (item: ViewItem, asOf: string) =>
  `${item.title} · ${fmt(item.date, asOf)}${item.proposed ? "?" : ""} · ${item.word}`

/** Milestones first, then late items, deliverables before checkpoints. */
function onDays(data: CalendarData, from: string, to = from) {
  const rank = (i: ViewItem) => (i.word === "Late" ? 0 : 2) + (i.kind === "deliverable" ? 0 : 1)
  return {
    milestones: data.milestones.filter((m) => !!m.date && m.date >= from && m.date <= to),
    items: data.items
      .filter((i) => i.date >= from && i.date <= to)
      .sort((a, b) => a.date.localeCompare(b.date) || rank(a) - rank(b)),
  }
}

function Entry({ item, detail }: { item: ViewItem; detail: boolean }) {
  const { asOf } = useRoadmap()
  return (
    <Pick value={`item:${item.key}`} className="ev" title={tip(item, asOf)}>
      <Glyph name={glyphOf(item)} kind={item.kind} />
      <span>
        {item.title}
        {item.proposed ? "?" : ""}
        {detail && <small>{item.initiative.name}</small>}
      </span>
    </Pick>
  )
}

function Days({ data, period, scale }: { data: CalendarData; period: Period; scale: "week" | "month" }) {
  const { asOf } = useRoadmap()
  const today = dayNumber(asOf)
  // A month is drawn in whole weeks; days of the months beside it stay empty.
  const first = period.from - weekdayIndex(period.from)
  const count = Math.ceil((period.to - first + 1) / 7) * 7
  const tall = scale === "week"
  return (
    <div className="wk">
      {WEEKDAYS.map((name) => (
        <div key={name} className="wh">
          {name}
        </div>
      ))}
      {Array.from({ length: count }, (_, i) => first + i).map((day) => {
        const iso = isoOf(day)
        const inside = day >= period.from && day <= period.to
        const found = inside ? onDays(data, iso) : { milestones: [], items: [] }
        const total = found.milestones.length + found.items.length
        const max = MOST[scale]
        const shown = total > max ? max - 1 : total
        const items = found.items.slice(0, Math.max(0, shown - found.milestones.length))
        const label = tall || !inside || iso.endsWith("-01") ? fmt(iso, asOf) : String(Number(iso.slice(8)))
        const classes = ["dy", tall && "tall", day === today && "today", weekdayIndex(day) > 4 && "we", !inside && "out"]
        return (
          <div key={iso} className={classes.filter(Boolean).join(" ")} data-day={iso}>
            <div className="d">
              <span>{label}</span>
              {day === today && <span>as of</span>}
            </div>
            {found.milestones.slice(0, shown).map((m) => (
              <Pick key={m.key} value={`ms:${m.key}`} className="ev">
                {milestoneGlyph(m)}
                <span>
                  <b>
                    {m.key} {m.name}
                  </b>
                  {tall && <small>Milestone</small>}
                </span>
              </Pick>
            ))}
            {items.map((item) => (
              <Entry key={item.key} item={item} detail={tall} />
            ))}
            {shown < total && (
              <Pick value={`day:${iso}`} className="more">
                {total - shown} more
              </Pick>
            )}
            {total > 0 && (
              // A narrow day box has no room for names: its marks open the day.
              <Pick value={`day:${iso}`} className="dots" title={`${plural(total, "item")} on ${fmt(iso, asOf)}`}>
                {found.milestones.map((m) => (
                  <span key={m.key}>{milestoneGlyph(m)}</span>
                ))}
                {found.items.slice(0, 4).map((item) => (
                  <Glyph key={item.key} name={glyphOf(item)} kind={item.kind} />
                ))}
                {found.items.length > 4 && <em>+{found.items.length - 4}</em>}
              </Pick>
            )}
          </div>
        )
      })}
    </div>
  )
}

/** The width of an element, followed as it changes. */
function useWidth(fallback: number) {
  const [width, setWidth] = useState(fallback)
  const ref = useCallback((node: HTMLElement | null) => {
    if (!node) return
    const read = () => node.clientWidth && setWidth(node.clientWidth)
    read()
    if (typeof ResizeObserver === "undefined") return
    const seen = new ResizeObserver(read)
    seen.observe(node)
    return () => seen.disconnect()
  }, [])
  return [width, ref] as const
}

interface Strip {
  data: CalendarData
  period: Period
  year: boolean
  groups: Group[]
  timeline: Milestone[]
}

function Strip({ data, period, year, groups, timeline }: Strip) {
  const { asOf, started } = useRoadmap()
  const [width, track] = useWidth(600)
  const today = dayNumber(asOf)
  const span = period.to - period.from + 1
  const at = (day: number) => ((day - period.from + 0.5) / span) * 100
  const left = (day: number) => `${(((day - period.from) / span) * 100).toFixed(2)}%`

  const ticks: [number, string][] = []
  for (let day = period.from; day <= period.to; day++) {
    const iso = isoOf(day)
    if (year ? iso.endsWith("-01") : weekdayIndex(day) === 0)
      ticks.push([day, year ? monthName(iso) : fmt(iso, isoOf(day))])
  }
  const lines = (labels: boolean) => (
    <>
      {ticks.map(([day, label], i) => (
        <span key={day}>
          <i className="gl0" style={{ left: left(day) }} />
          {labels && ((period.to - day) / span) * width > 38 && (year || i % 2 === 0 || (7 / span) * width > 52) && (
            <span className="gt" style={{ left: left(day) }}>
              {label}
            </span>
          )}
        </span>
      ))}
      {!labels && today >= period.from && today <= period.to && <i className="now" style={{ left: `${at(today)}%` }} />}
    </>
  )

  const row = (key: string, name: string, pick: string | null, items: ViewItem[]): ReactNode => {
    if (!items.length) return null
    const sorted = [...items].sort((a, b) => a.date.localeCompare(b.date))
    const marks: ViewItem[][] = []
    for (const item of sorted) {
      const last = marks[marks.length - 1]
      if (last && ((dayNumber(item.date) - dayNumber(last[0].date)) / span) * width < NEAR) last.push(item)
      else marks.push([item])
    }
    const late = sorted.filter((i) => i.word === "Late")
    const next = sorted.find((i) => dayNumber(i.date) >= today && !i.shipped_on)
    const unused = sorted.find((i) => i.unused_days > 14)
    const named = late[0] ?? next ?? unused
    const live = sorted.every((i) => i.state === "in_use" || i.state === "met")
    const worst = (mark: ViewItem[]) =>
      mark.find((i) => i.word === "Late") ?? mark.find((i) => !i.shipped_on) ?? mark[0]
    return (
      <div key={key} className="cr">
        {pick ? (
          <Pick value={pick} className="cut" title={name}>
            {name}
          </Pick>
        ) : (
          <span className="cut" title={name}>
            {name}
          </span>
        )}
        <div className="tr">
          {lines(false)}
          {marks.map((mark) => {
            const shown = worst(mark)
            const from = dayNumber(mark[0].date)
            const to = dayNumber(mark[mark.length - 1].date)
            return (
              <Pick
                key={mark[0].key}
                // A shared mark opens a list of the items it counts, and no others.
                value={
                  mark.length === 1
                    ? `item:${shown.key}`
                    : `day:${mark[0].date}${from === to ? "" : `..${mark[mark.length - 1].date}`}|${mark.map((i) => i.key).join(",")}`
                }
                className="mk"
                title={mark.map((i) => tip(i, asOf)).join("\n")}
                style={{ left: `${((at(from) + at(to)) / 2).toFixed(2)}%` }}
              >
                <Glyph name={glyphOf(shown)} kind={shown.kind} />
                {mark.length > 1 && <em>{mark.length}</em>}
              </Pick>
            )
          })}
        </div>
        {named ? (
          <Pick value={`item:${named.key}`} className="nx">
            <Glyph name={glyphOf(named)} kind={named.kind} />
            <span className="cut">{named.title}</span>
            <span className={named === late[0] ? "c-red" : "c-mut"}>
              {named === late[0]
                ? `${plural(named.late_days, "day")} late`
                : named === unused && !next
                  ? "unused"
                  : `${fmt(named.date, asOf)}${named.proposed ? "?" : ""}`}
            </span>
          </Pick>
        ) : (
          <span className="c-mut nx">{live ? "All in use" : "All shipped"}</span>
        )}
      </div>
    )
  }

  const upcoming = data.milestones.find((m) => m.date && dayNumber(m.date) >= today)
  const deliverables = data.items.filter((i) => i.kind === "deliverable")
  const checkpoints = data.items.filter((i) => i.kind === "checkpoint")
  const byMilestone = new Map<string, ViewItem[]>()
  for (const item of deliverables) byMilestone.set(item.milestone ?? "", [...(byMilestone.get(item.milestone ?? "") ?? []), item])
  // A milestone's row is named even when its own date is outside the period.
  const milestoneName = (key: string) => {
    const found = timeline.find((m) => m.key === key)
    return found ? `${key} ${found.name}` : key || "No milestone"
  }
  const initiatives = groups.flatMap((g) => g.initiatives)
  return (
    <div className="strip">
      <div className="cr hd">
        <span />
        <div className="tr" ref={track}>
          {lines(true)}
        </div>
        <span className="nx">{started ? "Late or next" : "Next"}</span>
      </div>
      <div className="cr">
        <span>
          <b>Milestones</b>
        </span>
        <div className="tr">
          {lines(false)}
          {data.milestones.map((m) => {
            const day = dayNumber(m.date!)
            return (
              <Pick key={m.key} value={`ms:${m.key}`} className="mk" title={`${m.key} ${m.name} · ${fmt(m.date, asOf)}`} style={{ left: `${at(day)}%` }}>
                {milestoneGlyph(m)}
                <em style={{ left: year || day < period.to - 6 ? "17px" : "-17px" }}>{m.key}</em>
              </Pick>
            )
          })}
        </div>
        {upcoming ? (
          <Pick value={`ms:${upcoming.key}`} className="nx">
            {milestoneGlyph(upcoming)}
            <span className="cut">{upcoming.name}</span>
            <span className="c-mut">{fmt(upcoming.date, asOf)}</span>
          </Pick>
        ) : (
          <span className="c-mut nx">{data.milestones.length ? "Date passed" : "None in this period"}</span>
        )}
      </div>
      {deliverables.length > 0 && (
        <div className="cr sec">
          <span>Deliverables</span>
        </div>
      )}
      {[...byMilestone]
        .sort(([a], [b]) => (a || "~").localeCompare(b || "~", undefined, { numeric: true }))
        .map(([key, items]) => row(`ms:${key}`, milestoneName(key), key ? `ms:${key}` : null, items))}
      {checkpoints.length > 0 && (
        <div className="cr sec">
          <span>Checkpoints</span>
        </div>
      )}
      {initiatives.map((ini) =>
        row(`ini:${ini.key}`, ini.name, `ini:${ini.key}`, checkpoints.filter((i) => i.initiative.key === ini.key)),
      )}
    </div>
  )
}

const LEGEND = ["todo", "briefed", "building", "shipped", "use", "met", "late"] as const
const LEGEND_WORDS = ["To come", "Briefed", "Building", "Shipped, not used yet", "In use", "Met", "Late"]

function title(scale: Scale, period: Period): string {
  const whole = (day: number) => `${monthName(isoOf(day))} ${Number(isoOf(day).slice(8))}, ${yearOf(day)}`
  if (scale === "week") return `${whole(period.from)} to ${whole(period.to)}`
  if (scale === "month") return `${MONTHS[monthOf(period.from)]} ${yearOf(period.from)}`
  if (scale === "quarter") return `${MONTHS[monthOf(period.from)]} to ${MONTHS[monthOf(period.to)]} ${yearOf(period.from)}`
  return String(yearOf(period.from))
}

/** The first and last day anything on the roadmap is dated, so the arrows stop there. */
function span(groups: Group[], timeline: Milestone[], asOf: string): Period {
  const rows = groups.flatMap((g) => g.initiatives)
  const dates = [
    asOf,
    ...rows.flatMap((i) => [i.starts_on, i.ends_on, ...i.steps.map((s) => s.date)]),
    ...timeline.map((m) => m.date),
  ].filter((d): d is string => !!d)
  dates.sort()
  return { from: dayNumber(dates[0]), to: dayNumber(dates[dates.length - 1]) }
}

export function CalendarView({
  roadmap,
  scale,
  off,
  onScale,
  onStep,
  groups,
  timeline,
}: {
  roadmap: string
  scale: Scale
  off: number
  onScale: (scale: Scale) => void
  onStep: (off: number) => void
  groups: Group[]
  timeline: Milestone[]
}) {
  const { asOf } = useRoadmap()
  const period = periodOf(scale, asOf, off)
  const from = isoOf(period.from)
  const to = isoOf(period.to)
  const found = useStamped(`${roadmap}|${from}|${to}`, () => roadmapViewsApi.calendar(roadmap, from, to))
  const all = span(groups, timeline, asOf)
  const strip = scale === "quarter" || scale === "year"
  const data = found.value
  return (
    <>
      <div className="ctop">
        <b>{title(scale, period)}</b>
        <span className="r2">
          <span className="tabs" role="group" aria-label="Scale">
            {SCALES.map(([name, label]) => (
              <button key={name} type="button" aria-pressed={scale === name} onClick={() => onScale(name)}>
                {label}
              </button>
            ))}
          </span>
          <button type="button" className="btn icon" aria-label="Previous" disabled={period.from <= all.from} onClick={() => onStep(off - 1)}>
            ‹
          </button>
          <button type="button" className="btn" onClick={() => onStep(0)}>
            As of date
          </button>
          <button type="button" className="btn icon" aria-label="Next" disabled={period.to >= all.to} onClick={() => onStep(off + 1)}>
            ›
          </button>
        </span>
      </div>
      {found.failed ? (
        <p className="quiet">This period could not be loaded.</p>
      ) : !data ? (
        <p className="quiet">Loading…</p>
      ) : (
        <div className="card cal">
          {strip ? (
            <Strip data={data} period={period} year={scale === "year"} groups={groups} timeline={timeline} />
          ) : (
            <Days data={data} period={period} scale={scale} />
          )}
          {!data.items.length && <p className="hm">Nothing is dated here yet. New checkpoints appear as owners add them.</p>}
          <div className="ft">
            {LEGEND.map((name, i) => (
              <span key={name}>
                <Glyph name={name} />
                {LEGEND_WORDS[i]}
              </span>
            ))}
            <span>
              <Glyph name="any" />
              Checkpoint
            </span>
            <span>
              <Glyph name="any" kind="deliverable" />
              Deliverable
            </span>
            <span>
              <Glyph name="any" kind="milestone" />
              Milestone
            </span>
            <span>? Proposed date</span>
            {strip && (
              <span>
                <b>2</b> Items close together, worst state shown
              </span>
            )}
          </div>
        </div>
      )}
    </>
  )
}

/** The content of the day panel: everything dated on one day, or from one day to another. */
export function DayContent({ data, from, to, only }: { data: CalendarData; from: string; to: string; only?: string[] }) {
  const { asOf } = useRoadmap()
  const all = onDays(data, from, to)
  // A mark of one row names its items; a day of the grid lists everything on it.
  const found = only ? { milestones: [], items: all.items.filter((i) => only.includes(i.key)) } : all
  return (
    <>
      <h4>{plural(found.milestones.length + found.items.length, "item")}</h4>
      {found.milestones.map((m) => (
        <Pick key={m.key} value={`ms:${m.key}`} className="dr hi">
          {milestoneGlyph(m)}
          <span className="cut">
            {m.name}
            <small>Milestone</small>
          </span>
        </Pick>
      ))}
      {found.items.map((item) => (
        <Pick key={item.key} value={`item:${item.key}`} className="dr hi">
          <Glyph name={glyphOf(item)} kind={item.kind} />
          <span className="cut">
            {item.title}
            {item.proposed ? "?" : ""}
            <small>{item.initiative.name}</small>
          </span>
          <span className="r">{from === to ? item.word : `${item.word} · ${fmt(item.date, asOf)}`}</span>
        </Pick>
      ))}
    </>
  )
}
