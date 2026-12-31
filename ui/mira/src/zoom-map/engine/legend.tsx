/** Explains every mark the canvas can draw for this node set. */
import { useMemo, type CSSProperties, type ReactNode } from "react"

import { AGE_BANDS, HEALTH, healthOf, itemsOf, olderCount, STATE_MARK, STATE_ORDER } from "./model"
import type { ZoomGraph } from "./types"

const SWATCH: Record<string, string> = { progress: "doing", review: "review", todo: "todo", done: "done", canceled: "todo" }
const SWATCH_WASH = { 1: 10, 2: 22, 3: 100 }

function Entry({ sample, children }: { sample?: ReactNode; children: ReactNode }) {
  return (
    <span className="inline-flex items-center gap-1.5">
      {sample}
      {children}
    </span>
  )
}

const swatch = (style: CSSProperties, inside?: ReactNode, className = "size-[11px]") => (
  <i className={`inline-flex shrink-0 items-center justify-center rounded-[2px] text-[9px] leading-none font-semibold not-italic ${className}`} style={style} aria-hidden>
    {inside}
  </i>
)

/** A line as the canvas strokes it, with its dot at the far end. */
const line = (dash: boolean, soft = false) => (
  <svg width="22" height="8" aria-hidden className="shrink-0" style={{ color: soft ? "var(--pz-prose)" : "var(--pz-ink)", opacity: soft ? 0.45 : 1 }}>
    <path d="M0 4H18" stroke="currentColor" strokeWidth="1.5" strokeDasharray={dash ? "3 4" : undefined} fill="none" />
    {!soft && <circle cx="18" cy="4" r="2.6" fill="currentColor" />}
  </svg>
)

export function Legend({ graph, loose, unplaced, pointing }: { graph: ZoomGraph; loose: boolean; unplaced: string; pointing: boolean }) {
  const drawn = useMemo(() => {
    const words = new Map<string, { mark: string; word: string; tone: string }>()
    let quiet = false
    let older = false
    let dashed = false
    const clusters = new Set<string>()
    for (const n of graph.nodes.values()) {
      const health = healthOf(n, itemsOf(graph, n), graph.asOf)
      // A host's own words replace the title row only: the border still follows the panel's health.
      const state = n.status ?? HEALTH[health]
      words.set(`${state.mark} ${state.word}`, state)
      quiet ||= Boolean(n.quiet)
      older ||= olderCount(n) > 0
      dashed ||= Boolean(n.loose) || health === "empty"
      if (n.cluster) clusters.add(n.cluster)
    }
    const proposed = new Set([...graph.items.values()].map((t) => t.proposed))
    return { words: [...words], quiet, older, dashed, shared: clusters.size > 1, proposed }
  }, [graph])
  return (
    <div className="flex flex-wrap gap-x-3.5 gap-y-1 rounded-[6px] border bg-card px-2.5 py-2 text-[11.5px]" role="group" aria-label="Legend">
      {STATE_ORDER.map((s) => (
        <Entry
          key={s}
          sample={swatch(
            s === "todo"
              ? { border: `1.5px solid var(--pz-${SWATCH[s]})` }
              : { background: `var(--pz-${SWATCH[s]})`, opacity: s === "done" ? 0.55 : s === "canceled" ? 0.35 : 1 },
            // A ticket in review has a hole in its box.
            s === "review" && <b className="size-[4px]" style={{ background: "var(--pz-panel)" }} />,
          )}
        >
          {STATE_MARK[s].mark} {STATE_MARK[s].word}
        </Entry>
      ))}
      <span className="flex basis-full flex-wrap gap-x-3.5 gap-y-1">
        <span className="text-muted-foreground">On a box's title row:</span>
        {drawn.words.map(([key, w]) => (
          <span key={key}>
            <b style={{ color: `var(--pz-${w.tone})` }}>{w.mark}</b> {w.word}
          </span>
        ))}
      </span>
      {graph.flags?.map((f) => (
        <Entry
          key={f.word}
          sample={
            f.strength &&
            swatch(
              {
                border: `${f.strength}px solid var(--pz-${f.tone})`,
                background: `color-mix(in srgb, var(--pz-${f.tone}) ${SWATCH_WASH[f.strength]}%, transparent)`,
                color: `var(--pz-${f.strength === 3 ? "panel" : f.tone})`,
              },
              f.mark,
              "h-[13px] w-[15px]",
            )
          }
        >
          {f.mark} {f.word}
        </Entry>
      ))}
      {graph.marks?.map((m) => (
        <Entry key={m.word}>
          {m.mark} {m.word}
        </Entry>
      ))}
      {drawn.quiet && <span className="text-muted-foreground">Muted panel: no work in the time window.</span>}
      {drawn.older && <Entry>› opens the finished work it counts</Entry>}
      {drawn.dashed && <Entry sample={swatch({ border: "1px dashed var(--pz-ink)" })}>Dashed panel: {unplaced}, or no work</Entry>}
      <Entry
        sample={
          <i className="inline-flex h-[6px] w-[22px] shrink-0 gap-px" aria-hidden>
            {["doing", "review", "todo", "done"].map((tone) => (
              <b key={tone} className="flex-1" style={{ background: `var(--pz-${tone})` }} />
            ))}
          </i>
        }
      >
        Color bar: a box's tickets by state
      </Entry>
      <Entry>+3: that many more names; opens the list</Entry>
      <Entry
        sample={
          <i className="inline-flex shrink-0 gap-[2px]" aria-hidden>
            {[0, 1, 2].map((i) => (
              <b key={i} className="h-[3px] w-[4px]" style={{ background: "var(--pz-mute)" }} />
            ))}
          </i>
        }
      >
        Small blocks: names too small to write
      </Entry>
      <Entry sample={<i className="h-px w-[8px] shrink-0" style={{ background: "var(--pz-mute)" }} aria-hidden />}>Dash: an empty row too small for words</Entry>
      <span className="flex basis-full flex-wrap gap-x-3.5 gap-y-1">
        <span className="text-muted-foreground">Lines, thicker for more tickets:</span>
        <Entry sample={line(false)}>part of</Entry>
        <Entry sample={line(true)}>cross link</Entry>
        {drawn.shared && <Entry sample={line(true, true)}>groups in different maps share tickets</Entry>}
        <span className="text-muted-foreground">With a pick, what is not connected fades.</span>
      </span>
      {drawn.proposed.has("new") && <Entry sample={swatch({ border: "1.5px dashed var(--pz-ink)" })}>Dashed box, "New": proposed, not filed</Entry>}
      {drawn.proposed.has("filed") && <Entry>"Filed": just filed, with its ticket key</Entry>}
      {pointing && <Entry sample={<i className="pz-marked size-[11px] shrink-0" aria-hidden />}>Glow: the place pointed out</Entry>}
      {loose && (
        <span className="flex basis-full flex-wrap gap-x-3.5 gap-y-1">
          <span className="text-muted-foreground">{unplaced}, by age:</span>
          {AGE_BANDS.map(([, words], i) => (
            <Entry key={words} sample={swatch({ background: `var(--pz-age${i})` })}>
              {words}
            </Entry>
          ))}
        </span>
      )}
    </div>
  )
}
