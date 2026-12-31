// Team and fleets: a card per person, one person's section, and the person panel.

import type { Group } from "@/lib/api/roadmap"
import { roadmapViewsApi, type Box, type PersonData, type TeamData, type TeamPerson, type ViewItem } from "@/lib/api/roadmap-views"
import { capital, countLevels, listName, TOP } from "@/lib/roadmap-names"

import { dated, dayNumber, fmt, glyphOf, needCount, plural, shortDay, useRoadmap, verdictTone, wordTone, type Tone } from "./roadmap-model"
import { Glyph, Icon, Legend, Pick, Table, VerdictWord } from "./roadmap-parts"
import { boxRows, isoOf, onBox, same, useStamped, type BoxRow } from "./roadmap-views-model"

/** Items with no owner shown before the plan starts. */
const FIRST_UNOWNED = 12
/** How many shipped items a section lists. */
const SHIPPED_ROWS = 8
const SHIPPED_DAYS = 30

type Session = TeamPerson["sessions"][number]

const NEXT_TONE: Record<string, Tone> = { amber: "amb", red: "red", muted: "mut", ink: "ink" }

const busy = (boxes: Box[], sessions: Session[]) =>
  boxes.filter((b) => sessions.some((s) => onBox(s, b))).length

const boxCount = (n: number) => (n === 1 ? "1 box" : `${n} boxes`)

/** How much room the boxes this reader may start on still have, in the Overview's words. */
function freeWords(free: number | null): string {
  if (free === null) return ""
  return free ? `${free} free` : "None free"
}

/** What one session works on, by the items its ticket names. */
const itemOf = (session: Session, items: Map<string, ViewItem>) =>
  session.items.map((k) => items.get(k)).find((i) => !!i) ?? null

interface SessionRowProps {
  row: BoxRow
  items: Map<string, ViewItem>
  className: string
  /** The person whose card or section this is. */
  owner: string
}

/** The name of whoever runs a session on someone else's box, or "" for the owner's own. */
function useGuest(owner: string) {
  const { people } = useRoadmap()
  return (session: Session | null) =>
    !session || same(session.owner, owner) ? "" : (people.find((p) => same(p.id, session.owner))?.name ?? session.owner)
}

function SessionRow({ row, items, className, owner }: SessionRowProps) {
  const guest = useGuest(owner)(row.session)
  if (!row.session)
    return (
      <div className={className}>
        <span>{row.label}</span>
        <span />
        <span className="c-mut">{row.status === "inactive" ? "Offline" : "No live session"}</span>
      </div>
    )
  const item = itemOf(row.session, items)
  const linked = row.session.items[0]
  if (!item && linked)
    return (
      <Pick value={`item:${linked}`} className={className}>
        <span>{row.label}</span>
        <Glyph name="any" />
        <span className="cut">Linked work</span>
        <small>{guest}</small>
      </Pick>
    )
  if (!item)
    return (
      <div className={className}>
        <span>{row.label}</span>
        <Glyph name="any" />
        <span className="cut c-mut" title={row.session.task}>
          No agent work linked
        </span>
        <small>{guest}</small>
      </div>
    )
  return (
    <Pick value={`item:${item.key}`} className={className}>
      <span>{row.label}</span>
      <Glyph name={glyphOf(item)} kind={item.kind} />
      <span className="cut">{item.title}</span>
      <small>
        {guest ? `${guest} · ` : ""}
        {item.initiative.name}
        {row.session.pr ? " · pull request open" : ""}
      </small>
    </Pick>
  )
}

/** Every dated item of a roadmap, by key, for naming what a session works on. */
function useItems(roadmap: string) {
  const { asOf } = useRoadmap()
  // The widest range the calendar takes: a year back and about a year ahead.
  const from = isoOf(dayNumber(asOf) - 400)
  const to = isoOf(dayNumber(asOf) + 400)
  const found = useStamped(`items|${roadmap}|${from}`, () => roadmapViewsApi.calendar(roadmap, from, to))
  return { items: new Map((found.value?.items ?? []).map((i) => [i.key, i])), loaded: !!found.value, failed: found.failed }
}

