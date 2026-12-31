// The Initiatives list and one initiative's full page.

import { useEffect, useRef, useState, type ReactNode } from "react"
import { Link } from "react-router"

import {
  roadmapApi,
  type FilterName,
  type InitiativeList,
  type InitiativePage,
  type Measure,
  type PageItem,
} from "@/lib/api/roadmap"
import { registryApi } from "@/lib/api/registry"
import { useAsync } from "@/lib/hooks"
import { levelName, SUB, TOP } from "@/lib/roadmap-names"

import {
  ago,
  amount,
  dated,
  dayNumber,
  fmt,
  glyphOf,
  levelText,
  monthName,
  plural,
  usedBy,
  useRoadmap,
  verdictTone,
  wordTone,
} from "./roadmap-model"
import { Glyph, Legend, Owner, Pick, Table, VerdictCell, type SortName } from "./roadmap-parts"
import { ValueReport } from "./roadmap-report"

const FILTERS: [FilterName, string][] = [
  ["all", "All"],
  ["needs", "Needs you"],
  ["behind", "Behind or off track"],
  ["below", "Below target"],
  ["no_owner", "No owner"],
]

export function InitiativesView({
  list,
  filter,
  person,
  onFilter,
  sort,
  onSort,
  history,
}: {
  list: InitiativeList
  filter: FilterName
  person: string
  onFilter: (filter: FilterName, person: string) => void
  sort: SortName
  onSort: (sort: SortName) => void
  history: boolean
}) {
  const { started } = useRoadmap()
  // Before the start there is nothing to be behind on.
  const chips = FILTERS.filter(([k]) => started || k === "all" || k === "no_owner" || k === filter)
  return (
    <>
      <div className="chips">
        {chips.map(([k, label]) => (
          <button key={k} type="button" className="chip2" aria-pressed={!person && filter === k} onClick={() => onFilter(k, "")}>
            {label}
            <em>{list.counts[k]}</em>
          </button>
        ))}
        {list.owners.length > 0 && <i className="vr" />}
        {list.owners.map((o) => (
          <button
            key={o.id}
            type="button"
            className="chip2"
            aria-pressed={person === o.id}
            onClick={() => onFilter("all", person === o.id ? "" : o.id)}
          >
            {o.name}
            <em>{o.count}</em>
          </button>
        ))}
      </div>
      <div className="card tb">
        {list.groups.length ? (
          <Table groups={list.groups} history={history} sort={sort} onSort={onSort} />
        ) : (
          <p className="quiet" style={{ padding: "14px 16px" }}>
            No {TOP} matches this filter.
          </p>
        )}
        {started && <Legend expected />}
      </div>
    </>
  )
}

