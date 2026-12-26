// What a reader can do about one thing. Steering happens in chat: each button
// only shows the message it would start, to copy into Kory Code. Nothing here
// changes the roadmap.

import { useState } from "react"

import { ACTIONS, chatText, STEER, type Subject } from "./roadmap-chat"

export function Actions({ subject }: { subject: Subject }) {
  const [open, setOpen] = useState("")
  const types = [...new Set(subject.types)]
  const actions = [...new Set(types.flatMap((t) => ACTIONS[t] ?? []))].filter(
    (a) => a !== "Ask the owner" || subject.owner,
  )
  const show = (action: string) => setOpen((was) => (was === action ? "" : action))
  const button = (action: string, extra = "") => (
    <button key={action} type="button" className={`btn ${extra}`} aria-expanded={open === action} onClick={() => show(action)}>
      {action}
    </button>
  )
  return (
    <>
      <h4>Actions{types.length > 0 && <span>{types.join(", ")}</span>}</h4>
      <div className="acts">
        {button(STEER, "go")}
        {actions.length > 0 && <div className="as">{actions.map((a) => button(a))}</div>}
        {open && (
          <Message key={open} title={open === STEER ? "Your chat" : open} text={chatText(open, subject)} onClose={() => show(open)} />
        )}
      </div>
    </>
  )
}

/** One prepared chat message, to copy. */
export function Message({ title, text, onClose }: { title: string; text: string; onClose: () => void }) {
  const [copied, setCopied] = useState<string | null>(null)
  const [failed, setFailed] = useState(false)
  const copy = () =>
    Promise.resolve(navigator.clipboard?.writeText(text) ?? Promise.reject(new Error("no clipboard"))).then(
      () => (setCopied(text), setFailed(false)),
      () => (setCopied(null), setFailed(true)),
    )
  return (
    <div className="apop" role="dialog" aria-label="Chat to start in Kory Code">
      <div className="at">
        {title}
        <button type="button" className="x" aria-label="Close message" onClick={onClose}>
          ×
        </button>
      </div>
      <div className="ms0">{text}</div>
      <button type="button" className="btn" onClick={copy}>
        {copied === text ? "Copied" : "Copy message"}
      </button>
      <small role="status">
        {failed ? "Copy did not work. Select the message and copy it." : "Copy it into a Kory Code chat. Direct actions come later."}
      </small>
    </div>
  )
}