function UnownedRow({ item }: { item: ViewItem }) {
  const { asOf } = useRoadmap()
  return (
    <Pick value={`item:${item.key}`} className="ln ch">
      <span className="k">
        <Glyph name={glyphOf(item)} kind={item.kind} />
        {item.word}
      </span>
      <span className="t">
        {item.title}
        <small>due {dated(item, asOf)}</small>
      </span>
      <span className="r t">{item.initiative.name}</span>
    </Pick>
  )
}

function PersonCard({ row, items, onOpen }: { row: TeamPerson; items: Map<string, ViewItem>; onOpen: (person: string) => void }) {
  const name = row.person.name
  const boxes = row.workstations
  return (
    <div className="card">
      <button type="button" className="ph" title={`Open ${name}'s section`} onClick={() => onOpen(row.person.id)}>
        <span className="av">{name.slice(0, 1).toUpperCase()}</span>
        <b>{name}</b>
        <span className="f">
          <span className={row.late ? "c-red" : ""}>{row.late ? `${row.late} late` : "None late"}</span>
          <span className={row.unused ? "c-amb" : ""}>{row.unused ? `${row.unused} unused` : "None unused"}</span>
          <span>
            <i>{row.sessions.length}</i> {row.sessions.length === 1 ? "agent" : "agents"} on <i>{busy(boxes, row.sessions)}</i> of {boxes.length}{" "}
            {boxes.length === 1 ? "box" : "boxes"}
          </span>
          {row.free_capacity !== null && <span>{freeWords(row.free_capacity)}</span>}
          <span className="c-ink">Open section ›</span>
        </span>
      </button>
      <div className="pc3">
        <div>
          <h4>Owns {countLevels(row.initiatives)}</h4>
          {row.initiatives.map((i) => (
            <Pick key={i.key} value={`ini:${i.key}`} className="oi" title={i.name}>
              <b>{i.name}</b>
              <span className="vw" title={i.track.fact}>
                <VerdictWord verdict={i.track} />
              </span>
              <span className="vw" title={i.target.fact}>
                <VerdictWord verdict={i.target} />
              </span>
            </Pick>
          ))}
          {!row.initiatives.length && <span className="oi c-mut">Nothing yet</span>}
          <div className="briefs" title="No brief yet, due in the next 60 days">
            Briefs to write: {row.briefs_to_write} <span className="c-mut">due in 60 days</span>
          </div>
        </div>
        <div>
          <h4>Boxes and live agent sessions</h4>
          {boxRows(boxes, row.sessions).map((b) => (
            <SessionRow key={b.id} row={b} items={items} className="bxr" owner={row.person.id} />
          ))}
          {!boxes.length && !row.sessions.length && <span className="bxr c-mut one">No box is registered</span>}
        </div>
        <div>
          <h4>Shipped this week</h4>
          {row.shipped_this_week.map((s) => {
            const item = items.get(s.key)
            return (
              <Pick key={s.key} value={`item:${s.key}`} className="bxr two-col">
                {item ? <Glyph name={glyphOf(item)} kind={item.kind} /> : <Glyph name="shipped" />}
                <span className="cut">{s.title}</span>
              </Pick>
            )
          })}
          {!row.shipped_this_week.length && <span className="bxr c-mut one">Nothing</span>}
        </div>
      </div>
    </div>
  )
}

/** True before the plan starts while nobody owns anything and no session names an item. */
const nothingYet = (team: TeamData, started: boolean) =>
  !started && team.people.every((p) => !p.initiatives.length && p.sessions.every((s) => !s.items.length))

