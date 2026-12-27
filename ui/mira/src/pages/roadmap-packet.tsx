// The work packet: everything that must be true before agents build one item,
// and after. It only reads; changes are made in chat by agent tools.

import type { ReactNode } from "react"

import { roadmapApi, type Item, type Packet, type Proof as ProofData, type PullRequest, type Ticket } from "@/lib/api/roadmap"
import { useAsync } from "@/lib/hooks"

import { Actions } from "./roadmap-actions"
import { itemSubject } from "./roadmap-chat"
import { BRIEF_WORDS, dated, fmt, levelText, plural, useRoadmap, type Tone } from "./roadmap-model"
import { Glyph, Icon, Lifeline, Pick, VerdictCell } from "./roadmap-parts"
import { UseReport } from "./roadmap-report"

const FILLED_BY = [
  "The owner. Agents draft the questions.",
  "Agents draft. The owner approves.",
  "The owner",
  "Agents search first. The leader approves a new system.",
  "The owner. Mostly automatic.",
  "Agents. Read from Kory Code.",
  "A named staff member",
  "Automatic, from usage",
]
const SHORT = ["Conversations", "Requirements", "Conditions of done", "Builds on", "Agent setup", "Steps", "User test", "Rollout, proof"]
const STATUS: Record<string, [Tone, string]> = {
  ready: ["ok", "Ready"],
  waiting: ["amb", "Waiting"],
  missing: ["mut", "Missing"],
}

type Content = Record<string, unknown>
const text = (value: unknown) => (typeof value === "string" ? value : "")
const list = <T,>(value: unknown) => (Array.isArray(value) ? (value as T[]) : [])

function PartStatus({ status }: { status: string }) {
  const [tone, word] = STATUS[status] ?? STATUS.missing
  return (
    <span className={`ps c-${tone}`}>
      <Icon tone={tone} />
      {word}
    </span>
  )
}

function Line({ name, children }: { name: string; children: ReactNode }) {
  return (
    <div className="br">
      <span>{name}</span>
      <span>{children}</span>
    </div>
  )
}

const Quiet = ({ children }: { children: ReactNode }) => <p className="quiet">{children}</p>

function Conversations({ content }: { content: Content }) {
  const { asOf } = useRoadmap()
  const rows = list<Record<string, string | null>>(content.conversations)
  if (!rows.length) return <Quiet>No conversation is planned yet.</Quiet>
  return (
    <>
      {rows.map((c, i) => (
        <div key={i} className="cv">
          <div className="l1">
            <b>{[c.who, c.role].filter(Boolean).join(", ")}</b>
            <span className={c.held_on && c.held_on <= asOf ? "c-ok" : "c-mut"}>
              {c.held_on && c.held_on <= asOf
                ? `Held on ${fmt(c.held_on, asOf)}`
                : `To hold${c.planned_on ? `, planned ${fmt(c.planned_on, asOf)}` : ""}`}
            </span>
          </div>
          <p>{c.topic}</p>
          <p className={c.answer ? "an1" : "an1 c-mut"}>{c.answer || "No answer yet."}</p>
        </div>
      ))}
    </>
  )
}

function Requirements({ content, exit }: { content: Content; exit: string }) {
  const { asOf } = useRoadmap()
  const requirements = list<string>(content.requirements)
  const questions = list<{ question: string; who: string; answer: string }>(content.questions)
  const approved = text(content.approved_at)
  return (
    <>
      {requirements.map((r, i) => (
        <div key={i} className="ck">
          <Icon tone={approved ? "ok" : "amb"} />
          <span>{r}</span>
        </div>
      ))}
      {!requirements.length && <Quiet>{exit ? `From the plan: ${exit}` : "No requirements yet."}</Quiet>}
      {questions.map((q, i) => (
        <div key={i} className="ck">
          <Icon tone={q.answer ? "ok" : "mut"} />
          <span>
            <b>{q.answer ? "Answered" : "Open question"}:</b> {q.question}{" "}
            <em>{q.answer || (q.who ? `${q.who} must answer.` : "")}</em>
          </span>
        </div>
      ))}
      {requirements.length > 0 && (
        <Quiet>{approved ? `Approved on ${fmt(approved, asOf)}.` : "The owner has not approved them."}</Quiet>
      )}
    </>
  )
}

