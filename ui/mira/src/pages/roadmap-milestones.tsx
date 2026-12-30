// The Milestones view: one card per milestone, then the chosen one's journey,
// decision and deliverables.

import { roadmapApi, type Item, type Milestone, type MilestonePage, type Proof } from "@/lib/api/roadmap"
import { useAsync } from "@/lib/hooks"
import { capital, listName } from "@/lib/roadmap-names"

import {
  BRIEF_WORDS,
  dated,
  fmt,
  glyphOf,
  plural,
  useRoadmap,
  wordTone,
} from "./roadmap-model"
import { BriefGlyph, Glyph, Pick, VerdictCell } from "./roadmap-parts"

const LEVEL = { to_come: 0, briefed: 1, building: 2, shipped: 3, in_use: 4, met: 5 }

/** The milestone shown first: the next dated one, else the last. */
function nextMilestone(list: Milestone[], asOf: string): Milestone | undefined {
  const datedOnes = list.filter((m) => m.date)
  return datedOnes.find((m) => m.date! >= asOf) ?? datedOnes[datedOnes.length - 1] ?? list[0]
}

function forecastLine(m: Milestone, asOf: string, started: boolean, startsOn: string | null) {
  if (!m.date) {
    const next = m.steps.map((s) => s.date).filter((d) => d >= asOf).sort()[0]
    return next ? `Next due ${fmt(next, asOf)}` : "No date ahead"
  }
  if (!started) return startsOn ? `Forecast starts ${fmt(startsOn, asOf)}` : "No forecast yet"
  if (!m.forecast) return "No deliverables yet"
  if (m.steps.every((s) => LEVEL[s.state] >= LEVEL.shipped)) return `All shipped by ${fmt(m.forecast, asOf)}`
  return (
    <>
      Forecast <span className={m.forecast > m.date ? "c-red" : "c-ok"}>{fmt(m.forecast, asOf)}</span>
    </>
  )
}

function Card({ m, selected, startsOn, onSelect }: { m: Milestone; selected: boolean; startsOn: string | null; onSelect: () => void }) {
  const { asOf, started } = useRoadmap()
  const left = m.days_left
  return (
    <button type="button" className="card mc" aria-current={selected ? "true" : undefined} onClick={onSelect}>
      <span className="tp">
        <Glyph name="ms" kind="milestone" />
        {m.date ? `${m.key} · ${fmt(m.date, asOf)}${m.proposed ? "?" : ""}` : "No single date"}
        <i>{left === null ? "Ongoing" : left > 0 ? `${plural(left, "day")} left` : left === 0 ? "today" : "passed"}</i>
      </span>
      <b>{m.name}</b>
      <span className="big">
        {started ? `${m.in_use} of ${plural(m.deliverables, "deliverable")} in use` : `${plural(m.deliverables, "deliverable")} to come`}
      </span>
      {started && m.steps.length > 0 && (
        <span className="sg">
          {m.steps.map((s) => (
            <i key={s.key} className={glyphOf(s)} />
          ))}
        </span>
      )}
      <span className="fc">{forecastLine(m, asOf, started, startsOn)}</span>
      <span className="fc" title="Deliverables whose brief is approved">
        {m.briefs_approved} of {plural(m.deliverables, "brief")} approved
      </span>
      <VerdictCell verdict={m.track} />
    </button>
  )
}

function proofLine(item: Item & { proof: Proof }, asOf: string): string {
  const used = item.proof.records[item.proof.records.length - 1]?.used_by
  if (item.state === "in_use" || item.state === "met")
    return `Proof: ${used || "seen in use"}, seen ${fmt(item.proof.last_seen, asOf)}`
  if (item.shipped_on) return `Proof: ${used || "none yet"}`
  return `No proof yet, waits for ${item.title}`
}

function Journey({ page }: { page: MilestonePage }) {
  const { asOf } = useRoadmap()
  if (!page.journey.length) return null
  return (
    <div className="jr">
      {page.journey.map((step, i) => {
        // The step is as far as its least finished item, a late one first.
        const worst = [...step.items].sort((a, b) => LEVEL[a.state] - LEVEL[b.state] || b.late_days - a.late_days)[0]
        const approved = step.items.filter((d) => d.brief === "approved").length
        return (
          <div key={step.title} className="js2">
            <b>
              {i + 1}. {step.title}
            </b>
            {worst && (
              <>
                <span className="s">
                  <Glyph name={glyphOf(worst)} kind="deliverable" />
                  <span className={`c-${wordTone(worst.word)}`}>{worst.word}</span>
                </span>
                <small>{proofLine(worst, asOf)}</small>
                <span className="bs">
                  {step.items.length === 1 ? BRIEF_WORDS[worst.brief] : `${approved} of ${step.items.length} briefs approved`}
                </span>
              </>
            )}
          </div>
        )
      })}
    </div>
  )
}