export function TeamView({ roadmap, onPerson }: { roadmap: string; onPerson: (person: string) => void }) {
  const found = useStamped(`team|${roadmap}`, () => roadmapViewsApi.team(roadmap))
  const { items, loaded, failed } = useItems(roadmap)
  const { started, asOf } = useRoadmap()
  const team = found.value
  if (found.failed || failed) return <p className="quiet">The team could not be loaded.</p>
  if (!team || !loaded) return <p className="quiet">Loading…</p>
  const unowned = [...team.unowned_ready].sort((a, b) => a.date.localeCompare(b.date))
  if (nothingYet(team, started)) {
    const first = [...items.values()].filter((i) => !i.owner && !i.shipped_on && i.date >= asOf).slice(0, FIRST_UNOWNED)
    return (
      <>
        <div className="card">
          <div className="h">
            <b>No box names a roadmap item yet</b>
            <span>Boxes, agent sessions and shipped work appear here when an owner takes an initiative.</span>
          </div>
          <div className="people">
            <b>People who can own an initiative</b>
            {team.people.map((p) => (
              <button key={p.person.id} type="button" className="ow" onClick={() => onPerson(p.person.id)}>
                <span className="av">{p.person.name.slice(0, 1).toUpperCase()}</span>
                <span>{p.person.name}</span>
              </button>
            ))}
            {!team.people.length && <span className="c-mut">The roadmap file names nobody.</span>}
          </div>
        </div>
        <div className="card">
          <div className="h">
            <b>First items that need an owner</b>
            <span>soonest first</span>
          </div>
          {first.map((item) => (
            <UnownedRow key={item.key} item={item} />
          ))}
          {!first.length && <p className="quiet pad-x">Every coming item has an owner.</p>}
        </div>
      </>
    )
  }
  // Items due soon or already late.
  const soon = isoOf(dayNumber(asOf) + 45)
  const ready = unowned.filter((i) => i.date <= soon)
  return (
    <>
      {team.people.map((p) => (
        <PersonCard key={p.person.id} row={p} items={items} onOpen={onPerson} />
      ))}
      {!team.people.length && <p className="quiet">Nobody on this roadmap has a box or owns an item.</p>}
      <div className="card">
        <div className="h">
          <b>No owner</b>
          <span>
            {ready.length
              ? `${plural(ready.length, "item")} due in the next 45 days or late, with nothing left to wait for`
              : "no item without an owner is due in the next 45 days"}
          </span>
        </div>
        {ready.map((item) => (
          <UnownedRow key={item.key} item={item} />
        ))}
      </div>
    </>
  )
}

function Stat({ label, value, note, onClick }: { label: string; value: React.ReactNode; note: string; onClick?: () => void }) {
  const inner = (
    <>
      <em>{label}</em>
      <span className="big1">{value}</span>
      <small>{note}</small>
    </>
  )
  return onClick ? (
    <button type="button" onClick={onClick}>
      {inner}
    </button>
  ) : (
    <div>{inner}</div>
  )
}

/** What this person shipped in the last 30 days, newest first. */
const shippedLately = (items: ViewItem[], asOf: string) =>
  items
    .filter((i) => i.shipped_on && dayNumber(asOf) - dayNumber(i.shipped_on) <= SHIPPED_DAYS)
    .sort((a, b) => b.shipped_on!.localeCompare(a.shipped_on!))

const inUse = (i: ViewItem) => i.state === "in_use" || i.state === "met"

interface SectionProps {
  data: PersonData
  /** Every item of the roadmap: a session can work on someone else's. */
  all: Map<string, ViewItem>
  onPerson: (person: string) => void
  onBack: () => void
}

