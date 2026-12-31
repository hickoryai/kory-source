// The Overview: Today first, then the four answers, the timeline, the table and the fleets.

import { useState, type ReactNode } from "react"

import {
  roadmapApi,
  type ChangeRow,
  type Item,
  type Milestone,
  type NeedRow,
  type Overview,
  type SinceChoice,
  type Today,
} from "@/lib/api/roadmap"
import { useAsync } from "@/lib/hooks"
import { countLevels, listName, SUB, TOP } from "@/lib/roadmap-names"

import {
  dayNumber,
  daysBetween,
  fmt,
  glyphOf,
  monthName,
  needCount,
  needTone,
  plural,
  shortDay,
  spelled,
  useRoadmap,
  weekday,
  type ViewName,
} from "./roadmap-model"
import { BriefGlyph, Glyph, Icon, Legend, Owner, Pick, Table } from "./roadmap-parts"

const ROWS = 8
const ROWS_BEFORE_START = 12

function ownerNote(owner: { name: string } | null): ReactNode {
  return <small>{owner ? owner.name : <span className="c-amb">No owner</span>}</small>
}

function ageText(row: NeedRow): string {
  if (row.age_days === null) return ""
  if (row.type === "Decision due") {
    if (row.age_days === 0) return "today"
    // The server counts days past the milestone; before it, the number is negative.
    return row.age_days < 0 ? `in ${plural(-row.age_days, "day")}` : plural(row.age_days, "day")
  }
  if (row.type === "First due") return `in ${plural(row.age_days, "day")}`
  return row.age_days === 0 ? "today" : plural(row.age_days, "day")
}

/** Where a launch row, which names no one thing, leads. */
const LAUNCH_VIEW: Record<string, ViewName> = {
  Owners: "init",
  Measures: "init",
  Briefs: "ms",
  Proof: "ms",
  Dates: "cal",
}

function TodayRow({
  target,
  icon,
  title,
  sub,
  right,
  hint,
}: {
  target: string | ViewName | null
  icon: ReactNode
  title: string
  sub: ReactNode
  right: ReactNode
  hint?: string
}) {
  const { view } = useRoadmap()
  const inner = (
    <>
      {icon}
      <span className="m">
        <b>{title}</b>
        <small>{sub}</small>
      </span>
      <span className="r">{right}</span>
    </>
  )
  if (target?.includes(":"))
    return (
      <Pick value={target} className="tdr" title={hint ?? title}>
        {inner}
      </Pick>
    )
  if (target)
    return (
      <button type="button" className="tdr" title={hint ?? title} onClick={() => view(target as ViewName)}>
        {inner}
      </button>
    )
  return <div className="tdr">{inner}</div>
}

function NeedRowView({ row, parents, everyone }: { row: NeedRow; parents: Set<string>; everyone: boolean }) {
  const { started } = useRoadmap()
  const target = row.item
    ? `item:${row.item}`
    : row.milestone
      ? `ms:${row.milestone}`
      : row.initiative
        ? `${parents.has(row.initiative) ? "grp" : "ini"}:${row.initiative}`
        : (LAUNCH_VIEW[row.type] ?? null)
  const detail = row.type === "No measure" ? "" : (row.detail ?? "")
  return (
    <TodayRow
      target={target}
      icon={
        row.type === "Late" ? (
          <Glyph name="late" kind={row.item_kind ?? "checkpoint"} />
        ) : row.type === "Brief to approve" || row.type === "New system proposed" ? (
          <BriefGlyph status={row.type === "Brief to approve" ? "waiting" : "new_system"} />
        ) : (
          <Icon tone={row.type === "User test to run" || row.type === "Conversation to hold" ? "ink" : needTone(row.type)} />
        )
      }
      title={row.title}
      hint={`${row.title}. ${row.type}${row.detail ? `: ${row.detail}` : ""}`}
      sub={
        <>
          <span className={`c-${needTone(row.type)}`}>{row.type}</span>
          {detail && ` · ${detail}`}
        </>
      }
      right={
        <>
          {ageText(row)}
          {everyone && started && row.type !== "No owner" && ownerNote(row.owner)}
        </>
      }
    />
  )
}

