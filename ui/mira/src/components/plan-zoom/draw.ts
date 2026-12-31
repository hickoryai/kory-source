/** Paints one level, or the frame between two levels, on a 2D canvas. */
import { filed, HEALTH, many, STATE_MARK, STATE_ORDER } from "./model"
import { clamp, type Box, type Chip, type Link, type Pose } from "./layout"
import { BANDS, type ZoomState } from "./types"

export const COLORS = ["ink", "prose", "mute", "line", "panel", "raise", "done", "review", "doing", "todo", "stall", "late", "idle", "age0", "age1", "age2", "age3"] as const
export type Palette = Record<(typeof COLORS)[number], string>

export const readPalette = (el: Element): Palette => {
  const style = getComputedStyle(el)
  return Object.fromEntries(COLORS.map((k) => [k, style.getPropertyValue(`--pz-${k}`).trim()])) as Palette
}

const STATE_COLOR: Record<ZoomState, keyof Palette> = { progress: "doing", review: "review", todo: "todo", done: "done", canceled: "todo" }
/** How strong a flagged box is drawn, by its strength. */
const IDLE_EDGE = { 1: 1.5, 2: 2.5, 3: 3.5 }
const IDLE_WASH = { 1: 0.1, 2: 0.22, 3: 1 }
/** Title width a flagged header keeps before it shortens its marks. */
const TITLE_ROOM = 40

const font = (size: number, weight = 400) => `${weight} ${size}px "Inter Variable", system-ui, sans-serif`

export class Painter {
  private widths = new Map<string, number>()
  palette = {} as Palette
  readonly g: CanvasRenderingContext2D | null

  constructor(g: CanvasRenderingContext2D | null) {
    this.g = g
  }

  forgetWidths() {
    this.widths.clear()
  }

  measure = (s: string, size: number, weight = 400): number => {
    const k = `${size}|${weight}|${s}`
    let v = this.widths.get(k)
    if (v === undefined) {
      if (this.g) this.g.font = font(size, weight)
      v = this.g?.measureText(s)?.width ?? s.length * size * 0.55
      this.widths.set(k, v)
    }
    return v
  }

  private cut(s: string, w: number, size: number, weight = 400): string {
    if (this.measure(s, size, weight) <= w) return s
    let a = 0
    let b = s.length
    while (a < b) {
      const m = (a + b + 1) >> 1
      if (this.measure(`${s.slice(0, m)}…`, size, weight) <= w) a = m
      else b = m - 1
    }
    return a ? `${s.slice(0, a)}…` : ""
  }

  private wrap(s: string, w: number, size: number, most: number): string[] {
    const out: string[] = []
    const words = s.split(" ")
    let line = ""
    for (let i = 0; i < words.length; i++) {
      const next = line ? `${line} ${words[i]}` : words[i]!
      if (this.measure(next, size) <= w || !line) line = next
      else {
        out.push(line)
        line = words[i]!
        if (out.length === most - 1) {
          line = words.slice(i).join(" ")
          break
        }
      }
    }
    out.push(line)
    return out.slice(0, most).map((l) => this.cut(l, w, size))
  }

  private text(s: string, x: number, y: number, size: number, color: string, weight = 400) {
    const g = this.g!
    g.font = font(size, weight)
    g.fillStyle = color
    g.textBaseline = "top"
    g.fillText(s, x, y)
  }

  rect(x: number, y: number, w: number, h: number, r: number) {
    this.g!.beginPath()
    this.g!.roundRect(x, y, w, h, Math.max(0, Math.min(r, w / 2, h / 2)))
  }