function Section({ data, all, onPerson, onBack }: SectionProps) {
  const { asOf, started, people, view, pick } = useRoadmap()
  const name = data.person.name
  const shipped = shippedLately(data.items, asOf)
  const needs = data.needs_you
  const types = [...new Set(needs.map((n) => n.type))]
  const rows = boxRows(data.workstations, data.sessions)
  const groups: Group[] = data.rows.map((r) => ({ ...r, initiatives: [r] }))
  const owns = data.initiatives.map((i) => i.name)
  const owned = countLevels(data.initiatives)
  return (
    <>
      <div className="crumb">
        <button type="button" onClick={onBack}>
          ‹ Team and fleets
        </button>
        <span>/</span>
        <span>{name}</span>
      </div>
      <div className="ip">
        <div className="pn">
          <span className="av">{name.slice(0, 1).toUpperCase()}</span>
          <div>
            <h2>{name}'s section</h2>
            <p>
              {owns.length
                ? `Owns ${owned}: ${owns.join(", ")}.`
                : started
                  ? `Owns no ${TOP} now.`
                  : "Owns nothing yet. Owners are assigned before the plan starts."}
            </p>
          </div>
        </div>
        <div className="tabs wrap" role="group" aria-label="Person">
          {people.map((p) => (
            <button key={p.id} type="button" aria-pressed={same(p.id, data.person.id)} onClick={() => onPerson(p.id)}>
              {p.name}
            </button>
          ))}
        </div>
      </div>
      <div className="card f4 fs">
        <Stat
          label={`Needs ${name} today`}
          value={needs.length}
          note={types.slice(0, 2).map((t) => needCount(t, needs.filter((n) => n.type === t).length)).join(" · ") || "nothing waits"}
          onClick={() => view("over", { person: data.person.id })}
        />
        <Stat label="Late" value={data.late || "None"} note={data.unused ? `${data.unused} shipped and unused` : "nothing unused"} />
        <Stat
          label="Agents now"
          value={data.sessions.length}
          note={freeWords(data.free_capacity) || boxCount(data.workstations.length)}
        />
        <Stat label="Shipped in 30 days" value={shipped.length} note={`${shipped.filter(inUse).length} in use`} />
      </div>
      <div className="card">
        <div className="h">
          <b>Your next items</b>
          <span>the next 5 by date that staff do not use yet · open a row for its details</span>
        </div>
        <div className="ni hd">
          <span />
          <span>Item</span>
          <span>Date</span>
          <span>State</span>
          <span>Ready for agents</span>
          <span>Next action</span>
        </div>
        {data.next_items.map((item) => {
          const done = item.ready.filter((s) => s === "ready").length
          return (
            <button key={item.key} type="button" className="ni" onClick={() => pick(`item:${item.key}`)}>
              <Glyph name={glyphOf(item)} kind={item.kind} />
              <span className="m">
                <b>{item.title}</b>
                <small>{item.initiative.name}</small>
              </span>
              <span className="nd">{dated(item, asOf)}</span>
              <span className={`st c-${wordTone(item.word)}`}>
                {item.word}
                {item.late_days ? `, ${plural(item.late_days, "day")}` : ""}
              </span>
              <span className="rf">
                <span className="p5" title={`${done} of 5 parts are ready`}>
                  {item.ready.map((s, i) => (
                    <i key={i} className={s === "ready" ? "ready" : s === "waiting" ? "wait" : ""} />
                  ))}
                </span>
                {done} of 5
              </span>
              <span className={`na c-${NEXT_TONE[item.next.tone] ?? "ink"}`}>{item.next.text}</span>
            </button>
          )
        })}
        {!data.next_items.length && (
          <p className="quiet pad-x">{data.items.length ? "Every item is in use." : `Assign an open roadmap item to ${name} to fill this list.`}</p>
        )}
      </div>
      <div className="card tb">
        <div className="h">
          <b>{capital(listName(data.rows))}s</b>
          <span>{data.rows.length || "none"}</span>
        </div>
        {data.rows.length ? (
          <Table groups={groups} history={data.history} />
        ) : (
          <p className="quiet pad-x">No {TOP} has {name} as its owner.</p>
        )}
        {started && data.rows.length > 0 && <Legend expected />}
      </div>
      <div className="two eq">
        <div className="card">
          <div className="h">
            <b>Boxes and live agent sessions</b>
            <span>
              {boxCount(data.workstations.length)}
              {data.free_capacity !== null ? `, ${freeWords(data.free_capacity).toLowerCase()}` : ""}
            </span>
          </div>
          <div className="in">
            {rows.map((row) => (
              <SessionRow key={row.id} row={row} items={all} className="dr bx1" owner={data.person.id} />
            ))}
            {!rows.length && <p className="quiet">No box is registered and no session is live.</p>}
          </div>
        </div>
        <div className="card">
          <div className="h">
            <b>What {name} shipped</b>
            <span>last 30 days</span>
          </div>
          <div className="in">
            {shipped.slice(0, SHIPPED_ROWS).map((item) => (
              <Pick key={item.key} value={`item:${item.key}`} className="dr">
                <Glyph name={glyphOf(item)} kind={item.kind} />
                <span className="cut">{item.title}</span>
                <span className="r">
                  {fmt(item.shipped_on, asOf)} · <span className={`c-${wordTone(item.word)}`}>{item.word}</span>
                </span>
              </Pick>
            ))}
            {!shipped.length && <p className="quiet">Nothing in the last 30 days.</p>}
            {shipped.length > SHIPPED_ROWS && <p className="quiet">And {shipped.length - SHIPPED_ROWS} more.</p>}
          </div>
        </div>
      </div>
    </>
  )
}

