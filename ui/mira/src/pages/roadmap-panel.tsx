// The side panel. It stays closed until something is selected, and always has a way up.

import { useEffect, type ReactNode } from "react"

import {
  roadmapApi,
  type Group,
  type Initiative,
  type InitiativePage,
  type MilestonePage,
  type Packet,
  type Proof,
} from "@/lib/api/roadmap"
import { useAsync } from "@/lib/hooks"
import { roadmapViewsApi } from "@/lib/api/roadmap-views"
import { capital, levelName, SUB, SUB_TITLE, TOP } from "@/lib/roadmap-names"

import { Actions } from "./roadmap-actions"
import { DayContent } from "./roadmap-calendar"
import { ItemLine } from "./roadmap-initiative"
import {
  BRIEF_WORDS,
  dated,
  fmt,
  glyphOf,
  measureRange,
  monthName,
  plural,
  useRoadmap,
  wordTone,
  verdictTone,
  ago,
  amount,
  levelText,
  usedBy,
} from "./roadmap-model"
import { itemSubject } from "./roadmap-chat"
import { Glyph, Icon, Lifeline, Pick, VerdictCell } from "./roadmap-parts"
import { PersonContent } from "./roadmap-team"
import { dayTitle } from "./roadmap-views-model"

function Shell({ up, title, onClose, children }: { up: ReactNode; title: string; onClose: () => void; children?: ReactNode }) {
  return (
    <aside className="pnl" aria-label="Details">
      <div className="pt0">
        {up}
        <button type="button" className="x" aria-label="Close" onClick={onClose}>
          ×
        </button>
      </div>
      <h2>{title}</h2>
      {children}
    </aside>
  )
}

function Fact({ name, children, onClick }: { name: string; children: ReactNode; onClick?: () => void }) {
  const inner = (
    <>
      <span>{name}</span>
      <span>{children}</span>
    </>
  )
  return onClick ? (
    <button type="button" className="kv" onClick={onClick}>
      {inner}
    </button>
  ) : (
    <div className="kv">{inner}</div>
  )
}

const missing = (text: string) => <span className="c-amb">{text}</span>

function Loading({ failed, onClose }: { failed: boolean; onClose: () => void }) {
  return (
    <Shell up={null} title={failed ? "This could not be loaded" : "Loading…"} onClose={onClose}>
      {failed && <p className="quiet">It may have left the roadmap.</p>}
    </Shell>
  )
}

/** What `fetch` returns for `stamp`, and nothing left over from the one before. */
function useFor<T>(stamp: string, fetch: () => Promise<T>) {
  const found = useAsync(() => fetch().then((value) => ({ stamp, value })), [stamp])
  return { value: found.data?.stamp === stamp ? found.data.value : null, failed: !!found.error }
}