  boxes(list: Box[], alpha: number) {
    const g = this.g!
    const styles = new Map<string, Box[]>()
    const proposed: Box[] = []
    for (const b of list) {
      if (b.item.proposed === "new") {
        proposed.push(b)
        continue
      }
      const k = `${b.item.state}|${b.age}`
      const a = styles.get(k)
      if (a) a.push(b)
      else styles.set(k, [b])
    }
    for (const [k, a] of styles) {
      const [state, ageText] = k.split("|") as [ZoomState, string]
      const age = Number(ageText)
      const color = age >= 0 ? this.palette[`age${age}` as keyof Palette] : this.palette[STATE_COLOR[state]]
      g.globalAlpha = alpha * (state === "done" ? 0.55 : state === "canceled" ? 0.35 : 1)
      g.fillStyle = color
      g.strokeStyle = color
      g.beginPath()
      const hollow: [number, number, number, number][] = []
      for (const b of a) {
        if (b.w > 40) continue
        const gx = clamp(b.w * 0.14, 0.35, 3)
        const gy = clamp(b.h * 0.14, 0.35, 3)
        if (state === "todo" && b.w >= 4) hollow.push([b.x + gx / 2 + 0.6, b.y + gy / 2 + 0.6, b.w - gx - 1.2, b.h - gy - 1.2])
        else g.rect(b.x + gx / 2, b.y + gy / 2, b.w - gx, b.h - gy)
      }
      g.fill()
      if (hollow.length) {
        g.lineWidth = 1.2
        g.beginPath()
        for (const r of hollow) g.rect(...r)
        g.stroke()
      }
      if (state === "review") {
        g.fillStyle = this.palette.panel
        g.beginPath()
        for (const b of a) if (b.w >= 5 && b.w <= 40) g.rect(b.x + b.w * 0.35, b.y + b.h * 0.35, b.w * 0.3, b.h * 0.3)
        g.fill()
      }
    }
    for (const b of list) if (b.w > 40) this.card(b, alpha)
    // Not filed yet: an empty box with a dashed edge, at any size.
    for (const b of proposed) {
      if (b.w > 40) continue
      g.globalAlpha = alpha
      g.strokeStyle = this.palette.ink
      g.lineWidth = 1.2
      g.setLineDash([2, 2])
      g.beginPath()
      g.rect(b.x + 0.6, b.y + 0.6, Math.max(3, b.w - 1.2), Math.max(3, b.h - 1.2))
      g.stroke()
      g.setLineDash([])
    }
    g.globalAlpha = 1
  }

  private card(b: Box, alpha: number) {
    const g = this.g!
    const x = b.x + 3
    const y = b.y + 3
    const w = b.w - 6
    const h = b.h - 6
    if (w < 10 || h < 8) return
    g.globalAlpha = alpha
    g.fillStyle = this.palette.raise
    this.rect(x, y, w, h, 7)
    g.fill()
    g.lineWidth = 1.2
    const unfiled = b.item.proposed === "new"
    g.strokeStyle = unfiled ? this.palette.ink : b.age >= 0 ? this.palette[`age${b.age}` as keyof Palette] : this.palette[STATE_COLOR[b.item.state]]
    if (unfiled) g.setLineDash([4, 3])
    g.stroke()
    g.setLineDash([])
    if (w < 58 || h < 20) return
    const s = STATE_MARK[b.item.state]
    // A proposed or just filed box has its label on this line.
    if (!b.item.proposed) this.text(this.cut(`${s.mark} ${b.item.name}${w > 130 ? ` · ${s.word}` : ""}`, w - 12, 10.5, 600), x + 7, y + 4, 10.5, this.palette.prose, 600)
    const lines = Math.floor((h - 22) / 14)
    if (lines > 0) this.wrap(b.item.title, w - 13, 11.5, Math.min(3, lines)).forEach((line, i) => this.text(line, x + 7, y + 19 + i * 14, 11.5, this.palette.ink))
  }

