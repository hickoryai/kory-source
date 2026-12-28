// Entering a number by hand. The form only prepares the chat message that asks an
// agent to send it; the page saves nothing.

import { type FormEvent, type ReactNode, useState } from "react"

import { Message } from "./roadmap-actions"

const REPO = "Use a repository your key covers as repo."

// A retry of one message keeps its name, so it cannot undo a later correction.
const batch = () => `Batch: ${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}\n`

function monday(iso: string): string {
  const day = new Date(`${iso}T00:00:00Z`)
  day.setUTCDate(day.getUTCDate() - ((day.getUTCDay() + 6) % 7))
  return day.toISOString().slice(0, 10)
}

function Report({ label, compose, children }: { label: string; compose: (form: FormData) => string; children: ReactNode }) {
  const [open, setOpen] = useState(false)
  const [text, setText] = useState("")
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    setText(compose(new FormData(event.currentTarget)))
  }
  return (
    <div className="rpt acts">
      <button type="button" className="btn" aria-expanded={open} onClick={() => (setOpen(!open), setText(""))}>
        {label}
      </button>
      {open && (
        <form onSubmit={submit} onChange={() => setText("")}>
          {children}
          <button type="submit" className="btn">
            Prepare message
          </button>
        </form>
      )}
      {open && text && <Message title={label} text={text} onClose={() => setText("")} />}
    </div>
  )
}

export function ValueReport({ roadmap, initiative, unit, asOf }: { roadmap: string; initiative: string; unit: string; asOf: string }) {
  return (
    <Report
      label="Record a value"
      compose={(form) =>
        `Record this measured value with record_roadmap_value. ${REPO}\n\n` +
        `Roadmap tools: roadmap "${roadmap}", initiative "${initiative}"\n` +
        batch() +
        `Value: ${form.get("value")}${unit ? ` (unit ${unit})` : ""}\n` +
        `Measured at: ${form.get("on")} ${form.get("time")}, in the roadmap's timezone\n` +
        "Send that time as at, with that timezone's offset.\n" +
        `Source: ${form.get("source")}`
      }
    >
      <label>
        Value
        <input name="value" type="number" step="any" required />
      </label>
      <label>
        Measured on
        <input name="on" type="date" max={asOf} defaultValue={asOf} required />
      </label>
      <label>
        Time
        <input name="time" type="time" required />
      </label>
      <label>
        Source
        <input name="source" maxLength={200} required />
      </label>
    </Report>
  )
}

export function UseReport({ roadmap, item, brands, asOf }: { roadmap: string; item: string; brands: string[]; asOf: string }) {
  // A name this reader may not see is no choice to send.
  const open = brands.filter((b) => !b.includes("[hidden]"))
  return (
    <Report
      label="Record use"
      compose={(form) =>
        `Record this use with record_roadmap_proof. ${REPO}\n\n` +
        `Roadmap tools: roadmap "${roadmap}", item "${item}"\n` +
        batch() +
        `Brand: ${form.get("brand")}\n` +
        `Week (its Monday): ${monday(String(form.get("week")))}\n` +
        `Uses that week: ${form.get("count")}\n` +
        `Source: ${form.get("source")}`
      }
    >
      <label>
        Brand
        {open.length ? (
          <select name="brand" required>
            {open.map((b) => (
              <option key={b}>{b}</option>
            ))}
          </select>
        ) : (
          <input name="brand" maxLength={200} required />
        )}
      </label>
      <label>
        Any day of the week
        <input name="week" type="date" max={asOf} defaultValue={asOf} required />
      </label>
      <label>
        Uses
        <input name="count" type="number" min={0} step={1} required />
      </label>
      <label>
        Source
        <input name="source" maxLength={200} required />
      </label>
    </Report>
  )
}