/** The measure over time: what was recorded, the straight line to the target, and the target. */
function Chart({ measure, startsOn, endsOn }: { measure: Measure; startsOn: string | null; endsOn: string | null }) {
  const { asOf } = useRoadmap()
  const box = useRef<HTMLDivElement>(null)
  const [width, setWidth] = useState(640)
  useEffect(() => {
    const node = box.current
    if (!node || typeof ResizeObserver === "undefined") return
    const watch = new ResizeObserver(([entry]) => setWidth(Math.max(280, entry.contentRect.width)))
    watch.observe(node)
    return () => watch.disconnect()
  }, [])
  const values = measure.values ?? []
  const show = (v: number) => amount(v, measure.unit)
  if (!measure.started)
    return (
      <p className="quiet">
        Measured from {fmt(startsOn, asOf)}. The start value is {show(measure.start)} and the target is{" "}
        {show(measure.target)}.
      </p>
    )
  if (!values.length || !startsOn || !endsOn)
    return (
      <p className="quiet">
        {values.length ? "No period is set for this measure." : "No value is recorded yet."} The start value is{" "}
        {show(measure.start)} and the target is {show(measure.target)}.
        {values.length > 0 && ` Last value ${show(values[values.length - 1].value)}.`}
      </p>
    )
  const height = 218
  const [left, right, top, bottom] = [46, 96, 20, 26]
  const a = Math.min(dayNumber(startsOn), dayNumber(values[0].on))
  const z = Math.max(dayNumber(endsOn), dayNumber(values[values.length - 1].on))
  const all = [measure.start, measure.target, ...values.map((v) => v.value)]
  const low = Math.min(...all)
  const high = Math.max(...all)
  const X = (iso: string) => left + ((dayNumber(iso) - a) / Math.max(1, z - a)) * (width - left - right)
  const Y = (v: number) => height - bottom - ((v - low) / (high - low || 1)) * (height - top - bottom)
  const months: string[] = []
  for (let [y, m] = startsOn.split("-").map(Number); months.length < 36; m++) {
    if (m > 12) [y, m] = [y + 1, 1]
    const iso = `${y}-${String(m).padStart(2, "0")}-01`
    if (iso > endsOn) break
    if (iso >= startsOn) months.push(iso)
  }
  const every = Math.ceil(months.length / Math.max(1, Math.floor((width - left - right) / 44)))
  const path = values.map((v) => `${X(v.on)} ${Y(v.value)}`).join("L")
  const last = values[values.length - 1]
  return (
    <div ref={box}>
      <svg
        className="ch"
        width={width}
        height={height}
        style={{ display: "block" }}
        role="img"
        aria-label={`${measure.name}: ${show(last.value)} now, target ${show(measure.target)}`}
      >
        {months.map((iso, i) => (
          <g key={iso}>
            <path d={`M${X(iso)} ${top}V${height - bottom}`} stroke="var(--line)" />
            {i % every === 0 && (
              <text x={X(iso) + 5} y={height - 8}>
                {monthName(iso)}
              </text>
            )}
          </g>
        ))}
        <path d={`M${left} ${Y(measure.target)}H${width - right}`} stroke="var(--mute)" />
        <text x={width - right + 8} y={Y(measure.target) + 4}>
          Target {show(measure.target)}
        </text>
        <text x={left - 8} y={Y(measure.start) + 4} textAnchor="end">
          {show(measure.start)}
        </text>
        <text x={left - 8} y={Y(measure.target) + 4} textAnchor="end">
          {show(measure.target)}
        </text>
        <path d={`M${X(startsOn)} ${Y(measure.start)}L${X(endsOn)} ${Y(measure.target)}`} stroke="var(--mute)" strokeWidth="1.5" strokeDasharray="4 4" fill="none" />
        <path d={`M${path}`} stroke="var(--ink)" strokeWidth="2" fill="none" strokeLinejoin="round" />
        <circle cx={X(last.on)} cy={Y(last.value)} r="4" fill="var(--ink)" stroke="var(--solid)" strokeWidth="2" />
        {values.map((v) => {
          const near = X(v.on) > width - right - 170
          return (
            <g key={v.on} className="hz">
              <rect x={X(v.on) - 8} y={top} width="16" height={height - top - bottom} fill="transparent" />
              <g className="hv">
                <path d={`M${X(v.on)} ${top}V${height - bottom}`} stroke="var(--mute)" />
                <circle cx={X(v.on)} cy={Y(v.value)} r="4" fill="var(--ink)" />
                <text x={X(v.on) + (near ? -9 : 9)} y={top + 12} textAnchor={near ? "end" : "start"}>
                  {fmt(v.on, asOf)}: {show(v.value)}
                  {v.expected !== null && `, ${show(v.expected)} expected`}
                </text>
              </g>
            </g>
          )
        })}
      </svg>
      <div className="ft" style={{ border: 0, padding: "2px 0 0" }}>
        <span>
          <svg width="16" height="8">
            <path d="M0 4H16" stroke="var(--ink)" strokeWidth="2" />
          </svg>
          Actual
        </span>
        <span>
          <svg width="16" height="8">
            <path d="M0 4H16" stroke="var(--mute)" strokeWidth="1.5" strokeDasharray="4 3" />
          </svg>
          Expected, a straight line to the target
        </span>
      </div>
    </div>
  )
}

export function ItemLine({ item, right }: { item: { key: string; kind: "checkpoint" | "deliverable"; title: string; state: PageItem["state"]; word: string; date: string; proposed?: boolean }; right?: string }) {
  const { asOf } = useRoadmap()
  return (
    <Pick value={`item:${item.key}`} className="dr">
      <Glyph name={glyphOf(item)} kind={item.kind} />
      <span className="cut">{item.title}</span>
      <span className="r">{right ?? `${item.word} · ${dated(item, asOf)}`}</span>
    </Pick>
  )
}

function lastSeen(item: PageItem, asOf: string): string {
  if (!item.shipped_on) return ""
  if (item.proof.last_seen) return fmt(item.proof.last_seen, asOf)
  if (!item.proof.brands_used?.length) return "never"
  return item.proof.brands_needed ? "below the level" : "no level set"
}

