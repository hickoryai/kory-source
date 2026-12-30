// The shapes every Roadmap view shares: glyphs, verdicts, owners and the initiative table.

import type { ReactNode } from "react"

import type { Group, Initiative, Item, Person, Verdict } from "@/lib/api/roadmap"
import { capital, listName, SUB } from "@/lib/roadmap-names"

import {
  dated,
  glyphOf,
  amount,
  plural,
  useRoadmap,
  verdictTone,
  weekLines,
  type GlyphName,
  type Tone,
} from "./roadmap-model"

type Kind = "checkpoint" | "deliverable" | "milestone"

/** One glyph set. Shape is the kind (circle, square, diamond); fill is the state. */
export function Glyph({ name, kind = "checkpoint" }: { name: GlyphName; kind?: Kind }) {
  const shape = (props: React.SVGProps<SVGElement>) => {
    const p = props as Record<string, unknown>
    if (kind === "deliverable") return <rect x="1.75" y="1.75" width="8.5" height="8.5" rx="1.6" {...p} />
    if (kind === "milestone") return <path d="M6 .9L11.1 6L6 11.1L.9 6z" {...p} />
    return <circle cx="6" cy="6" r="4.6" {...p} />
  }
  const outline = (color: string, fill = "none") =>
    shape({ fill, stroke: `var(--${color})`, strokeWidth: 1.4 })
  const body: Record<GlyphName, () => ReactNode> = {
    any: () => shape({ fill: "var(--faint)" }),
    todo: () => outline("faint"),
    briefed: () => (
      <>
        {outline("mute")}
        <path d="M4 4.9H8M4 7.1H8" stroke="var(--ink)" strokeWidth="1.1" strokeLinecap="round" />
      </>
    ),
    building: () => (
      <>
        {outline("blue")}
        <path
          d={kind === "deliverable" ? "M2.2 2.4H6V9.6H2.2z" : "M6 1.8A4.2 4.2 0 0 0 6 10.2z"}
          fill="var(--blue)"
        />
      </>
    ),
    shipped: () => (
      <>
        {outline("amber-line")}
        <circle cx="6" cy="6" r="1.9" fill="var(--amber)" />
      </>
    ),
    use: () => outline("ok", "var(--ok)"),
    met: () => (
      <>
        {outline("ok", "var(--ok)")}
        <path d="M3.7 6.2L5.3 7.7L8.3 4.5" fill="none" stroke="var(--solid)" strokeWidth="1.5" />
      </>
    ),
    late: () => (
      <>
        {outline("red", "var(--red)")}
        <path d="M6 3.4V6.5M6 8.3V8.5" stroke="var(--solid)" strokeWidth="1.5" strokeLinecap="round" />
      </>
    ),
    ms: () => shape({ fill: "none", stroke: "var(--ink)", strokeWidth: 1.4 }),
    msdone: () => shape({ fill: "var(--ink)", stroke: "var(--ink)", strokeWidth: 1.4 }),
  }
  return (
    <svg className="g" viewBox="0 0 12 12" aria-hidden="true">
      {body[name]()}
    </svg>
  )
}

const ICONS: Record<Tone, ReactNode> = {
  ok: (
    <>
      <circle cx="7" cy="7" r="5.5" />
      <path d="M4.6 7.2L6.3 8.9L9.5 5.4" />
    </>
  ),
  amb: (
    <>
      <path d="M7 1.9L12.6 11.8H1.4z" />
      <path d="M7 5.6V8M7 9.8V10" />
    </>
  ),
  red: (
    <>
      <rect x="1.6" y="1.6" width="10.8" height="10.8" rx="2.5" fill="currentColor" />
      <path d="M4.9 4.9L9.1 9.1M9.1 4.9L4.9 9.1" stroke="var(--solid)" />
    </>
  ),
  mut: <circle cx="7" cy="7" r="5.3" strokeDasharray="2.2 2" />,
  blu: <circle cx="7" cy="7" r="5.3" />,
  ink: (
    <>
      <circle cx="7" cy="7" r="5.3" />
      <path d="M7 4.2V7L9 8.2" />
    </>
  ),
}

export function Icon({ tone }: { tone: Tone }) {
  return (
    <svg
      className={`vi c-${tone}`}
      viewBox="0 0 14 14"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.4"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      {ICONS[tone]}
    </svg>
  )
}

/** A brief's status as a small page: a dot waits for approval, a plus proposes something new. */
export function BriefGlyph({ status }: { status: "waiting" | "new_system" }) {
  return (
    <svg
      className="g"
      viewBox="0 0 12 12"
      fill="none"
      stroke="var(--amber-line)"
      strokeWidth="1.2"
      strokeLinejoin="round"
      strokeLinecap="round"
      aria-hidden="true"
    >
      <path d="M2 1H7.2L10 3.8V11H2z" />
      {status === "waiting" ? <circle cx="6" cy="7" r="1.3" fill="var(--amber)" stroke="none" /> : <path d="M6 5V9M4 7H8" />}
    </svg>
  )
}

