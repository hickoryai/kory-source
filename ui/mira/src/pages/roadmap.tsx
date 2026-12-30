// The Roadmap: one tab per loaded roadmap, its views, and a side panel.
// Everything it shows is in the address, so a reload or a link opens the same thing.

import { useCallback, useMemo } from "react"
import { useSearchParams } from "react-router"

import { roadmapApi, type FilterName, type InitiativeList, type Overview, type SinceChoice } from "@/lib/api/roadmap"
import { useAsync, useDocumentTitle } from "@/lib/hooks"

import { CalendarView } from "./roadmap-calendar"
import { GraphView } from "./roadmap-graph"
import { InitiativePageView, InitiativesView } from "./roadmap-initiative"
import { MilestonesView } from "./roadmap-milestones"
import { fmt, RoadmapContext, VIEWS, type RoadmapActions, type ViewName } from "./roadmap-model"
import { OverviewView } from "./roadmap-overview"
import { PacketPage } from "./roadmap-packet"
import { Panel } from "./roadmap-panel"
import type { SortName } from "./roadmap-parts"
import { PersonSection, TeamView } from "./roadmap-team"
import { SCALES } from "./roadmap-views-model"
import { RoadmapZoomView } from "./roadmap-zoom"

import "./roadmap.css"
import "./roadmap-views.css"
import "./roadmap-packet.css"

const FILTERS: FilterName[] = ["all", "needs", "behind", "below", "no_owner"]
const SORTS: SortName[] = ["plan", "track", "target", "next", "owner"]

function Message({ title, text }: { title: string; text?: string }) {
  return (
    <div className="emp">
      <h2>{title}</h2>
      {text && <p>{text}</p>}
    </div>
  )
}