function Deliverables({ page }: { page: MilestonePage }) {
  const { asOf } = useRoadmap()
  return (
    <>
      <div className="dt hd">
        <span />
        <span>Deliverable and its result</span>
        <span>State</span>
        <span>Brief</span>
        <span>Date</span>
        <span>{capital(listName(page.deliverables.map((d) => d.initiative)))}</span>
        <span>Owner</span>
        <span className="n">Agents</span>
      </div>
      {page.deliverables.map((d) => (
        <Pick key={d.key} value={`item:${d.key}`} className="dt">
          <Glyph name={glyphOf(d)} kind="deliverable" />
          <span>
            <b>{d.title}</b>
            <small>{d.exit}</small>
          </span>
          <span className={`c-${wordTone(d.word)}`}>
            {d.word}
            {d.late_days ? `, ${plural(d.late_days, "day")}` : d.unused_days > 14 ? ", unused" : ""}
          </span>
          <span className="bs" title={BRIEF_WORDS[d.brief]}>
            {d.brief === "waiting" || d.brief === "new_system" ? (
              <BriefGlyph status={d.brief} />
            ) : (
              <span className="c-mut">{d.brief === "approved" ? "Yes" : "No"}</span>
            )}
          </span>
          <span>{dated(d, asOf)}</span>
          <span className="cut c-mut" title={d.initiative.name}>
            {d.initiative.name}
          </span>
          <span className={d.owner ? "" : "c-amb"}>{d.owner?.name ?? "No owner"}</span>
          <span className="n c-mut">{d.agents}</span>
        </Pick>
      ))}
      {!page.deliverables.length && <p className="quiet" style={{ padding: "10px 16px" }}>No deliverables are linked.</p>}
    </>
  )
}

function Chosen({ roadmap, m }: { roadmap: string; m: Milestone }) {
  const { asOf } = useRoadmap()
  const stamp = `${roadmap}|${m.key}`
  const found = useAsync(() => roadmapApi.milestone(roadmap, m.key).then((page) => ({ stamp, page })), [stamp])
  const page = found.data?.stamp === stamp ? found.data.page : null
  return (
    <div className="card jc">
      <div className="h">
        <b>
          {m.date ? `${m.key} ` : ""}
          {m.name}
        </b>
        <span>{m.summary}</span>
        <Pick value={`ms:${m.key}`} className="end c-mut">
          Open milestone
        </Pick>
      </div>
      {found.error ? (
        <p className="quiet" style={{ padding: "10px 16px" }}>This milestone could not be loaded.</p>
      ) : !page ? (
        <p className="quiet" style={{ padding: "10px 16px" }}>Loading…</p>
      ) : (
        <>
          <Journey page={page} />
          {m.decision && (
            <div className="dec">
              <Glyph name={m.decision.result ? "msdone" : "ms"} kind="milestone" />
              <b>{m.decision.question}</b>
              <span>{m.decision.result ?? "Not recorded yet"}</span>
              <span>
                {m.decision.result ? "Recorded" : m.date ? `due ${fmt(m.date, asOf)}` : "No date"}
                {m.decision.owner ? ` · ${m.decision.owner.name}` : ""}
              </span>
            </div>
          )}
          <Deliverables page={page} />
        </>
      )}
    </div>
  )
}

export function MilestonesView({
  roadmap,
  milestones,
  startsOn,
  selected,
  onSelect,
}: {
  roadmap: string
  milestones: Milestone[]
  startsOn: string | null
  selected: string
  onSelect: (key: string) => void
}) {
  const { asOf } = useRoadmap()
  const chosen = milestones.find((m) => m.key === selected) ?? nextMilestone(milestones, asOf)
  if (!chosen)
    return (
      <div className="emp">
        <h2>No milestones yet</h2>
        <p>This roadmap was loaded without any.</p>
      </div>
    )
  return (
    <>
      <div className="mcs">
        {milestones.map((m) => (
          <Card key={m.key} m={m} selected={m.key === chosen.key} startsOn={startsOn} onSelect={() => onSelect(m.key)} />
        ))}
      </div>
      <Chosen roadmap={roadmap} m={chosen} />
    </>
  )
}