function Conditions({ content }: { content: Content }) {
  const { asOf } = useRoadmap()
  const status = (text(content.status) || "none") as Item["brief"]
  const approver = content.approved_by as { name: string } | null
  const rows = [
    ["Result", text(content.result)],
    ["Journey", text(content.journey)],
    [
      "Proof check",
      [
        text(content.proof_check),
        levelText({ level: text(content.proof_level), brands_needed: content.proof_brands as number | null, uses_needed: content.proof_uses as number | null }),
      ]
        .filter(Boolean)
        .join(" "),
    ],
    ["Outcome check", text(content.outcome_check)],
  ].filter(([, value]) => value)
  return (
    <>
      {rows.map(([name, value]) => (
        <Line key={name} name={name}>
          {value}
        </Line>
      ))}
      <Line name="Approval">
        {status === "approved" ? (
          `${approver?.name ?? "Someone"} approved it on ${fmt(text(content.approved_on), asOf)}.`
        ) : (
          <span className={status === "none" ? "c-mut" : "c-amb"}>{BRIEF_WORDS[status]}</span>
        )}
      </Line>
      {text(content.note) && <Line name="Sent back">{text(content.note)}</Line>}
    </>
  )
}

function BuildsOn({ content }: { content: Content }) {
  const { asOf } = useRoadmap()
  const look = text(content.look)
  const proposes = text(content.proposes)
  const approver = content.system_approved_by as { name: string } | null
  return (
    <>
      <Line name="Existing systems">{text(content.builds_on) || <span className="c-mut">Not listed yet</span>}</Line>
      <Line name="Where it lives">{text(content.lives_at) || <span className="c-mut">Not set yet</span>}</Line>
      <Line name="Look">
        {/^https?:\/\//.test(look) ? (
          <a className="lk" href={look} target="_blank" rel="noreferrer">
            {look}
          </a>
        ) : (
          look || <span className="c-mut">No mock yet</span>
        )}
      </Line>
      <Line name="New system proposed">
        {!proposes ? (
          "None"
        ) : approver ? (
          `${approver.name} approved ${proposes} on ${fmt(text(content.system_approved_on), asOf)}.`
        ) : (
          <span className="c-amb">{proposes}. The leader must approve.</span>
        )}
      </Line>
    </>
  )
}

const SETUP: [string, string][] = [
  ["repository", "Repository"],
  ["boxes", "Boxes"],
  ["ticket", "Ticket"],
  ["decisions", "Decisions cited"],
  ["skills", "Skills"],
  ["data_access", "Data access"],
]

function Setup({ content }: { content: Content }) {
  return (
    <>
      {SETUP.map(([key, label]) => {
        const value = text(content[key])
        return (
          <div key={key} className="su">
            <span>{label}</span>
            <span className={value ? "" : "c-mut"}>{value || "Not set yet"}</span>
            <span className={value ? "c-ok" : "c-amb"}>{value ? <Icon tone="ok" /> : "missing"}</span>
          </div>
        )
      })}
    </>
  )
}

const PULL: Record<PullRequest["state"], string> = {
  open: "Open",
  merged: "Merged, not released",
  deployed: "Released",
  closed: "Closed",
}

function PullName({ pull }: { pull: PullRequest }) {
  const name = `${pull.repo} #${pull.number}`
  return pull.url.startsWith("https://") ? (
    <a href={pull.url} target="_blank" rel="noreferrer">
      {name}
    </a>
  ) : (
    <>{name}</>
  )
}