function Flight({ page }: { page: InitiativePage }) {
  const { asOf, people } = useRoadmap()
  const byKey = new Map(page.items.map((i) => [i.key, i]))
  const named = (id: string) => people.find((p) => p.id.toLowerCase() === id.toLowerCase())?.name ?? id
  const live = page.sessions.flatMap((s) => s.items.map((key) => ({ s, item: byKey.get(key) })).filter((r) => r.item))
  const busy = new Set(live.map((r) => r.item!.key))
  const alone = page.items.filter((i) => i.state === "building" && !busy.has(i.key))
  const tickets = [...new Map(page.items.flatMap((i) => i.tickets).map((t) => [t.ticket, t])).values()]
  return (
    <>
      {live.map(({ s, item }) => (
        <Pick key={`${s.id}:${item!.key}`} value={`item:${item!.key}`} className="dr hi">
          <Glyph name={glyphOf(item!)} kind={item!.kind} />
          <span className="cut">
            {item!.title}
            <small>
              {[named(s.owner), s.workstation, "live agent", s.pr && "open pull request"].filter(Boolean).join(" · ")}
            </small>
          </span>
          <span className="r">due {dated(item!, asOf)}</span>
        </Pick>
      ))}
      {alone.map((item) => (
        <Pick key={item.key} value={`item:${item.key}`} className="dr hi">
          <Glyph name={glyphOf(item)} kind={item.kind} />
          <span className="cut">
            {item.title}
            <small className="c-amb">Linked work is in progress, no agent session</small>
          </span>
          <span className="r">due {dated(item, asOf)}</span>
        </Pick>
      ))}
      {!live.length && !alone.length && <p className="quiet">Nothing is being built now.</p>}
      {tickets.length > 0 && (
        <>
          <h4>
            Tickets <span>{tickets.length}</span>
          </h4>
          {tickets.map((t) => (
            <p key={t.ticket} className="quiet">
              {t.ticket} · {t.title}
            </p>
          ))}
        </>
      )}
    </>
  )
}

function Decisions({ page }: { page: InitiativePage }) {
  const { asOf } = useRoadmap()
  const ids = page.decisions
  const titles = useAsync(
    () =>
      Promise.all(
        ids.map((id) =>
          registryApi
            .detail(id)
            .then((d) => [id, d.plain_title || d.title] as const)
            .catch(() => [id, id] as const),
        ),
      ).then((rows) => new Map(rows)),
    [ids.join(",")],
  )
  return (
    <>
      {page.milestone_decisions.map((m) => (
        <Pick key={m.key} value={`ms:${m.key}`} className="dr hi">
          <Glyph name="ms" kind="milestone" />
          <span className="cut">
            {m.decision!.question}
            <small>{m.decision!.result ?? "Not recorded yet"}</small>
          </span>
          <span className="r">{m.decision!.result ? "Recorded" : `due ${fmt(m.date, asOf)}`}</span>
        </Pick>
      ))}
      {ids.map((id) => (
        <Link key={id} to={`/decisions/${encodeURIComponent(id)}`} className="dr">
          <Glyph name="any" />
          <span className="cut">{titles.data?.get(id) ?? id}</span>
          <span />
        </Link>
      ))}
      {!ids.length && !page.milestone_decisions.length && (
        <p className="quiet">No Kory Source decision is linked yet.</p>
      )}
    </>
  )
}

function Card({ title, note, children }: { title: string; note?: ReactNode; children: ReactNode }) {
  return (
    <div className="card">
      <div className="h">
        <b>{title}</b>
        <span>{note}</span>
      </div>
      <div className="in">{children}</div>
    </div>
  )
}

