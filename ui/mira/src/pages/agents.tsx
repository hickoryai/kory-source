import { X } from "lucide-react"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { useNavigate, useParams } from "react-router"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Textarea } from "@/components/ui/textarea"
import {
  agentsApi,
  type AgentDetail,
  type AgentDirectory,
  type AgentMessage,
  type AgentSession,
  type DeliveryMode,
} from "@/lib/api/agents"
import { useDocumentTitle } from "@/lib/hooks"
import { cn } from "@/lib/utils"

// The directory is live: it refreshes on this interval, so tickets, PRs and
// sessions that end show up without a reload.
const REFRESH_MS = 5000
const ALL = "__all__"

const MODE_LABELS: Record<DeliveryMode, string> = {
  queue: "Queue message",
  interrupt: "Interrupt active turn",
}

const STATUS_LABELS: Record<AgentMessage["status"], string> = {
  queued: "Queued",
  accepted: "Delivered to router",
  rejected: "Rejected",
  expired: "Expired",
}

function ownerLabel(s: AgentSession): string {
  return s.owner_known ? s.owner : "Unknown owner"
}

// Filter values are prefixed so a real owner named "Unknown owner", an unowned
// session, and a workstation spelled like the "all" option stay distinct.
const UNKNOWN_OWNER = "unknown"
function ownerValue(s: AgentSession): string {
  return s.owner_known ? `owner:${s.owner}` : UNKNOWN_OWNER
}
function boxValue(name: string): string {
  return `box:${name}`
}

interface FilterOption {
  value: string
  label: string
}

// Long addresses wrap after "@" rather than mid-word in narrow columns.
function Breakable({ text }: { text: string }) {
  const at = text.indexOf("@")
  if (at < 0) return <>{text}</>
  return (
    <>
      {text.slice(0, at + 1)}
      <wbr />
      {text.slice(at + 1)}
    </>
  )
}

function refs(s: AgentSession): string {
  return (
    [s.ticket, s.pr && (/^\d+$/.test(s.pr) ? `PR #${s.pr}` : s.pr)]
      .filter(Boolean)
      .join(" · ") || "Unassigned"
  )
}

function newMessageId(): string {
  if (typeof crypto !== "undefined" && "randomUUID" in crypto) {
    return `ui-${crypto.randomUUID()}`
  }
  return `ui-${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`
}

function useInterval(fn: () => void, ms: number) {
  const saved = useRef(fn)
  useEffect(() => {
    saved.current = fn
  }, [fn])
  useEffect(() => {
    const id = window.setInterval(() => saved.current(), ms)
    return () => window.clearInterval(id)
  }, [ms])
}