function Steps({ content }: { content: Content }) {
  const tickets = list<Ticket>(content.tickets)
  const sessions = list<{ id: string; owner: string; workstation: string; pr: string }>(content.sessions)
  const counts = content.counts as { done: number; open: number } | undefined
  const others = list<PullRequest>(content.pull_requests)
  if (!tickets.length && !others.length && !sessions.length)
    return <Quiet>No ticket, pull request or agent session is linked yet.</Quiet>
  return (
    <>
      {counts && tickets.length > 0 && (
        <div className="sp1 hd">
          <i />
          <span>
            Tickets: {counts.done} done · {counts.open} open
          </span>
          <span />
          <span />
        </div>
      )}
      {tickets.map((t, i) => (
        <div key={t.ticket} className="sp1">
          <i>{i + 1}</i>
          <span>
            {t.title}
            <small>
              {t.ticket}
              {typeof t.inherited_from === "string" &&
                ` · Inherited from ${t.inherited_from || "a parent ticket"}`}
              {t.added_later && <span className="c-amb"> · Added later</span>}
            </small>
            {t.pull_requests?.map((pull) => (
              <small key={`${pull.repo}#${pull.number}`}>
                <PullName pull={pull} /> · {PULL[pull.state]}
              </small>
            ))}
          </span>
          <span>{t.status}</span>
          <span />
        </div>
      ))}
      {others.map((pull) => (
        <div key={`${pull.repo}#${pull.number}`} className="sp1">
          <i />
          <span>
            Pull request
            <small>
              <PullName pull={pull} />
            </small>
          </span>
          <span>{PULL[pull.state]}</span>
          <span />
        </div>
      ))}
      {sessions.map((s) => (
        <div key={s.id} className="sp1">
          <i />
          <span>
            Live agent session
            <small>{[s.owner, s.workstation].filter(Boolean).join(" · ")}</small>
          </span>
          <span className="c-blu">Building</span>
          <span>{s.pr ? "Open" : ""}</span>
        </div>
      ))}
    </>
  )
}

function UserTest({ content, shipped }: { content: Content; shipped: boolean }) {
  const { asOf, people } = useRoadmap()
  const name = (id: string) => people.find((p) => p.id === id)?.name ?? id
  const script = list<string>(content.script)
  const tests = list<{ on: string; tester: string; recorded_by: string; result: string; note: string }>(content.tests)
  const last = tests[tests.length - 1]
  return (
    <>
      <Line name="Tester">{text(content.tester) ? name(text(content.tester)) : <span className="c-mut">Not named yet</span>}</Line>
      <Line name="Where">{text(content.where) || <span className="c-mut">Not set yet</span>}</Line>
      {script.length > 0 && (
        <Line name="Script">
          <ol>
            {script.map((s, i) => (
              <li key={i}>{s}</li>
            ))}
          </ol>
        </Line>
      )}
      <Line name="Result">
        {last ? (
          <span className={last.result === "pass" ? "c-ok" : "c-red"}>
            {last.result === "pass" ? "Passed" : "Failed"} on {fmt(last.on, asOf)}
            {last.note ? `: ${last.note}` : ""}
            {last.recorded_by ? ` · recorded by ${name(last.recorded_by)}` : ""}
          </span>
        ) : (
          <span className={shipped ? "c-amb" : "c-mut"}>Not run. {shipped ? "It can run now." : "It waits for the release."}</span>
        )}
      </Line>
    </>
  )
}