function Page({ roadmap, page, onBack }: { roadmap: string; page: InitiativePage; onBack: () => void }) {
  const { asOf, started, open } = useRoadmap()
  const ini = page.initiative
  const parent = page.children.length > 0
  const checkpoints = page.items.filter((i) => i.kind === "checkpoint")
  // An initiative with no checkpoint counts its deliverables, as the verdicts do.
  const steps = checkpoints.length ? checkpoints : page.items
  const noun = checkpoints.length ? "Checkpoint" : "Deliverable"
  const deliverables = page.items.filter((i) => i.kind === "deliverable")
  const own = new Set(page.items.map((i) => i.key))
  const outside = (edges: PageItem["needs"]) => [
    ...new Map(edges.filter((e) => !own.has(e.item)).map((e) => [e.item, { ...e, key: e.item }])).values(),
  ]
  const needs = outside(page.items.flatMap((i) => i.needs))
  const feeds = outside(page.items.flatMap((i) => i.unblocks))
  const measure = ini.measure
  const dates = steps.map((s) => s.date)
  const a = [ini.starts_on, ...dates].filter((d): d is string => !!d).sort()[0]
  const z = [ini.ends_on, ...dates].filter((d): d is string => !!d).sort().pop()
  const place = (iso: string) =>
    !a || !z || a === z ? 0 : ((dayNumber(iso) - dayNumber(a)) / (dayNumber(z) - dayNumber(a))) * 100
  const { due, due_in_use } = ini.counts
  const weeks = [...page.history].reverse().slice(0, 8)
  return (
    <>
      <div className="crumb">
        <button type="button" onClick={onBack}>
          ‹ All initiatives
        </button>
        {ini.company && (
          <>
            <span>/</span>
            <Pick value={`grp:${ini.company.key}`} className="">
              {ini.company.name}
            </Pick>
          </>
        )}
      </div>
      <div className="ip">
        <div>
          <h2>{ini.name}</h2>
          <p>{ini.goal}</p>
        </div>
        {page.neighbors && (
          <span style={{ marginLeft: "auto", display: "flex", gap: 8 }}>
            <button type="button" className="btn" onClick={() => open(page.neighbors!.previous.key)}>
              ‹ {page.neighbors.previous.name}
            </button>
            <button type="button" className="btn" onClick={() => open(page.neighbors!.next.key)}>
              {page.neighbors.next.name} ›
            </button>
          </span>
        )}
      </div>
      <div className="card f4">
        <div>
          <em>Track</em>
          <VerdictCell verdict={ini.track} />
        </div>
        <div>
          <em>Target</em>
          <VerdictCell verdict={ini.target} />
        </div>
        <div>
          <em>Owner</em>
          <Owner person={ini.owner} />
        </div>
        <div>
          <em>{ini.company ? `Sponsor of ${ini.company.name}` : "Sponsor"}</em>
          <Owner person={ini.sponsor} role="sponsor" />
        </div>
      </div>
      <div className="r75">
        <Card
          title="Measure"
          note={measure ? [measure.name, measure.source, measure.value_on && `read ${fmt(measure.value_on, asOf)}`].filter(Boolean).join(" · ") : "none defined"}
        >
          {measure ? (
            <>
              <Chart measure={measure} startsOn={ini.starts_on} endsOn={ini.ends_on} />
              {measure.value !== null && measure.value_on && (
                <p className="quiet">
                  Latest value {amount(measure.value, measure.unit)}
                  {measure.value_source ? ` from ${measure.value_source}` : ""}, {ago(measure.value_on, asOf)}.
                </p>
              )}
              <ValueReport roadmap={roadmap} initiative={ini.key} unit={measure.unit} asOf={asOf} />
            </>
          ) : (
            <p className="quiet">
              {parent
                ? `This ${levelName(ini.company)} has no measure of its own. Its ${SUB}s do.`
                : "No measure. Nothing proves this goal yet, so the target verdict stays empty and nothing here can read Met."}
            </p>
          )}
        </Card>
        <Card title="Work in flight" note="read only">
          <Flight page={page} />
        </Card>
      </div>
      <div className="card">
        <div className="h">
          <b>{noun}s and proof</b>
          <span>
            {started ? `${due} of ${ini.counts.total} due, ${due_in_use} of ${due || "none"} in use` : `${steps.length} to come`}
          </span>
        </div>
        {!steps.length ? (
          <p className="quiet" style={{ padding: "12px 16px" }}>
            No dated steps.
          </p>
        ) : (
          <>
            <div className="tline">
              <i className="axl" />
              {a && z && asOf >= a && asOf <= z && <i className="now" style={{ left: `${place(asOf)}%` }} title={`as of ${fmt(asOf, asOf)}`} />}
              {steps.map((s, i) => (
                <Pick
                  key={s.key}
                  value={`item:${s.key}`}
                  className="mk"
                  title={`${fmt(s.date, asOf)} ${s.title}`}
                  style={{ left: `${place(s.date)}%`, marginTop: steps.slice(0, i).filter((p) => p.date === s.date).length * -10 }}
                >
                  <Glyph name={glyphOf(s)} kind={s.kind} />
                </Pick>
              ))}
              {a && <span className="ml" style={{ left: 0 }}>{fmt(a, asOf)}</span>}
              {z && z !== a && <span className="ml" style={{ right: 0 }}>{fmt(z, asOf)}</span>}
            </div>
            <div className="cpt hd">
              <span>#</span>
              <span />
              <span>{noun}</span>
              <span>State</span>
              <span>Date</span>
              <span>Used by</span>
              <span>Last seen</span>
              <span>Proof threshold</span>
            </div>
            {steps.map((s, i) => (
              <Pick key={s.key} value={`item:${s.key}`} className="cpt">
                <span className="m">{i + 1}</span>
                <Glyph name={glyphOf(s)} kind={s.kind} />
                <span>{s.title}</span>
                <span className={`c-${wordTone(s.word)}`}>
                  {s.word}
                  {s.late_days ? `, ${plural(s.late_days, "day")}` : ""}
                </span>
                <span>
                  {dated(s, asOf)}
                  {s.date !== s.plan_date && <span className="m">, was {fmt(s.plan_date, asOf)}</span>}
                </span>
                <span className={s.proof.records.length || s.proof.brands_used?.length ? "" : "m"}>
                  {s.shipped_on ? usedBy(s.proof) : "Not shipped"}
                </span>
                <span className="m">{lastSeen(s, asOf)}</span>
                <span className="m" title={levelText(s.proof)}>
                  {levelText(s.proof.brands_needed ? { ...s.proof, level: "" } : s.proof) || "Not defined"}
                </span>
              </Pick>
            ))}
          </>
        )}
      </div>
      <div className="r3">
        <Card title="Its deliverables" note={deliverables.length || "none"}>
          {deliverables.map((d) => (
            <ItemLine key={d.key} item={d} />
          ))}
          {!deliverables.length && <p className="quiet">No deliverable is linked to this {levelName(ini.company)}.</p>}
        </Card>
        <Card title="Needs and unblocks" note={`other ${TOP}s`}>
          <h4 style={{ marginTop: 2 }}>Needs</h4>
          {needs.map((e) => (
            <ItemLine key={e.key} item={e} />
          ))}
          {!needs.length && <p className="quiet">Nothing from another {TOP}.</p>}
          <h4>Unblocks</h4>
          {feeds.map((e) => (
            <ItemLine key={e.key} item={e} />
          ))}
          {!feeds.length && <p className="quiet">Nothing in another {TOP}.</p>}
        </Card>
        <Card title="History" note={weeks.length ? `last ${plural(weeks.length, "week")}` : "no snapshot yet"}>
          {weeks.map((w) => {
            const { states, late } = w.counts
            return (
              <div key={w.week} className="hs">
                <span>{fmt(w.week, asOf)}</span>
                <span>
                  {[
                    `${states.in_use + states.met} in use`,
                    states.shipped && `${states.shipped} shipped`,
                    states.briefed && `${states.briefed} briefed`,
                    late && `${late} late`,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </span>
                <span className={`c-${verdictTone(w.track.word)}`}>{w.track.word}</span>
                <span className={`c-${verdictTone(w.target.word)}`}>{w.target.word}</span>
              </div>
            )
          })}
          {!weeks.length && <p className="quiet">One line per week appears here after the first snapshot.</p>}
          <h4>Decisions</h4>
          <Decisions page={page} />
        </Card>
      </div>
    </>
  )
}

export function InitiativePageView({ roadmap, initiative, onBack }: { roadmap: string; initiative: string; onBack: () => void }) {
  const stamp = `${roadmap}|${initiative}`
  const found = useAsync(
    () => roadmapApi.initiative(roadmap, initiative).then((page) => ({ stamp, page })),
    [stamp],
  )
  if (found.data?.stamp === stamp) return <Page roadmap={roadmap} page={found.data.page} onBack={onBack} />
  if (found.error)
    return (
      <div className="emp">
        <h2>This initiative could not be loaded</h2>
        <p>It may have left the roadmap.</p>
        <button type="button" className="btn" onClick={onBack}>
          All initiatives
        </button>
      </div>
    )
  return <p className="quiet">Loading…</p>
}