export function VerdictWord({ verdict }: { verdict: Verdict }) {
  const tone = verdictTone(verdict.word)
  return (
    <>
      <Icon tone={tone} />
      <span className={`c-${tone}`}>{verdict.word}</span>
    </>
  )
}

/** A verdict is never shown without the fact behind it. */
export function VerdictCell({ verdict }: { verdict: Verdict }) {
  return (
    <span className="v" title={`${verdict.word} · ${verdict.fact}`}>
      <b>
        <VerdictWord verdict={verdict} />
      </b>
      <small>{verdict.fact}</small>
    </span>
  )
}

export function Owner({ person, role = "owner" }: { person: Person | null; role?: "owner" | "sponsor" }) {
  if (!person)
    return (
      <span className="ow" title={`No ${role}`}>
        <span className="av none">?</span>
        <span className="c-amb">No {role}</span>
      </span>
    )
  return (
    <span className="ow" title={person.name}>
      <span className="av">{person.name.slice(0, 1).toUpperCase()}</span>
      <span>{person.name}</span>
    </span>
  )
}

/** A button that opens the panel for one thing and shows when it is the open one. */
export function Pick({
  value,
  className,
  title,
  style,
  children,
}: {
  value: string
  className: string
  title?: string
  style?: React.CSSProperties
  children: ReactNode
}) {
  const { picked, pick } = useRoadmap()
  return (
    <button
      type="button"
      className={className}
      title={title}
      style={style}
      aria-current={picked === value ? "true" : undefined}
      data-pick={value}
      onClick={() => pick(value)}
    >
      {children}
    </button>
  )
}

const LIFE: [GlyphName, string][] = [
  ["todo", "To come"],
  ["briefed", "Briefed"],
  ["building", "Building"],
  ["shipped", "Shipped"],
  ["use", "In use"],
  ["met", "Met"],
]
const LEVEL = { to_come: 0, briefed: 1, building: 2, shipped: 3, in_use: 4, met: 5 }

/** Where one item is between To come and Met. */
export function Lifeline({ item, started }: { item: Item; started: boolean }) {
  const level = LEVEL[item.state]
  return (
    <div className="life">
      {LIFE.map(([name, label], i) => (
        <div key={name} className={i === level ? "on" : ""}>
          <Glyph name={i === level && item.late_days ? "late" : i <= level && started ? name : "todo"} kind={item.kind} />
          {label}
        </div>
      ))}
    </div>
  )
}

export function Legend({ expected }: { expected?: boolean }) {
  const states: [GlyphName, string][] = [
    ["todo", "To come"],
    ["briefed", "Briefed"],
    ["building", "Building"],
    ["shipped", "Shipped, not used yet"],
    ["use", "In use"],
    ["met", "Met"],
    ["late", "Late"],
  ]
  return (
    <div className="ft">
      {states.map(([name, label]) => (
        <span key={name}>
          <Glyph name={name} />
          {label}
        </span>
      ))}
      {expected && (
        <span>
          <u />
          Expected by today
        </span>
      )}
    </div>
  )
}

function Steps({ row }: { row: Initiative }) {
  const { total, due } = row.counts
  return (
    <span className="sg" title={row.steps.map((s, i) => `${i + 1}. ${s.word}`).join("\n")}>
      {row.steps.map((s) => (
        <i key={s.key} className={glyphOf(s)} />
      ))}
      {due > 0 && total > 0 && (
        <u style={{ left: `calc(${(due / total) * 100}% + ${due === total ? 0 : 1}px)` }} />
      )}
    </span>
  )
}

function TargetCell({ row }: { row: Initiative }) {
  const m = row.measure
  return (
    <span className="v" title={`${row.target.word} · ${row.target.fact}`}>
      <b>
        <VerdictWord verdict={row.target} />
        {m && (
          <i>
            <span className="tw">target </span>
            {amount(m.target, m.unit)}
          </i>
        )}
      </b>
      {m && m.started && m.progress !== null && (
        <span className="mb">
          <i style={{ width: `${Math.max(0, Math.min(1, m.progress)) * 100}%` }} />
          {m.expected_progress !== null && <u style={{ left: `${Math.min(1, m.expected_progress) * 100}%` }} />}
        </span>
      )}
      <small>{row.target.fact}</small>
    </span>
  )
}