  panels(P: Pose, alpha: number, map: (x: number, y: number) => [number, number], W: number, H: number) {
    const g = this.g!
    for (const p of P.panels) {
      const [x, y] = map(p.x, p.y)
      const [x2, y2] = map(p.x + p.w, p.y + p.h)
      const w = x2 - x
      const h = y2 - y
      const sy = h / p.h
      if (x > W || y > H || x2 < 0 || y2 < 0) continue
      g.globalAlpha = alpha * (p.node.quiet ? 0.6 : 1)
      g.fillStyle = this.palette.panel
      this.rect(x, y, w, h, Math.min(8, w * 0.08))
      g.fill()
      g.lineWidth = 1
      g.strokeStyle = this.palette.line
      if (p.node.loose || p.health === "empty") g.setLineDash([3, 3])
      g.stroke()
      g.setLineDash([])
      const flag = p.node.flag?.tone === "idle" ? p.node.flag : undefined
      const loud = flag?.strength
      if (loud) {
        // At full strength on a muted panel too: the signal is not muted with it.
        g.globalAlpha = alpha * IDLE_WASH[loud]
        g.fillStyle = this.palette.idle
        // Never shorter than the smallest text, so a mark on it stays on the wash.
        this.rect(x, y, w, Math.min(h, Math.max(8, p.B.hd * sy)), Math.min(8, w * 0.08))
        g.fill()
        g.globalAlpha = alpha
        g.lineWidth = IDLE_EDGE[loud]
        g.strokeStyle = this.palette.idle
        this.rect(x, y, w, h, Math.min(8, w * 0.08))
        g.stroke()
        g.lineWidth = 1
        g.globalAlpha = alpha * (p.node.quiet ? 0.6 : 1)
      }
      g.fillStyle = this.palette.line
      let cy = y + p.B.hd * sy
      for (const [k] of BANDS) {
        g.fillRect(x + 1, cy, w - 2, 0.8)
        cy += p.B[k] * sy
      }
      const hd = p.B.hd * sy
      const size = clamp(hd * 0.62, 8, 14)
      if (hd >= 9 && w >= 34) {
        const health = p.node.status ?? HEALTH[p.health]
        const tickets = filed(p.items).length
        let tag = p.node.loose
          ? w > 200 ? many(tickets, "ticket") : tickets.toLocaleString("en-US")
          : w > 200 ? `${health.mark} ${health.word}` : health.mark
        const width = (s: string) => (s ? this.measure(s, size - 1, 600) : 0)
        let extra = flag ? `${flag.mark} ${flag.word}` : ""
        if (flag) {
          // What is left once some of the title can still be read. The flag outlasts the status.
          const room = w - 16 - Math.min(TITLE_ROOM, this.measure(p.node.title, size, 600))
          const short = loud ? flag.mark : `${flag.mark}${flag.word.split(" ")[0]}`
          const fits = (t: string, f: string) => width(t) + width(f) + (t ? 6 : 0) <= room
          const forms: [string, string][] = [[tag, extra], [health.mark, extra], [health.mark, short], ["", short]]
          ;[tag, extra] = forms.find(([t, f]) => fits(t, f)) ?? ["", width(short) <= w - 10 ? short : flag.mark]
        }
        const tw = width(tag)
        const fw = extra ? width(extra) + (tag ? 6 : 0) : 0
        // The loudest header is solid, so its words take the panel's color.
        const solid = loud === 3
        if (solid) g.globalAlpha = alpha
        const title = solid ? this.palette.panel : p.node.quiet ? this.palette.mute : this.palette.ink
        this.text(this.cut(p.node.title, w - tw - fw - 16, size, 600), x + 5, y + (hd - size) / 2, size, title, 600)
        const tone = this.palette[(p.node.loose ? "prose" : health.tone) as keyof Palette]
        this.text(tag, x + w - tw - 5, y + (hd - size) / 2 + 0.5, size - 1, solid ? this.palette.panel : tone, 600)
        if (extra) this.text(extra, x + w - tw - fw - 5, y + (hd - size) / 2 + 0.5, size - 1, solid ? this.palette.panel : this.palette.idle, 600)
        g.globalAlpha = alpha * (p.node.quiet ? 0.6 : 1)
      }
      for (const band of ["why", "where", "how"] as const) {
        const v = p.bands[band]
        const vy = y + (v.y - p.y) * sy
        const vh = v.h * sy
        if (v.chips && vh >= 12 && w >= 56) continue
        const s = v.text ?? v.empty
        if (s && vh >= 11 && w >= 40) {
          const z = clamp(vh * 0.5, 8.5, 12)
          this.text(this.cut(s, w - 10, z), x + 5, vy + (vh - z) / 2, z, v.empty ? this.palette.mute : this.palette.prose)
        } else if (v.empty) {
          g.fillStyle = this.palette.mute
          g.fillRect(x + 4, vy + vh / 2, Math.min(8, w - 8), 1)
        } else if (vh >= 3) {
          g.fillStyle = this.palette.mute
          const k = Math.min(v.chips?.length ?? 2, Math.floor((w - 6) / 6))
          for (let i = 0; i < k; i++) g.fillRect(x + 4 + i * 6, vy + vh / 2 - 1.5, 4, 3)
        }
      }
      if (!p.items.length && p.node.emptyNote && p.B.what * sy > 16 && w > 70)
        this.text(this.cut(p.node.emptyNote, w - 10, 11), x + 6, y + (p.B.hd + p.B.why) * sy + 4, 11, this.palette.mute)
      if (flag && loud && !(hd >= 9 && w >= 34)) {
        // No room for a header: the mark alone, so the flag never rests on color. Never muted.
        // Painted after the bands: the wash can reach into the first one.
        g.globalAlpha = alpha
        // Shrunk with a box smaller than the text, and clipped to the wash, so it never leaves it.
        const wash = Math.min(h, Math.max(8, hd))
        const mw = this.measure(flag.mark, size, 600)
        const k = Math.min(1, wash / size, w / mw)
        g.save()
        this.rect(x, y, w, wash, Math.min(8, w * 0.08))
        g.clip()
        this.text(flag.mark, x + (w - mw * k) / 2, y + (wash - size * k) / 2, size * k, loud === 3 ? this.palette.panel : this.palette.idle, 600)
        g.restore()
      }
    }
    g.globalAlpha = 1
  }