export function PersonSection({
  roadmap,
  person,
  onPerson,
  onBack,
}: {
  roadmap: string
  person: string
  onPerson: (person: string) => void
  onBack: () => void
}) {
  const found = useStamped(`person|${roadmap}|${person}`, () => roadmapViewsApi.person(roadmap, person))
  const { items } = useItems(roadmap)
  if (found.failed)
    return (
      <>
        <div className="crumb">
          <button type="button" onClick={onBack}>
            ‹ Team and fleets
          </button>
        </div>
        <p className="quiet">This section could not be loaded. The person may have left the roadmap.</p>
      </>
    )
  if (!found.value) return <p className="quiet">Loading…</p>
  return <Section data={found.value} all={items} onPerson={onPerson} onBack={onBack} />
}

function Fact({ name, value }: { name: string; value: React.ReactNode }) {
  return (
    <div className="kv">
      <span>{name}</span>
      <span>{value}</span>
    </div>
  )
}

/** The content of the person panel: now, what they own and what agents work on. */
export function PersonContent({ roadmap, data, onOpen }: { roadmap: string; data: PersonData; onOpen: () => void }) {
  const { items } = useItems(roadmap)
  const guestOf = useGuest(data.person.id)
  // Every linked key stays, also one the loaded items cannot name.
  const working = data.sessions.flatMap((s) => s.items.map((key) => ({ s, key })))
  return (
    <>
      <button type="button" className="btn" style={{ width: "100%", marginTop: 12 }} onClick={onOpen}>
        Open {data.person.name}'s section
      </button>
      <h4>Now</h4>
      <Fact
        name="Boxes"
        value={`${data.workstations.length}${data.free_capacity !== null ? `, ${freeWords(data.free_capacity).toLowerCase()}` : ""}`}
      />
      <Fact name="Live agent sessions" value={data.sessions.length} />
      <Fact name="Late" value={data.late || "None"} />
      <Fact name="Unused over 14 days" value={data.unused || "None"} />
      <Fact name="Briefs to write, due in 60 days" value={data.briefs_to_write || "None"} />
      <h4>Owns</h4>
      {data.initiatives.map((i) => (
        <Pick key={i.key} value={`ini:${i.key}`} className="dr hi">
          <Icon tone={verdictTone(i.track.word)} />
          <span className="cut">
            {i.name}
            <small>
              {i.track.word} · {i.track.fact}
            </small>
          </span>
        </Pick>
      ))}
      {!data.initiatives.length && <p className="quiet">Nothing yet.</p>}
      <h4>Agents work on</h4>
      {working.map(({ s, key }) => {
        const item = items.get(key)
        const where = [guestOf(s), s.workstation].filter(Boolean).join(" · ")
        return item ? (
          <ItemRow key={`${s.id}|${key}`} item={item} right={where} />
        ) : (
          <Unnamed key={`${s.id}|${key}`} item={key} title="Linked work" right={where} />
        )
      })}
      {!working.length && <p className="quiet">{data.sessions.length ? "No agent work linked." : "Nothing now."}</p>}
      <h4>Shipped this week</h4>
      {data.shipped_this_week.map((s) => {
        const item = items.get(s.key)
        return item ? <ItemRow key={s.key} item={item} /> : <Unnamed key={s.key} item={s.key} title={s.title} />
      })}
      {!data.shipped_this_week.length && <p className="quiet">Nothing.</p>}
    </>
  )
}

/** A row for an item that is not among the loaded ones. */
function Unnamed({ item, title, right }: { item: string; title: string; right?: string }) {
  return (
    <Pick value={`item:${item}`} className="dr">
      <Glyph name="any" />
      <span className="cut">{title}</span>
      <span className="r">{right}</span>
    </Pick>
  )
}

function ItemRow({ item, right }: { item: ViewItem; right?: string }) {
  const { asOf } = useRoadmap()
  return (
    <Pick value={`item:${item.key}`} className="dr">
      <Glyph name={glyphOf(item)} kind={item.kind} />
      <span className="cut">{item.title}</span>
      <span className="r">{right ?? `${item.word} · ${shortDay(item.date, asOf)}`}</span>
    </Pick>
  )
}