function Next({ row }: { row: Initiative }) {
  const { asOf } = useRoadmap()
  if (!row.next) return <small>{row.counts.total ? "All dates have passed" : "No dated steps"}</small>
  return (
    <small>
      <span className="tw">Next </span>
      {dated(row.next, asOf)} · {row.next.title}
    </small>
  )
}

function Row({ row, history }: { row: Initiative; history: boolean }) {
  const { started, asOf } = useRoadmap()
  const name = (
    <span className="nm">
      <b>{row.name}</b>
      <small>{row.goal}</small>
    </span>
  )
  if (!started)
    return (
      <Pick value={`ini:${row.key}`} className="rw">
        {name}
        <VerdictCell verdict={row.track} />
        <VerdictCell verdict={row.target} />
        <span className="v">
          <b>{row.counts.total} to come</b>
          <small>
            {row.next ? `First ${dated(row.next, asOf)} · ${row.next.title}` : "No dated steps"}
          </small>
        </span>
        <Owner person={row.owner} />
      </Pick>
    )
  const lines = weekLines(row.changes)
  const { due, due_in_use } = row.counts
  return (
    <Pick value={`ini:${row.key}`} className="rw">
      {name}
      <VerdictCell verdict={row.track} />
      <TargetCell row={row} />
      <span className="v">
        <b>{due ? `${due_in_use} of ${due} due in use` : "None due yet"}</b>
        <Steps row={row} />
        <Next row={row} />
      </span>
      <span className="wkc">
        {lines.map((l) => (
          <span key={l.text} className={`c-${l.tone}`}>
            {l.text}
          </span>
        ))}
        {!lines.length && <span className="c-mut">{history ? "No change" : "No history yet"}</span>}
      </span>
      <Owner person={row.owner} />
      <span className={`n ${row.agents_working ? "" : "c-mut"}`}>{row.agents_working}</span>
    </Pick>
  )
}

function GroupRow({ group }: { group: Group }) {
  const { started } = useRoadmap()
  const { due, due_in_use } = group.counts
  return (
    <Pick value={`grp:${group.key}`} className="rw gr">
      <span className="nm">
        <b>{group.name}</b>
        <small>{plural(group.initiatives.length, SUB)}</small>
      </span>
      <VerdictCell verdict={group.track} />
      <VerdictCell verdict={group.target} />
      <span className="v">
        <b>{due ? `${due_in_use} of ${due} due in use` : "None due yet"}</b>
      </span>
      {started && <span />}
      <Owner person={group.owner} role="sponsor" />
      {started && <span />}
    </Pick>
  )
}

export type SortName = "plan" | "track" | "target" | "next" | "owner"

/** The initiative table, the same row everywhere: grouped by initiative, or sorted flat. */
export function Table({
  groups,
  history,
  sort = "plan",
  onSort,
}: {
  groups: Group[]
  /** False before the first snapshot, when "no change" cannot be known. */
  history: boolean
  sort?: SortName
  onSort?: (sort: SortName) => void
}) {
  const { started } = useRoadmap()
  const head = (name: SortName, label: string, className = "") =>
    onSort ? (
      <button type="button" className={className} aria-pressed={sort === name} onClick={() => onSort(name)}>
        {label}
        {sort === name && name !== "plan" ? " ↓" : ""}
      </button>
    ) : (
      <span className={className}>{label}</span>
    )
  const flat = groups.flatMap((g) => g.initiatives)
  const order: Partial<Record<SortName, (a: Initiative, b: Initiative) => number>> = {
    track: (a, b) => b.track_rank - a.track_rank,
    target: (a, b) => b.target_rank - a.target_rank,
    next: (a, b) => (a.next?.date ?? "9999").localeCompare(b.next?.date ?? "9999"),
    owner: (a, b) => (a.owner?.name ?? "").localeCompare(b.owner?.name ?? ""),
  }
  const by = order[sort]
  return (
    <div className={started ? "" : "pre"}>
      <div className="rw hd">
        {head("plan", `${capital(listName(flat))} and goal`)}
        {head("track", "Track")}
        {head("target", "Target")}
        {head("next", started ? "Checkpoints" : "First checkpoint")}
        {started && <span>This week</span>}
        {head("owner", "Owner")}
        {started && <span className="n">Agents</span>}
      </div>
      {by
        ? [...flat].sort(by).map((row) => <Row key={row.key} row={row} history={history} />)
        : groups.map((group) => {
            // An initiative with nothing below it is its own row.
            const own = group.initiatives.length === 1 && group.initiatives[0].key === group.key
            return (
              <div key={group.key}>
                {!own && <GroupRow group={group} />}
                {group.initiatives.map((row) => (
                  <Row key={row.key} row={row} history={history} />
                ))}
              </div>
            )
          })}
    </div>
  )
}