function Rollout({ roadmap, content, item }: { roadmap: string; content: Content; item: Item }) {
  const { asOf } = useRoadmap()
  const proof = content as Partial<ProofData>
  const records = proof.records ?? []
  const used = proof.brands_used ?? []
  const total = proof.brands_total ?? 0
  const level = levelText(proof)
  const lines = (shown: typeof records) =>
    shown.map((r, i) => (
      <span key={i} style={{ display: "block" }}>
        {fmt(r.on, asOf)}: {r.used_by || "seen"} ({r.met ? "level passed" : "below the level"})
      </span>
    ))
  return (
    <>
      <Line name="Level to pass">
        {level || <span className="c-mut">Not defined yet</span>}
        {!proof.brands_needed && <span className="c-mut"> No numbers are set, so no weekly record counts.</span>}
      </Line>
      <Line name="Brands using it">
        {used.length || total ? (
          <>
            {total ? `${used.length} of ${total}` : used.length}
            {total > 0 && (
              <span className="pips" style={{ gridTemplateColumns: `repeat(${Math.min(total, 24)},1fr)` }}>
                {Array.from({ length: total }, (_, i) => (
                  <i key={i} className={i < used.length ? "y" : ""} />
                ))}
              </span>
            )}
            {used.length > 0 && <span className="c-mut">{total ? "" : ": "}{used.join(", ")}</span>}
          </>
        ) : (
          "None yet"
        )}
      </Line>
      <Line name="Usage">
        {proof.week && proof.brands_needed && proof.uses_needed ? (
          <>
            Week of {fmt(proof.week, asOf)}: {plural(proof.brands_passed ?? 0, "brand")} reached {plural(proof.uses_needed, "use")}.{" "}
            {proof.brands_needed} needed.
            {/* An earlier passing record can still hold the item In use. */}
            {(proof.brands_passed ?? 0) < proof.brands_needed && lines(records.filter((r) => r.met))}
          </>
        ) : records.length ? (
          lines(records)
        ) : proof.week ? (
          `Used in the week of ${fmt(proof.week, asOf)}`
        ) : (
          "No usage yet"
        )}
      </Line>
      <Line name="Last seen">
        {!item.shipped_on ? "Not shipped" : item.last_proof ? fmt(item.last_proof, asOf) : used.length ? (proof.brands_needed ? "Seen, below the level" : "Seen, no level set") : "Never"}
      </Line>
      <UseReport roadmap={roadmap} item={item.key} brands={proof.brands ?? []} asOf={asOf} />
    </>
  )
}

const BODIES = [
  (c: Content) => <Conversations content={c} />,
  (c: Content, item: Item) => <Requirements content={c} exit={item.exit} />,
  (c: Content) => <Conditions content={c} />,
  (c: Content) => <BuildsOn content={c} />,
  (c: Content) => <Setup content={c} />,
  (c: Content) => <Steps content={c} />,
  (c: Content, item: Item) => <UserTest content={c} shipped={!!item.shipped_on} />,
  (c: Content, item: Item, roadmap: string) => <Rollout roadmap={roadmap} content={c} item={item} />,
]

function jump(number: number) {
  document.getElementById(`wp${number}`)?.scrollIntoView({ behavior: "smooth", block: "start" })
}