function ItemBody({ roadmap, packet, onClose }: { roadmap: string; packet: Packet; onClose: () => void }) {
  const { asOf, started, open, pick, packet: openPacket } = useRoadmap()
  const item = packet.item
  const brief = (packet.parts[2]?.content ?? {}) as Record<string, unknown>
  const build = (packet.parts[3]?.content ?? {}) as Record<string, unknown>
  const flight = (packet.parts[5]?.content ?? {}) as { sessions?: { id: string; owner: string; workstation: string; pr: string }[] }
  const proof = (packet.parts[7]?.content ?? {}) as Partial<Proof>
  const text = (value: unknown) => (typeof value === "string" ? value : "")
  const owner = item.owner
  const rows: [string, string][] = [
    ["Result", text(brief.result)],
    ["Journey", text(brief.journey)],
    ["Proof check", text(brief.proof_check)],
    ["Outcome check", text(brief.outcome_check)],
    ["Builds on", text(build.builds_on)],
    ["Where it lives", text(build.lives_at)],
    ["Look", text(build.look)],
    ["Proposes", text(build.proposes)],
  ]
  return (
    <Shell
      up={
        <Pick value={item.milestone ? `ms:${item.milestone}` : `ini:${item.initiative.key}`} className="">
          ‹ {item.milestone ?? item.initiative.name}
        </Pick>
      }
      title={item.title}
      onClose={onClose}
    >
      {item.exit && <p className="goal">{item.exit}</p>}
      <Lifeline item={item} started={started} />
      <button type="button" className="btn" style={{ width: "100%", marginTop: 14 }} onClick={() => openPacket(item.key)}>
        Open work packet
      </button>
      <h4>Status</h4>
      <Fact name="State">
        <span className={`c-${wordTone(item.word)}`}>
          {item.word}
          {item.late_days ? `, ${plural(item.late_days, "day")}` : ""}
          {!item.late_days && item.unused_days > 14 ? ", unused" : ""}
        </span>
      </Fact>
      <Fact name="Date">
        {dated(item, asOf)} · {item.proposed ? "proposed" : "agreed in the plan"}
      </Fact>
      {item.date !== item.plan_date && (
        <Fact name="Original date">
          {fmt(item.plan_date, asOf)}
          {packet.moves.length > 0 && ` · moved ${fmt(packet.moves[packet.moves.length - 1].on, asOf)}`}
        </Fact>
      )}
      <Fact name="Owner" onClick={owner ? () => pick(`who:${owner.id}`) : undefined}>
        {owner ? owner.name : missing("No owner")}
      </Fact>
      <Fact name={capital(levelName(item.initiative.parent))} onClick={() => open(item.initiative.key)}>
        {item.initiative.name}
      </Fact>
      {item.kind === "deliverable" && (
        <Fact name="Journey step">
          {packet.journey_step ? `${packet.journey_step.number}. ${packet.journey_step.title}` : "No single step"}
        </Fact>
      )}
      {packet.forecast && started && (
        <Fact name="Forecast">
          <span className={packet.forecast > item.date ? "c-red" : ""}>{fmt(packet.forecast, asOf)}</span>
        </Fact>
      )}
      <Actions subject={itemSubject(roadmap, packet, asOf)} />
      <h4>Brief</h4>
      <div className="br">
        <span>Status</span>
        <span className={item.brief === "approved" ? "" : item.brief === "none" ? "c-mut" : "c-amb"}>{BRIEF_WORDS[item.brief]}</span>
      </div>
      {rows
        .filter(([, value]) => value)
        .map(([name, value]) => (
          <div key={name} className="br">
            <span>{name}</span>
            <span>{value}</span>
          </div>
        ))}
      {text(brief.note) && (
        <div className="br">
          <span>Sent back</span>
          <span>{text(brief.note)}</span>
        </div>
      )}
      {item.brief === "none" && <p className="quiet">Building cannot start without a brief.</p>}
      <h4>Proof</h4>
      <Fact name="Level to pass">{levelText(proof) || "Not defined yet"}</Fact>
      <Fact name="Used by">
        {item.shipped_on ? usedBy(proof) : "Not shipped"}
      </Fact>
      {item.shipped_on && (
        <Fact name="Freshness">
          {item.stale
            ? missing(`last seen ${fmt(item.last_proof, asOf)}, over the 30-day limit`)
            : item.last_proof
              ? `last seen ${fmt(item.last_proof, asOf)}`
              : "never seen in daily work"}
        </Fact>
      )}
      {item.kind === "deliverable" && (
        <>
          <h4>Needs</h4>
          {packet.needs.map((e) => (
            <ItemLine key={e.item} item={{ ...e, key: e.item }} />
          ))}
          {!packet.needs.length && <p className="quiet">Nothing. It can start now.</p>}
          <h4>Needed by</h4>
          {packet.unblocks.map((e) => (
            <ItemLine key={e.item} item={{ ...e, key: e.item }} />
          ))}
          {!packet.unblocks.length && <p className="quiet">Nothing else.</p>}
        </>
      )}
      <h4>Work in flight</h4>
      {(flight.sessions ?? []).map((s) => (
        <div key={s.id} className="dr hi">
          <Glyph name={glyphOf(item)} kind={item.kind} />
          <span className="cut">
            Live agent session
            <small>{[s.owner, s.workstation, s.pr && "open pull request"].filter(Boolean).join(" · ")}</small>
          </span>
        </div>
      ))}
      {!flight.sessions?.length && (
        <p className="quiet">
          {item.shipped_on ? "Shipped. No agent works on it now." : item.state === "building" ? "Linked work is in progress, no agent session." : "No agent works on it yet."}
        </p>
      )}
    </Shell>
  )
}