function ChangeRowView({ row, everyone }: { row: ChangeRow; everyone: boolean }) {
  const tone = row.type === "Late" ? "red" : row.type === "In use" || row.type === "Target met" ? "ok" : row.type === "Shipped" || row.type === "Stale proof" ? "amb" : row.type === "Building" ? "blu" : "ink"
  return (
    <TodayRow
      target={row.item ? `item:${row.item}` : `ini:${row.initiative}`}
      icon={
        row.state && row.word ? (
          <Glyph name={glyphOf({ state: row.state, word: row.word })} kind={row.item_kind} />
        ) : (
          <Icon tone={tone} />
        )
      }
      title={row.title}
      sub={
        <>
          <span className={`c-${tone}`}>{row.type === "In use" ? (row.word ?? row.type) : row.type}</span>
          {" · "}
          {row.detail || row.initiative_name || "initiative"}
        </>
      }
      right={everyone && row.item ? (row.owner?.name ?? <span className="c-amb">No owner</span>) : ""}
    />
  )
}

function readiness(item: Item): string {
  if (item.state === "in_use" || item.state === "met") return "In use"
  if (item.state === "shipped")
    return item.user_test === "fail" ? "Test failed" : item.user_test === "pass" ? "Test passed" : "Test to run"
  if (item.state === "building") return "Building"
  return `${item.parts_ready} of 5 parts`
}

function DueRow({ item, everyone }: { item: Item; everyone: boolean }) {
  const { asOf } = useRoadmap()
  return (
    <TodayRow
      target={`item:${item.key}`}
      icon={<Glyph name={glyphOf(item)} kind={item.kind} />}
      title={item.title}
      sub={`${shortDay(item.date, asOf)}${item.proposed ? "?" : ""} · ${item.initiative.name}`}
      right={
        <>
          {readiness(item)}
          {everyone && ownerNote(item.owner)}
        </>
      }
    />
  )
}

function MilestoneDueRow({ milestone }: { milestone: Milestone }) {
  const { asOf } = useRoadmap()
  return (
    <TodayRow
      target={`ms:${milestone.key}`}
      icon={<Glyph name={milestone.deliverables && milestone.in_use === milestone.deliverables ? "msdone" : "ms"} kind="milestone" />}
      title={`${milestone.key} ${milestone.name}`}
      sub={`${shortDay(milestone.date!, asOf)} · milestone${milestone.decision ? " and decision" : ""}`}
      right={`${milestone.in_use} of ${milestone.deliverables} in use`}
    />
  )
}

function Column({
  head,
  count,
  rows,
  empty,
  extra,
  all,
  onAll,
}: {
  head: ReactNode
  /** None while the column has nothing to count yet. */
  count: number | null
  rows: ReactNode[]
  empty: string
  extra?: ReactNode
  all: boolean
  onAll: (all: boolean) => void
}) {
  const { started } = useRoadmap()
  const cap = started ? ROWS : ROWS_BEFORE_START
  return (
    <section className="tdc">
      <div className="tdh">
        {head}
        <span className="nct">{count}</span>
      </div>
      {rows.length ? (all ? rows : rows.slice(0, cap)) : <p className="tde">{empty}</p>}
      {extra}
      {rows.length > cap && (
        <button type="button" className="tdm" onClick={() => onAll(!all)}>
          {all ? `Show the first ${cap}` : `Show all ${rows.length}`}
        </button>
      )}
    </section>
  )
}