function FilterSelect({
  label,
  value,
  options,
  onChange,
}: {
  label: string
  value: string
  options: FilterOption[]
  onChange: (value: string) => void
}) {
  return (
    <label className="flex flex-col gap-1 text-xs text-muted-foreground sm:flex-row sm:items-center sm:gap-2">
      {label}
      <Select value={value} onValueChange={onChange}>
        <SelectTrigger
          aria-label={label}
          size="sm"
          className="min-w-44 text-foreground"
        >
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value={ALL}>All {label.toLowerCase()}s</SelectItem>
          {options.map((o) => (
            <SelectItem key={o.value} value={o.value}>
              {o.label}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </label>
  )
}

function StatusBadge({ message }: { message: AgentMessage }) {
  const variant =
    message.status === "accepted"
      ? "secondary"
      : message.status === "queued"
        ? "outline"
        : "destructive"
  return <Badge variant={variant}>{STATUS_LABELS[message.status]}</Badge>
}

function AgentPanel({
  sessionId,
  onClose,
}: {
  sessionId: string
  onClose: () => void
}) {
  const [detail, setDetail] = useState<AgentDetail | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [body, setBody] = useState("")
  const [mode, setMode] = useState<DeliveryMode>("queue")
  const [sending, setSending] = useState(false)
  const [sendError, setSendError] = useState<string | null>(null)
  const [offline, setOffline] = useState(false)
  // Sent history for an agent that is no longer live, kept apart from the live
  // detail so it shows even when the panel opened on an ended session.
  const [history, setHistory] = useState<AgentMessage[] | null>(null)
  const panel = useRef<HTMLElement>(null)
  // One load at a time, detail and offline history together, so replies are
  // applied in order however slow they are. A load asked for while one runs
  // (a refresh tick, or after a send) runs once when it finishes.
  const loading = useRef(false)
  const again = useRef(false)
  // History loads on its own, so a slow one never holds back the live refresh.
  // Each offline period (from a 404 until the agent is live again) gets a
  // number and at most one request; a reply is used only in its own period.
  const live = useRef(true)
  const period = useRef(0)
  const historyFor = useRef<number | null>(null)
  const loadHistory = useCallback(() => {
    const current = period.current
    if (historyFor.current === current) return
    historyFor.current = current
    agentsApi
      .getSentMessages(sessionId)
      .then((messages) => {
        if (!live.current && period.current === current) setHistory(messages)
      })
      .catch(() => undefined) // keep the history already shown
      .finally(() => {
        if (historyFor.current === current) historyFor.current = null
      })
  }, [sessionId])
  // The idempotency key of a send that has not succeeded yet. Retrying the same
  // text and mode reuses it, so a send whose reply was lost is not queued twice.
  const pending = useRef<{ key: string; id: string } | null>(null)

  const load = useCallback(async () => {
    if (loading.current) {
      again.current = true
      return
    }
    loading.current = true
    try {
      do {
        again.current = false
        try {
          const d = await agentsApi.getAgent(sessionId)
          live.current = true
          setDetail(d)
          setHistory(null)
          setOffline(false)
          setError(null)
        } catch (e) {
          const text = e instanceof Error ? e.message : String(e)
          if (!text.includes("404")) {
            setError(text)
            continue
          }
          // Offline: sending stops, and delivery history keeps updating
          // (queued messages turn Expired) from the history endpoint.
          if (live.current) {
            live.current = false
            period.current += 1
          }
          setOffline(true)
          setError("This agent is no longer live.")
          loadHistory()
        }
      } while (again.current)
    } finally {
      loading.current = false
    }
  }, [sessionId, loadHistory])

  // The parent keys this panel by session, so a new selection starts fresh.
  useEffect(() => {
    void load()
    panel.current?.focus()
  }, [load])
  useInterval(load, REFRESH_MS)

  const send = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!body.trim() || offline || !detail?.can_message) return
    setSending(true)
    setSendError(null)
    const text = body.trim()
    const key = `${mode}\n${text}`
    if (pending.current?.key !== key) {
      pending.current = { key, id: newMessageId() }
    }
    try {
      await agentsApi.sendAgentMessage(sessionId, {
        body: text,
        mode,
        message_id: pending.current.id,
      })
      pending.current = null
      setBody("")
      void load()
    } catch (err) {
      const text = err instanceof Error ? err.message : String(err)
      setSendError(
        text.includes("403")
          ? "This owner has not granted you communication access."
          : text.includes("404")
            ? "This agent is no longer live."
            : "The message was not sent. Try again."
      )
    } finally {
      setSending(false)
    }
  }

  const allowed = Boolean(detail?.can_message) && !offline
  // Until offline history arrives, keep the messages already loaded.
  const messages =
    (offline ? (history ?? detail?.messages) : detail?.messages) ?? []
  return (
    <article
      ref={panel}
      tabIndex={-1}
      aria-label="Agent details"
      className="max-w-3xl rounded-lg border p-4 outline-none sm:p-5"
    >
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <p className="text-xs text-muted-foreground">
            {detail
              ? `${ownerLabel(detail)} · ${detail.workstation || "Unknown workstation"}`
              : " "}
          </p>
          <h2 className="text-lg font-semibold tracking-tight break-words">
            {detail?.task || detail?.id || (offline ? sessionId : "Loading…")}
          </h2>
        </div>
        <Button
          variant="ghost"
          size="icon"
          aria-label="Close agent"
          onClick={onClose}
        >
          <X />
        </Button>
      </div>
      {error && <p className="mt-3 text-sm text-destructive">{error}</p>}
      {detail && !offline && (
        <>
          <p className="mt-2 font-mono text-xs break-all text-muted-foreground">
            {[detail.repo || "No repository", refs(detail), detail.id].join(
              " / "
            )}
          </p>
          <form onSubmit={send} className="mt-4 space-y-2">
            <label htmlFor="agent-message" className="text-sm font-medium">
              Message to agent
            </label>
            <Textarea
              id="agent-message"
              value={body}
              onChange={(e) => setBody(e.target.value)}
              placeholder="Write a message…"
              disabled={!allowed || sending}
              maxLength={20000}
              required
            />
            <div className="flex flex-wrap items-center gap-2">
              <Select
                value={mode}
                onValueChange={(v) => setMode(v as DeliveryMode)}
                disabled={!allowed}
              >
                <SelectTrigger aria-label="Delivery mode" size="sm">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {(Object.keys(MODE_LABELS) as DeliveryMode[]).map((m) => (
                    <SelectItem key={m} value={m}>
                      {MODE_LABELS[m]}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <Button
                type="submit"
                size="sm"
                disabled={!allowed || sending || !body.trim()}
              >
                {sending ? "Sending…" : "Send message"}
              </Button>
            </div>
            <p
              className={cn(
                "text-sm",
                allowed ? "text-muted-foreground" : "text-destructive"
              )}
            >
              {allowed
                ? "Sending as you. The agent sees your identity."
                : "This owner has not granted you communication access."}
            </p>
            {sendError && (
              <p className="text-sm text-destructive">{sendError}</p>
            )}
          </form>
        </>
      )}
      {messages.length > 0 && (
        <div aria-live="polite" className="mt-4 space-y-2">
          {messages.map((m) => (
            <div
              key={m.id}
              className="border-l-2 border-primary/60 pl-3 text-sm"
            >
              <div className="flex flex-wrap items-center gap-2">
                <StatusBadge message={m} />
                <span className="text-xs text-muted-foreground">
                  {MODE_LABELS[m.mode]}
                </span>
                <span className="text-xs text-muted-foreground">
                  {new Date(m.created_at * 1000).toLocaleTimeString()}
                </span>
              </div>
              <p className="mt-1 break-words whitespace-pre-wrap">{m.body}</p>
              {m.status_reason && (
                <p className="text-xs text-muted-foreground">
                  {m.status_reason}
                </p>
              )}
            </div>
          ))}
        </div>
      )}
    </article>
  )
}

export function AgentsPage() {
  useDocumentTitle("Agents")
  const { sessionId } = useParams()
  const navigate = useNavigate()
  const [data, setData] = useState<AgentDirectory | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [owner, setOwner] = useState(ALL)
  const [box, setBox] = useState(ALL)

  const load = useCallback(() => {
    agentsApi
      .listAgents()
      .then((d) => {
        setData(d)
        setError(null)
      })
      .catch((e: Error) => setError(e.message))
  }, [])
  useEffect(load, [load])
  useInterval(load, REFRESH_MS)

  const sessions = useMemo(() => data?.items ?? [], [data])
  const owners = useMemo(() => {
    const byValue = new Map<string, string>()
    for (const s of sessions) byValue.set(ownerValue(s), ownerLabel(s))
    return [...byValue]
      .map(([value, label]) => ({ value, label }))
      .sort(
        (a, b) =>
          a.label.localeCompare(b.label) || a.value.localeCompare(b.value)
      )
  }, [sessions])
  const boxes = useMemo(
    () =>
      [...new Set(sessions.map((s) => s.workstation).filter(Boolean))]
        .sort()
        .map((name) => ({ value: boxValue(name), label: name })),
    [sessions]
  )
  const matches = sessions.filter(
    (s) =>
      (owner === ALL || ownerValue(s) === owner) &&
      (box === ALL || boxValue(s.workstation) === box)
  )
  const pick = (id: string | null) =>
    navigate(id ? `/agents/${encodeURIComponent(id)}` : "/agents")

  return (
    <div className="mx-auto max-w-[1450px] space-y-5 p-4 sm:p-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Agents</h1>
        <p
          className="text-sm text-emerald-700 dark:text-emerald-300"
          aria-live="polite"
        >
          {data ? `● ${matches.length} of ${sessions.length} live agents` : " "}
        </p>
      </div>
      <div className="flex flex-wrap items-end gap-3">
        <FilterSelect
          label="Owner"
          value={owner}
          options={owners}
          onChange={(v) => {
            setOwner(v)
            pick(null)
          }}
        />
        <FilterSelect
          label="Workstation"
          value={box}
          options={boxes}
          onChange={(v) => {
            setBox(v)
            pick(null)
          }}
        />
      </div>
      {error && (
        <p className="text-sm text-destructive">
          Could not load agents. {error}
        </p>
      )}
      <div className="overflow-hidden rounded-lg border">
        <div className="hidden grid-cols-[minmax(160px,2.4fr)_1fr_1.4fr_1.1fr] gap-3 bg-muted/40 px-4 py-2 text-xs text-muted-foreground sm:grid">
          <span>Task / repository</span>
          <span>Owner</span>
          <span>Workstation</span>
          <span>Ticket / PR</span>
        </div>
        {data && matches.length === 0 && (
          <p className="px-4 py-4 text-sm text-muted-foreground">
            {sessions.length
              ? "No live agents match these filters."
              : "No agents are live right now."}
          </p>
        )}
        <div className="[&>button:first-child]:border-t-0 sm:[&>button:first-child]:border-t">
          {matches.map((s) => (
            <button
              key={s.id}
              type="button"
              onClick={() => pick(s.id)}
              aria-current={s.id === sessionId ? "true" : undefined}
              className="grid w-full grid-cols-2 gap-2 border-t px-3 py-3 text-left text-sm hover:bg-muted/60 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none aria-[current=true]:bg-muted sm:grid-cols-[minmax(160px,2.4fr)_1fr_1.4fr_1.1fr] sm:gap-3 sm:px-4"
            >
              <span className="col-span-2 min-w-0 sm:col-span-1">
                <b className="block break-words">{s.task || s.id}</b>
                <small className="block text-muted-foreground">
                  {s.repo || "No repository"}
                </small>
              </span>
              <span
                className={cn(
                  "min-w-0 [overflow-wrap:anywhere] sm:[overflow-wrap:normal]",
                  !s.owner_known && "text-muted-foreground"
                )}
              >
                <Breakable text={ownerLabel(s)} />
              </span>
              <span className="min-w-0 break-words text-muted-foreground sm:text-foreground">
                {s.workstation || "Unknown workstation"}
              </span>
              <span className="col-span-2 font-mono text-xs sm:col-span-1">
                {refs(s)}
              </span>
            </button>
          ))}
        </div>
      </div>
      {sessionId && (
        <AgentPanel
          key={sessionId}
          sessionId={sessionId}
          onClose={() => pick(null)}
        />
      )}
    </div>
  )
}