function ItemPanel({ roadmap, id, stamp, onClose }: { roadmap: string; id: string; stamp: string; onClose: () => void }) {
  const found = useFor<Packet>(stamp, () => roadmapApi.packet(roadmap, id))
  if (!found.value) return <Loading failed={found.failed} onClose={onClose} />
  return <ItemBody roadmap={roadmap} packet={found.value} onClose={onClose} />
}

function InitiativePanel({ roadmap, id, stamp, onClose }: { roadmap: string; id: string; stamp: string; onClose: () => void }) {
  const { asOf, started, open, pick } = useRoadmap()
  const found = useFor<InitiativePage>(stamp, () => roadmapApi.initiative(roadmap, id))
  if (!found.value) return <Loading failed={found.failed} onClose={onClose} />
  const { initiative: ini, items, sessions } = found.value
  const company = ini.company
  const checkpoints = items.filter((i) => i.kind === "checkpoint")
  const deliverables = items.filter((i) => i.kind === "deliverable")
  const words = new Map<string, number>()
  for (const s of ini.steps) words.set(s.word, (words.get(s.word) ?? 0) + 1)
  const owner = ini.owner
  return (
    <Shell
      up={
        company ? (
          <Pick value={`grp:${company.key}`} className="">
            ‹ {company.name}
          </Pick>
        ) : null
      }
      title={ini.name}
      onClose={onClose}
    >
      <p className="goal">{ini.goal}</p>
      <div className="vv">
        <VerdictCell verdict={ini.track} />
        <VerdictCell verdict={ini.target} />
      </div>
      <button type="button" className="btn" style={{ width: "100%", marginTop: 12 }} onClick={() => open(ini.key)}>
        Open {levelName(company)}
      </button>
      <h4>Facts</h4>
      <Fact name="Owner" onClick={owner ? () => pick(`who:${owner.id}`) : undefined}>
        {owner ? owner.name : missing("No owner")}
      </Fact>
      <Fact name="Measure">{ini.measure ? ini.measure.name : missing("No measure")}</Fact>
      {ini.measure && <Fact name="Start and target">{measureRange(ini.measure)}</Fact>}
      {ini.measure && ini.measure.value !== null && ini.measure.value_on && (
        <Fact name="Latest value">
          {amount(ini.measure.value, ini.measure.unit)}
          {ini.measure.value_source ? ` · ${ini.measure.value_source}` : ""} · {ago(ini.measure.value_on, asOf)}
        </Fact>
      )}
      {started && <Fact name="Agents now">{sessions.length}</Fact>}
      {words.size > 0 && (
        <Fact name="Step states">
          {[...words].map(([word, n]) => `${n} ${word.toLowerCase()}`).join(" · ")}
        </Fact>
      )}
      <Actions
        subject={{
          name: ini.name,
          kind: company ? `${SUB} of ${company.name}` : TOP,
          reference: `roadmap "${roadmap}", initiative "${ini.key}"`,
          role: company ? "Owner" : "Sponsor",
          owner: owner?.name ?? "",
          asOf: fmt(asOf, asOf),
          facts: [`Goal: ${ini.goal}.`, `${ini.track.word}: ${ini.track.fact}.`, `${ini.target.word}: ${ini.target.fact}.`],
          types: found.value.needs_types,
        }}
      />
      <h4>
        Checkpoints{" "}
        <span>{ini.counts.due ? `${ini.counts.due_in_use} of ${ini.counts.due} due in use` : `${checkpoints.length} to come`}</span>
      </h4>
      {checkpoints.map((i) => (
        <ItemLine key={i.key} item={i} />
      ))}
      {!checkpoints.length && <p className="quiet">None.</p>}
      <h4>Deliverables</h4>
      {deliverables.map((i) => (
        <ItemLine key={i.key} item={i} />
      ))}
      {!deliverables.length && <p className="quiet">None are linked.</p>}
    </Shell>
  )
}