export function TodayBlock({
  today,
  parents,
  person,
  onPerson,
  since,
  onSince,
  earlier,
  pending,
}: {
  today: Today
  /** Set while the changes on hand are of the other period. */
  pending: string | null
  parents: Set<string>
  person: string
  onPerson: (id: string) => void
  since: SinceChoice
  onSince: (since: SinceChoice) => void
  /** Changes since Friday, to fill a quiet "since yesterday". */
  earlier: ChangeRow[]
}) {
  const { asOf, started, view } = useRoadmap()
  const [all, setAll] = useState(false)
  const everyone = !person
  const who = today.person?.name ?? ""
  const needs = today.needs_you
  const changes = today.changes
  const types = [...new Set(needs.map((n) => n.type))]
  const due = [
    ...today.next_7_days_milestones.map((m) => ({ date: m.date!, node: <MilestoneDueRow key={`ms:${m.key}`} milestone={m} /> })),
    ...today.next_7_days.map((i) => ({ date: i.date, node: <DueRow key={i.key} item={i} everyone={everyone && started} /> })),
  ].sort((a, b) => a.date.localeCompare(b.date))
  const later = today.later.slice(0, started ? Math.max(0, ROWS - 1 - due.length) : 6)
  const seen = new Set(changes.rows.map((r) => `${r.type}:${r.item ?? r.initiative}`))
  const older =
    !pending && since === "yesterday" && changes.available && changes.rows.length < 7
      ? earlier
          .filter((r) => (everyone || r.owner?.id === person) && !seen.has(`${r.type}:${r.item ?? r.initiative}`))
          .slice(0, 7 - Math.max(1, changes.rows.length))
      : []
  const nothing = !changes.available
    ? "There is no earlier snapshot to compare with yet."
    : !started
      ? "No work has started, so nothing changed."
      : `Nothing changed since ${since === "friday" ? "last Friday" : "yesterday"}${who ? ` in ${who}'s section` : ""}.`
  return (
    <div className="card td0">
      <div className="tdt">
        <b>Today</b>
        <span className="dt0">
          {weekday(asOf)}, {fmt(asOf, asOf)}
        </span>
        <div className="tabs" role="group" aria-label="Whose day">
          {[{ id: "", name: "Everyone" }, ...today.people].map((p) => (
            <button key={p.id} type="button" aria-pressed={person === p.id} onClick={() => onPerson(p.id)}>
              {p.name}
            </button>
          ))}
        </div>
        {who ? (
          <span className="show">
            Showing {who}'s section <i>·</i>{" "}
            <button type="button" onClick={() => onPerson("")}>
              Show everyone
            </button>{" "}
            <i>·</i>{" "}
            <button type="button" onClick={() => view("team")}>
              Open {who}'s page
            </button>
          </span>
        ) : (
          started && (
            <span className="tds">
              {types
                .slice(0, 5)
                .map((t) => needCount(t, needs.filter((n) => n.type === t).length))
                .join(" · ")}
            </span>
          )
        )}
      </div>
      <div className="td3">
        <Column
          head={started ? "Needs you today" : "Needs you before the plan starts"}
          count={needs.length}
          rows={needs.map((row, i) => (
            <NeedRowView key={`${row.type}:${row.item ?? row.initiative ?? row.milestone ?? i}`} row={row} parents={parents} everyone={everyone} />
          ))}
          empty={started ? `Nothing waits for ${who || "you"} today.` : "Nothing waits before the plan starts."}
          all={all}
          onAll={setAll}
        />
        <Column
          head={
            <span className="tg" role="group" aria-label="Changed since">
              <button type="button" aria-pressed={since === "yesterday"} onClick={() => onSince("yesterday")}>
                Since yesterday
              </button>
              <button type="button" aria-pressed={since === "friday"} onClick={() => onSince("friday")}>
                Since last Friday
              </button>
            </span>
          }
          count={pending ? null : changes.rows.length}
          rows={(pending ? [] : changes.rows).map((row, i) => (
            <ChangeRowView key={`${row.type}:${row.item ?? row.initiative}:${i}`} row={row} everyone={everyone} />
          ))}
          empty={pending ?? nothing}
          extra={
            older.length ? (
              <>
                <div className="tdh sub">Earlier, since last Friday</div>
                {older.map((row, i) => (
                  <ChangeRowView key={`${row.type}:${row.item ?? row.initiative}:${i}`} row={row} everyone={everyone} />
                ))}
              </>
            ) : null
          }
          all={all}
          onAll={setAll}
        />
        <Column
          head="Next 7 days"
          count={due.length}
          rows={due.map((d) => d.node)}
          empty="Nothing is due in the next 7 days."
          extra={
            later.length && !(all && due.length > ROWS) ? (
              <>
                <div className="tdh sub">Due after that</div>
                {later.map((item) => (
                  <DueRow key={item.key} item={item} everyone={everyone && started} />
                ))}
              </>
            ) : null
          }
          all={all}
          onAll={setAll}
        />
      </div>
    </div>
  )
}