function Body({ roadmap, packet, back, onBack }: { roadmap: string; packet: Packet; back: string; onBack: () => void }) {
  const { asOf, started, open, people } = useRoadmap()
  const item = packet.item
  // The next action names a person by their roadmap id.
  const by = people.find((p) => p.id === item.next.by)?.name ?? item.next.by
  const missing = packet.parts.slice(0, 5).filter((p) => p.status !== "ready")
  const ready = 5 - missing.length
  const moved = item.date !== item.plan_date
  const stage = (from: number, to: number) => (
    <div>
      {packet.parts.slice(from, to).map((p) => (
        <button key={p.number} type="button" title={`${p.name}: ${(STATUS[p.status] ?? STATUS.missing)[1]}`} onClick={() => jump(p.number)}>
          <span>{p.number}</span>
          <b>{SHORT[p.number - 1]}</b>
          <PartStatus status={p.status} />
        </button>
      ))}
    </div>
  )
  return (
    <div className="wpk">
      <div className="crumb">
        <button type="button" onClick={onBack}>
          ‹ {back}
        </button>
        <span>/</span>
        <button type="button" onClick={() => open(item.initiative.key)}>
          {item.initiative.name}
        </button>
      </div>
      <div className="ip">
        <div>
          <h2>{item.title}</h2>
          <p>{item.exit}</p>
        </div>
        <span className="kd">{item.kind === "deliverable" ? `Deliverable${item.milestone ? ` · ${item.milestone}` : ""}` : "Checkpoint"}</span>
      </div>
      <div className="card">
        <div className="f5">
          <div>
            <em>Next</em>
            <span className={`nxt c-${item.next.tone === "muted" ? "mut" : item.next.tone === "amber" ? "amb" : item.next.tone}`}>{item.next.text}</span>
            <small>{by}</small>
          </div>
          <div>
            <em>Owner</em>
            <span className={item.owner ? "" : "c-amb"}>{item.owner?.name ?? "No owner"}</span>
          </div>
          <div>
            <em>Date</em>
            <span className="big1">{dated(item, asOf)}</span>
            <small>
              {item.late_days ? (
                <span className="c-red">{plural(item.late_days, "day")} late</span>
              ) : moved ? (
                `was ${fmt(item.plan_date, asOf)}`
              ) : item.proposed ? (
                "proposed"
              ) : (
                "agreed"
              )}
            </small>
          </div>
          <div>
            <em>Track</em>
            <VerdictCell verdict={packet.verdicts.track} />
          </div>
          <div>
            <em>Target</em>
            <VerdictCell verdict={packet.verdicts.target} />
          </div>
        </div>
        <Lifeline item={item} started={started} />
      </div>
      <div className="card">
        <div className="rl">
          <b>Ready for agents: {ready} of 5 parts</b>
          <span>
            {missing.length ? (
              `Missing: ${missing.map((p) => p.name.toLowerCase()).join(", ")}.`
            ) : (
              <span className="c-ok">All five parts are Ready.</span>
            )}
          </span>
        </div>
        <div className="st8">
          <div>
            <small>Before agents build</small>
            {stage(0, 5)}
          </div>
          <div>
            <small>While they build, and after</small>
            {stage(5, 8)}
          </div>
        </div>
        <p className="quiet" style={{ padding: "8px 16px" }}>
          Rule: an item enters Building only when parts 1 to 5 are Ready. In use counts only after the user test passes.
        </p>
        <div className="wa">
          <Actions subject={itemSubject(roadmap, packet, asOf)} />
        </div>
      </div>
      <div className="pg">
        {packet.parts.map((p, i) => (
          <section key={p.number} className="card pt1" id={`wp${p.number}`} aria-label={p.name}>
            <div className="h">
              <i className="no">{p.number}</i>
              <b>{p.name}</b>
              <PartStatus status={p.status} />
            </div>
            <p className="by">Filled by: {FILLED_BY[i]}</p>
            <div className="in">{BODIES[i](p.content, item, roadmap)}</div>
          </section>
        ))}
      </div>
      {(packet.needs.length > 0 || packet.unblocks.length > 0) && (
        <div className="card">
          <div className="h">
            <b>Needs and unblocks</b>
          </div>
          <div className="in">
            {[...packet.needs.map((e) => ["Needs", e] as const), ...packet.unblocks.map((e) => ["Needed by", e] as const)].map(([label, e]) => (
              <Pick key={`${label}${e.item}`} value={`item:${e.item}`} className="dr hi">
                <Glyph name={e.word === "Late" ? "late" : "any"} kind={e.kind} />
                <span className="cut">
                  {e.title}
                  <small>
                    {label}
                    {e.result ? ` · ${e.result}` : ""}
                  </small>
                </span>
                <span className="r">{e.word}</span>
              </Pick>
            ))}
          </div>
        </div>
      )}
      <div className="card">
        <div className="h">
          <b>History</b>
        </div>
        <div className="in">
          {packet.history.map((h, i) => (
            <div key={i} className="br">
              <span>{fmt(h.at.slice(0, 10), asOf)}</span>
              <span>
                {h.action}: {h.person?.name ?? "Unknown"}, through an {h.via}
                {h.reason ? `. ${h.reason}` : ""}
                {h.decision ? ` (${h.decision})` : ""}
              </span>
            </div>
          ))}
          {!packet.history.length && <Quiet>No changes yet.</Quiet>}
        </div>
      </div>
    </div>
  )
}

export function PacketPage({ roadmap, item, back, onBack }: { roadmap: string; item: string; back: string; onBack: () => void }) {
  const stamp = `${roadmap}|${item}`
  const found = useAsync(() => roadmapApi.packet(roadmap, item).then((packet) => ({ stamp, packet })), [stamp])
  if (found.data?.stamp === stamp)
    return <Body roadmap={roadmap} packet={found.data.packet} back={back} onBack={onBack} />
  return (
    <div className="wpk">
      <div className="crumb">
        <button type="button" onClick={onBack}>
          ‹ {back}
        </button>
      </div>
      <p className="quiet">{found.error ? "This work packet could not be loaded." : "Loading…"}</p>
    </div>
  )
}