function GroupPanel({ roadmap, group, onClose }: { roadmap: string; group: Group; onClose: () => void }) {
  const { asOf, view, pick } = useRoadmap()
  const runs =
    group.starts_on && group.ends_on
      ? `${monthName(group.starts_on)} ${group.starts_on.slice(0, 4)} to ${monthName(group.ends_on)} ${group.ends_on.slice(0, 4)}`
      : "No dates"
  return (
    <Shell
      up={
        <button type="button" onClick={() => view("init")}>
          ‹ Initiatives
        </button>
      }
      title={group.name}
      onClose={onClose}
    >
      <div className="vv">
        <VerdictCell verdict={group.track} />
        <VerdictCell verdict={group.target} />
      </div>
      <h4>Facts</h4>
      <Fact name="Sponsor" onClick={group.owner ? () => pick(`who:${group.owner!.id}`) : undefined}>
        {group.owner ? group.owner.name : missing("No sponsor")}
      </Fact>
      <Fact name="Runs">{runs}</Fact>
      {group.next && <Fact name="Next">{`${dated(group.next, asOf)} · ${group.next.title}`}</Fact>}
      <Actions
        subject={{
          name: group.name,
          kind: TOP,
          reference: `roadmap "${roadmap}", initiative "${group.key}"`,
          role: "Sponsor",
          owner: group.owner?.name ?? "",
          asOf: fmt(asOf, asOf),
          facts: [`${plural(group.initiatives.length, SUB)}.`, `${group.track.word}: ${group.track.fact}.`],
          types: group.owner ? [] : ["No owner"],
        }}
      />
      <h4>
        {SUB_TITLE}s <span>{group.initiatives.length}</span>
      </h4>
      {group.initiatives.map((i: Initiative) => (
        <Pick key={i.key} value={`ini:${i.key}`} className="dr hi">
          <Icon tone={verdictTone(i.track.word)} />
          <span className="cut">
            {i.name}
            <small>
              {i.track.word} · {i.track.fact}
            </small>
          </span>
          <span className="r">{i.owner?.name ?? "No owner"}</span>
        </Pick>
      ))}
    </Shell>
  )
}

function MilestoneBody({ roadmap, page, onClose }: { roadmap: string; page: MilestonePage; onClose: () => void }) {
  const { asOf, started, view } = useRoadmap()
  const m = page.milestone
  const titles = new Map(page.deliverables.map((d) => [d.key, d]))
  const chain = page.critical_path.map((k) => titles.get(k)).filter((d) => !!d)
  const left = m.days_left ?? 0
  return (
    <Shell
      up={
        <button type="button" onClick={() => view("ms")}>
          ‹ Milestones
        </button>
      }
      title={`${m.key} ${m.name}`}
      onClose={onClose}
    >
      {m.summary && <p className="goal">{m.summary}</p>}
      <div className="vv">
        <VerdictCell verdict={m.track} />
        <VerdictCell verdict={m.target} />
      </div>
      <h4>Facts</h4>
      {m.date && (
        <Fact name="Date">
          {fmt(m.date, asOf)}
          {m.proposed ? "?" : ""} · {left > 0 ? `${plural(left, "day")} left` : left === 0 ? "today" : "passed"}
        </Fact>
      )}
      {m.forecast && started && (
        <Fact name={m.date && m.forecast > m.date ? "Forecast" : "All shipped"}>
          <span className={m.date && m.forecast > m.date ? "c-red" : ""}>{fmt(m.forecast, asOf)}</span>
        </Fact>
      )}
      <Fact name="Deliverables in use">{started ? `${m.in_use} of ${m.deliverables}` : `${m.deliverables} to come`}</Fact>
      <Fact name="Briefs approved">
        {page.deliverables.filter((d) => d.brief === "approved").length} of {m.deliverables}
      </Fact>
      {m.decision && (
        <>
          <h4>Decision</h4>
          <Fact name="Owner">{m.decision.owner?.name ?? missing("No owner")}</Fact>
          <p className="quiet" style={{ color: "var(--ink)" }}>
            {m.decision.question}
          </p>
          <p className="quiet">{m.decision.result ?? "Not recorded yet."}</p>
        </>
      )}
      <Actions
        subject={{
          name: `${m.key} ${m.name}`,
          kind: "milestone",
          reference: `roadmap "${roadmap}", milestone "${m.key}"`,
          role: m.decision ? "Decision owner" : "",
          owner: m.decision?.owner?.name ?? "",
          asOf: fmt(asOf, asOf),
          facts: [
            m.date ? `Date ${fmt(m.date, asOf)}.` : "No single date.",
            `${m.in_use} of ${m.deliverables} deliverables in use.`,
            ...(m.decision && !m.decision.result ? [`Decision: ${m.decision.question}`] : []),
          ],
          types: page.needs_types,
          decision: m.decision?.question,
        }}
      />
      {chain.length > 0 && m.date && (
        <>
          <h4>Decides its date</h4>
          {chain.map((d) => (
            <ItemLine key={d!.key} item={d!} />
          ))}
        </>
      )}
      <h4>Deliverables</h4>
      {page.deliverables.map((d) => (
        <ItemLine key={d.key} item={d} />
      ))}
      {!page.deliverables.length && <p className="quiet">None are linked.</p>}
    </Shell>
  )
}