function Answer({ label, big, small, onClick }: { label: string; big: ReactNode; small: ReactNode; onClick: () => void }) {
  return (
    <button type="button" className="card an" onClick={onClick}>
      <em>{label}</em>
      <b>{big}</b>
      <small>{small}</small>
    </button>
  )
}

const join = (parts: (string | false | null | undefined)[]) => parts.filter(Boolean).join(" · ")

function Answers({ over, person }: { over: Overview; person: string }) {
  const { asOf, view } = useRoadmap()
  const { goals, pace, due_in_use: due, next_milestone: next, launch } = over.answers
  const who = over.person?.name ?? ""
  const list = (filter: string) => () => view("init", person ? { person } : { filter })
  if (launch) {
    const first = launch.first_milestone
    return (
      <div className="ans">
        <Answer label="Plan starts" big={`In ${plural(launch.days, "day")}`} small={`${weekday(launch.starts_on)}, ${fmt(launch.starts_on, asOf)}`} onClick={() => view("cal")} />
        <Answer
          label="Owners to assign"
          big={plural(launch.initiatives_unowned, SUB)}
          small={`${launch.companies_unsponsored} of ${launch.companies} ${TOP}s need a sponsor`}
          onClick={() => view("init")}
        />
        <Answer
          label="Measures to define"
          big={plural(launch.goals_without_measure, "goal")}
          small={launch.goals_without_measure ? "no number proves them yet" : "every goal has a measure"}
          onClick={() => view("init")}
        />
        <Answer
          label="First milestone"
          big={first ? `${first.key} ${first.name} · ${fmt(first.date, asOf)}` : "No dated milestone"}
          small={first ? `in ${plural(first.days_left ?? 0, "day")} · ${plural(first.deliverables, "deliverable")}` : "none is loaded"}
          onClick={() => view("ms")}
        />
      </div>
    )
  }
  const half = pace.total - pace.not_started
  return (
    <div className="ans">
      <Answer
        label={who ? `${who}'s goals` : "Goals"}
        big={goals.measured ? `${goals.on_target} of ${goals.measured} on target` : "No goal measured yet"}
        small={
          join([
            goals.below > 0 && `${goals.below} below target`,
            goals.no_measure > 0 && `${goals.no_measure} ${goals.no_measure === 1 ? "has" : "have"} no measure`,
            goals.not_started > 0 && `${goals.not_started} not started`,
          ]) || (goals.total ? "every measured goal is on its line" : "no initiative")
        }
        onClick={list("below")}
      />
      <Answer
        label="Pace"
        big={half ? `${pace.on_track} of ${half} on track` : "Nothing started yet"}
        small={
          join([
            pace.behind > 0 && `${pace.behind} behind`,
            pace.off_track > 0 && `${pace.off_track} off track`,
            pace.not_started > 0 && `${pace.not_started} not started`,
          ]) || "nothing is late or unused"
        }
        onClick={list("behind")}
      />
      <Answer
        label="Due work in use"
        big={due.due ? `${due.in_use} of ${due.due} checkpoints` : "None due yet"}
        small={join([
          due.new_this_week === null ? "no earlier week to compare" : `${due.new_this_week ? `+${due.new_this_week}` : "no change"} this week`,
          due.late ? `${due.late} late` : "none late",
          due.briefs_to_approve > 0 && `${plural(due.briefs_to_approve, "brief")} to approve`,
        ])}
        onClick={() => view("cal")}
      />
      <Answer
        label="Next milestone"
        big={next ? `${next.key} ${next.name} · ${fmt(next.date, asOf)}` : "No dated milestone"}
        small={
          next ? (
            <>
              {join([
                (next.days_left ?? 0) < 0 ? "date passed" : `${plural(next.days_left ?? 0, "day")} left`,
                next.mine
                  ? next.mine.total
                    ? `${who}'s part: ${next.mine.in_use} of ${next.mine.total} in use`
                    : `none for ${who}`
                  : `${next.in_use} of ${next.deliverables} in use`,
              ])}
              {next.forecast && (
                <>
                  {" · forecast "}
                  <span className={next.date && next.forecast > next.date ? "c-red" : "c-ok"}>{fmt(next.forecast, asOf)}</span>
                </>
              )}
            </>
          ) : (
            "none is loaded"
          )
        }
        onClick={() => view("ms")}
      />
    </div>
  )
}

