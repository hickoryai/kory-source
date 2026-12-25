// The Graph: deliverables as boxes in columns by milestone, a line for "needs the result of".

import { useCallback, useState } from "react"

import { roadmapViewsApi, type GraphData } from "@/lib/api/roadmap-views"

import { BOX_HEIGHT, EDGE, layout, lines } from "./roadmap-graph-layout"
import { fmt, glyphOf, plural, useRoadmap, wordTone } from "./roadmap-model"
import { Glyph, Pick } from "./roadmap-parts"
import { useStamped } from "./roadmap-views-model"

function useInner() {
  const [width, setWidth] = useState(1000)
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

function Drawing({ data, chosen, path, inner }: { data: GraphData; chosen: string; path: string[]; inner: number }) {
  const { asOf, started } = useRoadmap()
  const [lit, setLit] = useState("")
  const made = layout(data, chosen, path, inner)
  const drawn = lines(data, made, path)
  const byKey = new Map(data.nodes.map((n) => [n.key, n]))
  const near = new Set([lit, ...drawn.filter((l) => l.from === lit || l.to === lit).flatMap((l) => [l.from, l.to])])
  const own = [...made.places.keys()]
    .map((k) => byKey.get(k)!)
    .filter((n) => n.kind === "deliverable" && !n.outside && (!chosen || n.milestone === chosen)).length
  const total = data.nodes.filter((n) => n.kind === "deliverable" && !n.outside).length
  const hidden = drawn.filter((l) => l.far).length
  return (
    <>
      <p className="shows">
        Shows {own} of {total} deliverables
        {made.places.size > own ? ` and ${plural(made.places.size - own, "more item")} they need` : ""}
        {chosen ? `. Leaves out ${total - own}` : ""}
      </p>
      <div className="gbx">
        <div className={`gb ${lit ? "hov" : ""}`} style={{ height: made.height, width: made.width }}>
          <svg className="eg" width={made.width} height={made.height} aria-hidden="true">
            <defs>
              <marker id="rd-ah" viewBox="0 0 8 8" refX="6" refY="4" markerWidth="6" markerHeight="6" orient="auto">
                <path d="M0 0L8 4L0 8z" fill="var(--mute)" />
              </marker>
              <marker id="rd-ah2" markerUnits="userSpaceOnUse" viewBox="0 0 8 8" refX="6" refY="4" markerWidth="9" markerHeight="9" orient="auto">
                <path d="M0 0L8 4L0 8z" fill="var(--ink)" />
              </marker>
            </defs>
            {[...drawn]
              .sort((a, b) => Number(a.deciding) - Number(b.deciding))
              .map((l) => (
                <path
                  key={`${l.from}>${l.to}`}
                  className={["e", l.deciding && "cp", l.far && "far", (l.from === lit || l.to === lit) && "lit"].filter(Boolean).join(" ")}
                  d={l.d}
                  markerEnd={`url(#${l.deciding ? "rd-ah2" : "rd-ah"})`}
                />
              ))}
          </svg>
          {made.columns.map((column, ci) => {
            const style = { left: EDGE + ci * made.step, top: 4, width: made.box }
            const m = column.milestone
            if (!m)
              return (
                <div key={column.key} className="gh plain" style={style}>
                  <span>
                    {column.head}
                    <small>{column.note}</small>
                  </span>
                </div>
              )
            return (
              <Pick key={column.key} value={`ms:${m.key}`} className="gh" style={style}>
                <Glyph name={m.deliverables && m.in_use === m.deliverables ? "msdone" : "ms"} kind="milestone" />
                <span>
                  {m.key} {m.name}
                  <small>
                    {m.date ? `${fmt(m.date, asOf)} · ` : ""}
                    {started ? `${m.in_use} of ${m.deliverables} in use` : `${m.deliverables} to come`}
                  </small>
                </span>
              </Pick>
            )
          })}
          {[...made.places].map(([key, place]) => {
            const node = byKey.get(key)!
            return (
              <div
                key={key}
                onMouseEnter={() => setLit(key)}
                onMouseLeave={() => setLit("")}
                onFocus={() => setLit(key)}
                onBlur={() => setLit("")}
              >
                <Pick
                  value={`item:${key}`}
                  className={["bx", path.includes(key) && "cp", lit && near.has(key) && "lit"].filter(Boolean).join(" ")}
                  title={`${node.title} · ${fmt(node.date, asOf)}${node.proposed ? "?" : ""} · ${node.word}`}
                  style={{ left: place.x, top: place.y, width: made.box, height: BOX_HEIGHT }}
                >
                  <Glyph name={glyphOf(node)} kind={node.kind} />
                  <span>
                    <span className="bt">{node.title}</span>
                    <small>
                      <span className={`c-${wordTone(node.word)}`}>{node.word}</span>
                      {started ? ` · ${node.owner?.name ?? "no owner"}` : ""}
                      {node.agents ? ` · ${plural(node.agents, "agent")}` : ""}
                    </small>
                  </span>
                </Pick>
              </div>
            )
          })}
          <svg className="eg top" width={made.width} height={made.height} aria-hidden="true">
            {drawn
              .filter((l) => lit && (l.from === lit || l.to === lit) && l.result)
              .map((l) => {
                // The result is named at the other end of the line.
                const at = made.places.get(l.from === lit ? l.to : l.from)!
                return (
                  <text key={`${l.from}>${l.to}`} className="el" x={at.x + made.box / 2} y={at.y - 3} textAnchor="middle">
                    {l.result}
                  </text>
                )
              })}
          </svg>
        </div>
      </div>
      <div className="ft">
        {(["todo", "briefed", "building", "shipped", "use", "met", "late"] as const).map((name, i) => (
          <span key={name}>
            <Glyph name={name} kind="deliverable" />
            {["To come", "Briefed", "Building", "Shipped, not used yet", "In use", "Met", "Late"][i]}
          </span>
        ))}
        <span>
          <svg width="18" height="8" aria-hidden="true">
            <path d="M0 4H18" stroke="var(--ink)" strokeWidth="2" />
          </svg>
          Decides the date
        </span>
        <span className="long">
          A line means "needs the result of". Point at a box to read it.
          {hidden ? ` ${plural(hidden, "line")} that would run behind other boxes show${hidden === 1 ? "s" : ""} only then.` : ""}
        </span>
      </div>
    </>
  )
}

/** `all` with any box and line that only the chosen milestone's answer carries. */
function withPath(all: GraphData, one: GraphData | null): GraphData {
  if (!one) return all
  const nodes = new Set(all.nodes.map((n) => n.key))
  const edges = new Set(all.edges.map((e) => `${e.from}>${e.to}`))
  return {
    ...all,
    nodes: [...all.nodes, ...one.nodes.filter((n) => !nodes.has(n.key))],
    edges: [...all.edges, ...one.edges.filter((e) => !edges.has(`${e.from}>${e.to}`))],
  }
}

export function GraphView({ roadmap, chosen, onChoose }: { roadmap: string; chosen: string; onChoose: (milestone: string) => void }) {
  const { asOf, started } = useRoadmap()
  const [inner, ref] = useInner()
  // Every box comes from the unfiltered graph; a chosen milestone adds its own deciding path.
  const all = useStamped(`graph|${roadmap}`, () => roadmapViewsApi.graph(roadmap, ""))
  const known = !chosen || !all.value || all.value.milestones.some((m) => m.key === chosen)
  const picked = known ? chosen : ""
  const one = useStamped(`graph|${roadmap}|${picked}`, () =>
    picked ? roadmapViewsApi.graph(roadmap, picked) : Promise.resolve(null),
  )
  // A chosen milestone's path can reach past what the unfiltered graph draws.
  const data = all.value && withPath(all.value, one.value)
  if (all.failed || one.failed) return <p className="quiet">The graph could not be loaded.</p>
  if (!data) return <p className="quiet">Loading…</p>
  const total = data.nodes.filter((n) => n.kind === "deliverable" && !n.outside).length
  if (!total)
    return (
      <div className="emp">
        <h2>No deliverable yet</h2>
        <p>The graph shows each deliverable and what it needs, once the roadmap has some.</p>
      </div>
    )
  const path = picked ? (one.value?.critical_path ?? []) : data.critical_path
  // A chosen milestone's path arrives with its own request.
  const waiting = !!picked && !one.value
  const today = data.as_of
  const byKey = new Map(data.nodes.map((n) => [n.key, n]))
  // With no choice, the path is the next milestone's: the one its last box belongs to.
  const decides = picked || byKey.get(path[path.length - 1])?.milestone
  const focus =
    data.milestones.find((m) => m.key === decides) ?? data.milestones.find((m) => m.date && m.date >= today)
  return (
    <>
      <div className="ctop">
        <span className="tabs wrap" role="group" aria-label="Milestone">
          <button type="button" aria-pressed={!picked} onClick={() => onChoose("")}>
            All {total}
          </button>
          {data.milestones.map((m) => (
            <button key={m.key} type="button" aria-pressed={picked === m.key} onClick={() => onChoose(m.key)}>
              {m.key} {m.name}
            </button>
          ))}
        </span>
      </div>
      <div className="card" ref={ref}>
        <div className="h decides">
          <b>What decides {focus ? focus.key : "the next date"}</b>
          <span>
            {path.map((key, i) => {
              const node = byKey.get(key)
              if (!node) return null
              return (
                <span key={key}>
                  {i > 0 && " → "}
                  <Pick value={`item:${key}`} className="c-ink">
                    {node.title}
                  </Pick>{" "}
                  <span className={`c-${wordTone(node.word)}`}>
                    ({node.word.toLowerCase()}
                    {node.late_days ? ` ${plural(node.late_days, "day")}` : ""})
                  </span>
                </span>
              )
            })}
            {waiting && "Loading…"}
            {!waiting &&
              !path.length &&
              (!focus
                ? "No milestone is coming."
                : focus.deliverables
                  ? "Every deliverable is shipped. Nothing is holding this milestone."
                  : "No deliverable is linked to this milestone.")}
            {path.length > 0 && started && focus?.date && focus.forecast
              ? `. Forecast ${fmt(focus.forecast, asOf)}, ${
                  focus.forecast > focus.date ? `after ${fmt(focus.date, asOf)}` : "on or before its date"
                }.`
              : ""}
          </span>
        </div>
        <Drawing data={data} chosen={picked} path={path} inner={Math.max(320, inner - 32)} />
      </div>
    </>
  )
}