function MilestonePanel({ roadmap, id, stamp, onClose }: { roadmap: string; id: string; stamp: string; onClose: () => void }) {
  const found = useFor<MilestonePage>(stamp, () => roadmapApi.milestone(roadmap, id))
  if (!found.value) return <Loading failed={found.failed} onClose={onClose} />
  return <MilestoneBody roadmap={roadmap} page={found.value} onClose={onClose} />
}

/** Loaded unfiltered: a picked person or filter narrows the page's rows, never this panel's. */
function CompanyPanel({ roadmap, id, stamp, onClose }: { roadmap: string; id: string; stamp: string; onClose: () => void }) {
  const found = useFor(stamp, () => roadmapApi.overview(roadmap, ""))
  const group = found.value?.groups.find((g) => g.key === id)
  if (!group) return <Loading failed={found.failed || !!found.value} onClose={onClose} />
  return <GroupPanel roadmap={roadmap} group={group} onClose={onClose} />
}

function DayPanel({ roadmap, id, stamp, onClose }: { roadmap: string; id: string; stamp: string; onClose: () => void }) {
  const { asOf, view } = useRoadmap()
  // "DATE" or "FROM..TO", and after "|" the items of the mark that opened it.
  const [days, keys] = id.split("|")
  const [from, to = from] = days.split("..")
  const found = useFor(stamp, () => roadmapViewsApi.calendar(roadmap, from, to))
  if (!found.value) return <Loading failed={found.failed} onClose={onClose} />
  return (
    <Shell
      up={
        <button type="button" onClick={() => view("cal")}>
          ‹ Calendar
        </button>
      }
      title={from === to ? dayTitle(from, asOf) : `${fmt(from, asOf)} to ${fmt(to, asOf)}`}
      onClose={onClose}
    >
      <DayContent data={found.value} from={from} to={to} only={keys?.split(",")} />
    </Shell>
  )
}

function WhoPanel({ roadmap, id, stamp, onClose }: { roadmap: string; id: string; stamp: string; onClose: () => void }) {
  const { view } = useRoadmap()
  const found = useFor(stamp, () => roadmapViewsApi.person(roadmap, id))
  if (!found.value) return <Loading failed={found.failed} onClose={onClose} />
  return (
    <Shell
      up={
        <button type="button" onClick={() => view("team")}>
          ‹ Team and fleets
        </button>
      }
      title={found.value.person.name}
      onClose={onClose}
    >
      <PersonContent roadmap={roadmap} data={found.value} onOpen={() => view("team", { who: id })} />
    </Shell>
  )
}

/** `value` is "kind:key": item, ini, grp, ms, day or who. */
export function Panel({ roadmap, value, onClose }: { roadmap: string; value: string; onClose: () => void }) {
  useEffect(() => {
    const escape = (e: KeyboardEvent) => e.key === "Escape" && onClose()
    document.addEventListener("keydown", escape)
    return () => document.removeEventListener("keydown", escape)
  }, [onClose])
  const at = value.indexOf(":")
  const kind = value.slice(0, at)
  const id = value.slice(at + 1)
  const stamp = `${roadmap}|${value}`
  const props = { roadmap, id, stamp, onClose }
  if (kind === "item") return <ItemPanel key={stamp} {...props} />
  if (kind === "ini") return <InitiativePanel key={stamp} {...props} />
  if (kind === "ms") return <MilestonePanel key={stamp} {...props} />
  if (kind === "grp") return <CompanyPanel key={stamp} {...props} />
  if (kind === "day") return <DayPanel key={stamp} {...props} />
  if (kind === "who") return <WhoPanel key={stamp} {...props} />
  return <Loading failed onClose={onClose} />
}