/** The rolling timeline: what is in use on the left of today, the plan on the right. */
export function Timeline({ over }: { over: Overview }) {
  const { asOf, started } = useRoadmap()
  const { year, timeline } = over
  const first = dayNumber(year.from)
  const span = daysBetween(year.from, year.to) + 1
  const at = (iso: string) => ((dayNumber(iso) - first) / span) * 100
  const x = (iso: string) => `${at(iso).toFixed(3)}%`
  const now = year.used[year.used.length - 1]?.in_use ?? 0
  const top = Math.max(1, year.items)
  const point = (iso: string, value: number) => `${(at(iso) * 10).toFixed(1)} ${(58 - (value / top) * 54).toFixed(1)}`
  const used = year.used.map((p) => point(p.on, p.in_use)).join("L")
  const planned = year.planned.map((p) => point(p.on, p.due)).join("L")
  return (
    <div className="card">
      <div className="h">
        <b>Timeline</b>
        <span>
          History on the left of the line: {plural(now, "item")} in use on {fmt(asOf, asOf)}. The plan is on the right.
        </span>
      </div>
      <div className="tl">
        <i className="past" style={{ width: x(asOf) }} />
        <svg viewBox="0 0 1000 60" preserveAspectRatio="none" aria-hidden="true">
          {year.used.length > 1 && (
            <>
              <path d={`M${(at(year.used[0].on) * 10).toFixed(1)} 60L${used}L${(at(asOf) * 10).toFixed(1)} 60Z`} fill="var(--ok)" opacity=".26" />
              <path d={`M${used}`} fill="none" stroke="var(--ok)" strokeWidth="1.5" vectorEffect="non-scaling-stroke" />
            </>
          )}
          <path d={`M${planned}`} fill="none" stroke="var(--mute)" strokeWidth="1.2" strokeDasharray="4 4" vectorEffect="non-scaling-stroke" />
        </svg>
        {year.months.map((m, i) => {
          const past = m.to <= asOf
          const current = m.from <= asOf && m.to > asOf
          return (
            <span
              key={m.from}
              className={`mo ${past || current ? "was" : ""}`}
              style={{ left: x(m.from), width: `${((daysBetween(m.from, m.to) + 1) / span) * 100}%` }}
            >
              <b>
                {monthName(m.from)}
                {(i === 0 || m.from.slice(5, 7) === "01") && <i className="lw"> {m.from.slice(0, 4)}</i>}
              </b>
              <small>
                {past || current
                  ? m.in_use === null
                    ? "no record"
                    : (
                        <>
                          {m.in_use}
                          <i className="lw"> in use</i>
                        </>
                      )
                  : m.due
                    ? `${m.due} due`
                    : "open"}
              </small>
            </span>
          )
        })}
        <i className="axl" />
        <i className="now" style={{ left: x(asOf) }} />
        <span className="nowt" style={{ left: x(asOf), transform: at(asOf) < 5 ? "none" : undefined }}>
          as of {fmt(asOf, asOf)}
        </span>
        {at(asOf) > 8 && (
          <span className="cap" style={{ left: 8 }}>
            History
          </span>
        )}
        <span className="cap" style={{ right: 0, top: -2 }}>
          Plan
        </span>
        {timeline
          .filter((m) => m.date && m.date >= year.from && m.date <= year.to)
          .map((m) => (
            <Pick key={m.key} value={`ms:${m.key}`} className="pt" style={{ left: x(m.date!) }}>
              <Glyph name={m.deliverables && m.in_use === m.deliverables ? "msdone" : "ms"} kind="milestone" />
              <span>
                {m.key} {m.name}
                <small>
                  {fmt(m.date, asOf)}
                  {m.proposed ? "?" : ""}
                  {started && (
                    <i className="lf">
                      {" "}
                      · {m.in_use} of {m.deliverables}
                    </i>
                  )}
                </small>
              </span>
            </Pick>
          ))}
      </div>
    </div>
  )
}