  chips(list: Chip[], alpha: number) {
    const g = this.g!
    for (const c of list) {
      g.globalAlpha = alpha
      if (!c.bar) {
        g.fillStyle = this.palette.raise
        this.rect(c.x, c.y, c.w, c.h, 5)
        g.fill()
        g.lineWidth = 1
        g.strokeStyle = this.palette.line
        g.stroke()
      } else if (this.measure(c.label, c.size) > c.w - 8) {
        const all = STATE_ORDER.reduce((n, s) => n + c.bar![s], 0)
        let x = c.x + 2
        for (const s of STATE_ORDER) {
          const w = ((c.w - 4) * c.bar[s]) / all
          if (!w) continue
          g.fillStyle = this.palette[STATE_COLOR[s]]
          g.fillRect(x, c.y + c.h / 2 - 3, Math.max(1.5, w - 1), 6)
          x += w
        }
        continue
      }
      this.text(this.cut(c.label, c.w - 8, c.size), c.x + 4, c.y + 3, c.size, this.palette.prose)
    }
    g.globalAlpha = 1
  }

  labels(P: Pose, alpha: number, phone: boolean) {
    const g = this.g!
    g.globalAlpha = alpha
    for (const r of P.rows) {
      let y = r.y + r.hd
      for (const [k, word] of BANDS) {
        const h = r[k]
        if (h >= 8) {
          const z = clamp(h * 0.6, 7.5, phone ? 9.5 : 11.5)
          this.text(word, 2, y + (k === "what" ? 4 : (h - z) / 2), z, this.palette.mute, 600)
        }
        y += h
      }
    }
    g.globalAlpha = 1
  }

  links(links: Link[], alpha: number) {
    const g = this.g!
    for (const l of links) {
      const [ax, ay] = l.a
      const [bx, by] = l.b
      const mx = (ax + bx) / 2
      const bend = Math.min(60, Math.hypot(bx - ax, by - ay) * 0.18)
      g.globalAlpha = alpha * (l.soft ? 0.28 : 0.9)
      g.strokeStyle = l.soft ? this.palette.prose : this.palette.ink
      g.lineWidth = l.weight * (l.soft ? 1 : 1.3)
      g.setLineDash(l.dash ? [3, 4] : [])
      g.beginPath()
      g.moveTo(ax, ay)
      g.quadraticCurveTo(mx + (ay < by ? bend : -bend) * 0.5, (ay + by) / 2 - bend * 0.5, bx, by)
      g.stroke()
      g.setLineDash([])
      if (!l.soft) {
        g.fillStyle = this.palette.ink
        g.beginPath()
        g.arc(bx, by, 2.6, 0, 7)
        g.fill()
      }
    }
    g.globalAlpha = 1
  }
}