export function RoadmapPage() {
  useDocumentTitle("Roadmap")
  const [params, setParams] = useSearchParams()
  const set = useCallback(
    // Opening another view, page or roadmap is a step Back returns from; the rest replaces.
    (patch: Record<string, string | null>, push = false) =>
      setParams(
        (prev) => {
          const next = new URLSearchParams(prev)
          for (const [k, v] of Object.entries(patch)) {
            if (v) next.set(k, v)
            else next.delete(k)
          }
          return next
        },
        { replace: !push },
      ),
    [setParams],
  )

  const list = useAsync(() => roadmapApi.list(), [])
  const asked = params.get("roadmap") ?? ""
  const roadmaps = list.data ?? []
  const key = roadmaps.some((r) => r.key === asked) ? asked : (roadmaps[0]?.key ?? "")
  const view = (VIEWS.find(([v]) => v === params.get("view"))?.[0] ?? "over") as ViewName
  const open = view === "init" ? (params.get("open") ?? "") : ""
  const picked = params.get("pick") ?? ""
  const person = params.get("person") ?? ""
  const since: SinceChoice = params.get("since") === "friday" ? "friday" : "yesterday"
  const filter = FILTERS.find((f) => f === params.get("filter")) ?? "all"
  const sort = SORTS.find((s) => s === params.get("sort")) ?? "plan"
  const packet = params.get("packet") ?? ""
  const milestone = params.get("ms") ?? ""

  const scale = SCALES.find(([s]) => s === params.get("cal"))?.[0] ?? "month"
  // Bounded, so a hand-typed address cannot ask for a date that does not exist.
  const off = Math.max(-500, Math.min(500, Math.trunc(Number(params.get("off"))) || 0))
  const graphed = params.get("gf") ?? ""
  const who = view === "team" ? (params.get("who") ?? "") : ""
  const needsList = view === "init" && !open
  const stamp = `${key}|${person}`
  // The overview also carries what every view's header and panel need.
  const overview = useAsync<{ stamp: string; over: Overview } | null>(
    () => (key ? roadmapApi.overview(key, view === "over" ? person : "").then((over) => ({ stamp: view === "over" ? stamp : `${key}|`, over })) : Promise.resolve(null)),
    [key, view === "over" ? person : ""],
  )
  const listStamp = `${key}|${filter}|${person}`
  const initiatives = useAsync<{ stamp: string; list: InitiativeList } | null>(
    () =>
      key && needsList
        ? roadmapApi.initiatives(key, filter, person).then((found) => ({ stamp: listStamp, list: found }))
        : Promise.resolve(null),
    [listStamp, needsList],
  )
  const milestones = useAsync(
    () => (key && view === "ms" ? roadmapApi.milestones(key) : Promise.resolve(null)),
    [key, view === "ms"],
  )
  const shownMilestones = milestones.data?.roadmap.key === key ? milestones.data : null
  const over = overview.data?.over.roadmap.key === key ? overview.data.over : null
  const shownOver = over && (view !== "over" || overview.data!.stamp === stamp) ? over : null
  const shownList = initiatives.data?.list.roadmap.key === key && initiatives.data.stamp === listStamp ? initiatives.data.list : null

  const parents = useMemo(
    () => new Set((over?.groups ?? []).filter((g) => g.initiatives.some((i) => i.key !== g.key)).map((g) => g.key)),
    [over],
  )

  const close = useCallback(() => set({ pick: null }), [set])
  const actions = useMemo<RoadmapActions>(
    () => ({
      asOf: over?.as_of ?? "",
      started: over?.started ?? false,
      people: over?.people ?? [],
      picked,
      packet: (item) => {
        const other = /^([^/]+)\/(.+)$/.exec(item)
        set(other ? { roadmap: other[1], packet: other[2], pick: null, person: null, open: null, who: null, gf: null } : { packet: item, pick: null }, true)
      },
      pick: (value) => {
        // An item of another roadmap is named "roadmap/item".
        const other = /^item:([^/]+)\/(.+)$/.exec(value)
        if (other) set({ roadmap: other[1], pick: `item:${other[2]}`, person: null, open: null, who: null, gf: null, packet: null }, true)
        else set({ pick: value === picked ? null : value })
      },
      open: (initiative) => set({ view: "init", open: initiative, pick: null, packet: null }, true),
      view: (name, extra) =>
        set({ view: name === "over" ? null : name, open: null, pick: null, filter: null, person: null, who: null, packet: null, ...extra }, true),
    }),
    [over, picked, set],
  )

  let body
  if (list.loading) body = <p className="quiet">Loading…</p>
  else if (list.error) body = <Message title="The Roadmap could not be loaded" text="Try again in a moment." />
  else if (!key)
    body = (
      <Message
        title="No roadmap is loaded yet"
        text="A roadmap arrives as loaded data. An operator loads it from a file, and it shows here."
      />
    )
  // Both pages read the date, the people and the start from the overview.
  else if ((packet || view === "ms") && !over && overview.error)
    body = <Message title="This roadmap could not be loaded" text="Try again in a moment." />
  else if (packet && !over) body = <p className="quiet">Loading…</p>
  else if (packet)
    body = (
      <PacketPage
        roadmap={key}
        item={packet}
        back={VIEWS.find(([v]) => v === view)![1]}
        onBack={() => set({ packet: null, pick: null }, true)}
      />
    )
  else if (view === "ms")
    body = milestones.error ? (
      <Message title="The milestones could not be loaded" text="Try again in a moment." />
    ) : !shownMilestones || !over ? (
      <p className="quiet">Loading…</p>
    ) : (
      <MilestonesView
        roadmap={key}
        milestones={shownMilestones.milestones}
        startsOn={shownMilestones.roadmap.starts_on}
        selected={milestone}
        onSelect={(value) => set({ ms: value, pick: null })}
      />
    )
  else if (overview.error) body = <Message title="This roadmap could not be loaded" text="Try again in a moment." />
  else if (!shownOver) body = <p className="quiet">Loading…</p>
  else if (view === "cal")
    body = (
      <CalendarView
        roadmap={key}
        scale={scale}
        off={off}
        onScale={(value) => set({ cal: value === "month" ? null : value, off: null, pick: null })}
        onStep={(value) => set({ off: value ? String(value) : null, pick: null })}
        groups={shownOver.groups}
        timeline={shownOver.timeline}
      />
    )
  else if (view === "graph")
    body = <GraphView roadmap={key} chosen={graphed} onChoose={(value) => set({ gf: value || null, pick: null })} />
  else if (view === "team")
    body = who ? (
      <PersonSection
        roadmap={key}
        person={who}
        onPerson={(id) => set({ who: id, pick: null }, true)}
        onBack={() => set({ who: null, pick: null }, true)}
      />
    ) : (
      <TeamView roadmap={key} onPerson={(id) => set({ who: id, pick: null }, true)} />
    )
  else if (view === "over")
    body = (
      <OverviewView
        over={shownOver}
        stamp={stamp}
        person={person}
        onPerson={(id) => set({ person: id || null, pick: null })}
        since={since}
        onSince={(value) => set({ since: value === "friday" ? value : null })}
        parents={parents}
      />
    )
  else if (open) body = <InitiativePageView roadmap={key} initiative={open} onBack={() => set({ open: null, pick: null })} />
  else if (initiatives.error) body = <Message title="The initiatives could not be loaded" text="Try again in a moment." />
  else if (!shownList) body = <p className="quiet">Loading…</p>
  else
    body = (
      <InitiativesView
        list={shownList}
        filter={filter}
        person={person}
        history={shownOver.changes.available}
        sort={sort}
        onSort={(value) => set({ sort: value === "plan" ? null : value })}
        onFilter={(f, p) => set({ filter: f === "all" ? null : f, person: p || null, pick: null })}
      />
    )

  const panel = picked && over
  // The zoom view reads its own data, and sits outside `.rd`, whose button rules would restyle it.
  const zoom = view === "zoom" && Boolean(key) && !packet

  const page = (
      <div className={zoom ? "rd h-auto! flex-none!" : "rd h-[calc(100svh-2.75rem)]! md:h-svh!"}>
        <div className="bar">
          <h1>Roadmap</h1>
          <div className="tabs" role="group" aria-label="Roadmap">
            {roadmaps.map((r) => (
              <button
                key={r.key}
                type="button"
                aria-pressed={r.key === key}
                onClick={() => set({ roadmap: r.key, pick: null, open: null, person: null, filter: null, who: null, gf: null, off: null, packet: null, ms: null }, true)}
              >
                {r.name}
              </button>
            ))}
          </div>
          <span className="sp" />
          {over && <span className="asof">As of {fmt(over.as_of, over.as_of)}</span>}
        </div>
        {key && (
          <nav className="sub2" aria-label="Views">
            {VIEWS.map(([name, label]) => (
              <button key={name} type="button" className="vt" aria-pressed={view === name} onClick={() => actions.view(name)}>
                {label}
              </button>
            ))}
          </nav>
        )}
        {!zoom && <div className={`body ${panel ? "open" : ""}`}>
          <div className="scroll">
            <div className="pad">{body}</div>
          </div>
          {panel && (
            <>
              <button type="button" className="scrim" aria-label="Close details" onClick={close} />
              <Panel roadmap={key} value={picked} onClose={close} />
            </>
          )}
        </div>}
      </div>
  )

  return (
    <RoadmapContext.Provider value={actions}>
      {zoom ? (
        <div className="flex h-[calc(100svh-2.75rem)] min-h-0 flex-col md:h-svh">
          {page}
          <div className="min-h-0 flex-1 overflow-auto p-3 md:p-5">
            <RoadmapZoomView key={key} roadmap={key} />
          </div>
        </div>
      ) : (
        page
      )}
    </RoadmapContext.Provider>
  )
}