function Fleets({ over }: { over: Overview }) {
  const { view } = useRoadmap()
  // One session can show on two cards: its owner's, and the owner's of the box it runs on.
  const sessions = new Set(over.fleets.flatMap((f) => f.sessions.map((s) => s.id))).size
  return (
    <div className="card">
      <div className="h">
        <b>Fleets now</b>
        <span>{plural(sessions, "live agent session")}</span>
      </div>
      {!over.fleets.length && <p className="quiet" style={{ padding: "12px 16px" }}>Nobody on this roadmap has a box or owns an item.</p>}
      {over.fleets.map((f) => {
        const on = [...new Set(f.sessions.flatMap((s) => (s.initiatives ?? []).map((i) => i.name)))]
        const shipped = f.shipped_this_week
        return (
          <button key={f.person.id} type="button" className="ln fl" onClick={() => view("team", { who: f.person.id })}>
            <Owner person={f.person} />
            <span>
              {f.workstations.length === 1 ? "1 box" : `${f.workstations.length} boxes`}
              {f.free_capacity ? `, ${f.free_capacity} free` : ""}
            </span>
            <span>{plural(f.sessions.length, "agent")}</span>
            <span className="t">
              <small style={{ margin: 0 }}>On </small>
              {few(on) || "nothing now"}
            </span>
            <span className="t">
              <small style={{ margin: 0 }}>Shipped this week </small>
              {few(shipped.map((s) => s.title), 1) || "nothing"}
            </span>
          </button>
        )
      })}
    </div>
  )
}

const few = (list: string[], keep = 2) =>
  list.slice(0, keep).join(", ") + (list.length > keep ? ` +${list.length - keep}` : "")

export function OverviewView({
  over,
  person,
  onPerson,
  since,
  onSince,
  parents,
  stamp,
}: {
  over: Overview
  person: string
  onPerson: (id: string) => void
  since: SinceChoice
  onSince: (since: SinceChoice) => void
  parents: Set<string>
  stamp: string
}) {
  const key = over.roadmap.key
  const today = useAsync(
    () => roadmapApi.today(key, person, since).then((found) => ({ stamp: `${stamp}|${since}`, found })),
    [stamp, since],
  )
  // Rows of the previous person or roadmap are never shown under this one.
  const current = today.data?.stamp.startsWith(`${stamp}|`) ? today.data.found : null
  const who = over.person?.name
  const rows = over.groups.flatMap((g) => g.initiatives)
  const count = rows.length
  const steps = over.groups.reduce((n, g) => n + g.initiatives.reduce((m, i) => m + i.counts.total, 0), 0)
  return (
    <>
      {current ? (
        <TodayBlock
          today={current}
          parents={parents}
          person={person}
          onPerson={onPerson}
          since={since}
          onSince={onSince}
          earlier={over.changes.rows}
          pending={
            today.data?.stamp === `${stamp}|${since}`
              ? null
              : today.error
                ? "These changes could not be loaded."
                : "Loading changes…"
          }
        />
      ) : (
        <div className="card tde">{today.error ? "Today could not be loaded." : "Loading today…"}</div>
      )}
      <Answers over={over} person={person} />
      <Timeline over={over} />
      <div className="card tb">
        <div className="h">
          <b>{who ? `${who}'s ${listName(rows)}s` : `${spelled(over.groups.length)} ${TOP}${over.groups.length === 1 ? "" : "s"}`}</b>
          <span>
            {countLevels(rows)}, {plural(steps, "checkpoint")}
          </span>
        </div>
        {count ? (
          <Table groups={over.groups} history={over.changes.available} />
        ) : (
          <p className="quiet" style={{ padding: "14px 16px" }}>
            {who ? `${who} owns no ${TOP}.` : "No initiative is loaded."}
          </p>
        )}
        {over.started && count > 0 && <Legend expected />}
      </div>
      {over.started && <Fleets over={over} />}
    </>
  )
}
