import { ChevronRight, Plus, Settings, Ticket, X } from "lucide-react"
import {
  type ReactNode,
  useCallback,
  useContext,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react"
import { useLocation, useNavigate, useParams } from "react-router"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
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
  apiErrorDetail,
  type AgentDetail,
  type AgentDirectory,
  type AgentMessage,
  type AgentSession,
  type DeliveryMode,
  type StartRequest,
  type TicketAssignment,
  type TicketExecution,
  type Workstation,
} from "@/lib/api/agents"
import { useDocumentTitle } from "@/lib/hooks"
import { cn } from "@/lib/utils"

import {
  ALL,
  PHASE_LABELS,
  PendingStartsContext,
  historyStarts,
  saveHistoryStarts,
  ago,
  buildGroups,
  groupOwnerValues,
  isMine,
  loadPrefs,
  matchesStatus,
  ownerLabel,
  ownerValue,
  requestErrorText,
  savePrefs,
  startBlockedReason,
  startErrorText,
  startPhase,
  statusWords,
  prReference,
  ticketErrorText,
  ticketRepositories,
  type AgentsPrefs,
  type Group,
  type StatusFilter,
} from "./agents-model"
import { PoolDialog } from "./agents-pool"

// The directory is live: it refreshes on this interval, so tickets, PRs,
// sessions that end and workstations that stop checking in show up without a
// reload. A start request in flight is checked more often.
const REFRESH_MS = 5000
const START_POLL_MS = 1000
const MAX_MESSAGE = 20000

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

interface FilterOption {
  value: string
  label: string
}

const STATUS_OPTIONS: FilterOption[] = [
  { value: "online", label: "Online" },
  { value: "inactive", label: "Inactive" },
]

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
  all = `All ${label.toLowerCase()}s`,
  value,
  options,
  onChange,
}: {
  label: string
  all?: string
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
          <SelectItem value={ALL}>{all}</SelectItem>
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

function TicketAssignmentInfo({
  assignment,
}: {
  assignment: TicketAssignment
}) {
  const pr = assignment.pr ? prReference(assignment.pr) : null
  return (
    <section
      aria-label="Ticket assignment"
      className="mt-3 space-y-1 rounded-md border px-3 py-2 text-sm"
    >
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="font-medium">Ticket assignment</h3>
        <Badge variant={assignment.stall_reason ? "destructive" : "secondary"}>
          {statusWords(assignment.status)}
        </Badge>
      </div>
      {pr && (
        <p className="break-words">
          Pull request:{" "}
          {pr.href ? (
            <a
              href={pr.href}
              target="_blank"
              rel="noreferrer noopener"
              className="text-primary underline"
            >
              {pr.label}
            </a>
          ) : (
            <span className="font-mono text-xs">{pr.label}</span>
          )}
        </p>
      )}
      {assignment.stall_reason && (
        <p className="break-words text-destructive">
          Stalled: {assignment.stall_reason}
        </p>
      )}
    </section>
  )
}

// The message panel for one agent, shown inside the agent dialog. The dialog
// supplies focus, Escape and the backdrop; this keeps history, permissions,
// interrupts and delivery status as they were.
function AgentPanel({
  sessionId,
  initialBody = "",
  notice,
  onClose,
}: {
  sessionId: string
  initialBody?: string
  notice?: string
  onClose: () => void
}) {
  const [detail, setDetail] = useState<AgentDetail | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [body, setBody] = useState(initialBody)
  const [mode, setMode] = useState<DeliveryMode>("queue")
  const [sending, setSending] = useState(false)
  const [sendError, setSendError] = useState<string | null>(null)
  const [offline, setOffline] = useState(false)
  // Sent history for an agent that is no longer live, kept apart from the live
  // detail so it shows even when the panel opened on an ended session.
  const [history, setHistory] = useState<AgentMessage[] | null>(null)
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
  const noMailbox = detail?.messaging === "unavailable"
  // Until offline history arrives, keep the messages already loaded.
  const messages =
    (offline ? (history ?? detail?.messages) : detail?.messages) ?? []
  return (
    <article aria-label="Agent details" className="min-w-0">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <DialogDescription className="text-xs">
            {detail
              ? `${ownerLabel(detail)} · ${detail.workstation || "Unknown workstation"}`
              : " "}
          </DialogDescription>
          <DialogTitle className="text-lg font-semibold tracking-tight break-words">
            {detail?.task || detail?.id || (offline ? sessionId : "Loading…")}
          </DialogTitle>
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
      {notice && (
        <p role="status" className="mt-3 rounded-md border px-3 py-2 text-sm">
          {notice}
        </p>
      )}
      {error && <p className="mt-3 text-sm text-destructive">{error}</p>}
      {detail && !offline && (
        <>
          <p className="mt-2 font-mono text-xs break-all text-muted-foreground">
            {[detail.repo || "No repository", refs(detail), detail.id].join(
              " / "
            )}
          </p>
          {detail.ticket_assignment && (
            <TicketAssignmentInfo assignment={detail.ticket_assignment} />
          )}
          {noMailbox && (
            <p className="mt-2">
              <Badge variant="secondary">Can't receive messages</Badge>
            </p>
          )}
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
                : noMailbox
                  ? sentence(detail.messaging_reason)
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

interface Draft {
  repository: string
  message: string
}

function focused(): HTMLElement | null {
  const el = document.activeElement
  return el instanceof HTMLElement && el !== document.body ? el : null
}

// Hand focus back to what opened a dialog, if it is still on the page.
function giveBack(e: Event, opener: { current: HTMLElement | null }) {
  if (opener.current?.isConnected) {
    e.preventDefault()
    opener.current.focus()
  }
  opener.current = null
}

const EMPTY_DRAFT: Draft = { repository: "", message: "" }

function without<T>(map: Record<string, T>, key: string): Record<string, T> {
  if (!(key in map)) return map
  const next = { ...map }
  delete next[key]
  return next
}

function inFlight(request: StartRequest | undefined): boolean {
  return request?.status === "pending" || request?.status === "claimed"
}

// The repository a draft names, if the workstation still offers it; else the
// only one on offer, so a single-repository workstation needs no choice.
function chosenRepository(workstation: Workstation, draft: Draft): string {
  const available = workstation.repositories.filter((r) => r.available)
  if (available.some((r) => r.key === draft.repository)) return draft.repository
  return available.length === 1 ? available[0].key : ""
}

function StartDialog({
  workstation,
  draft,
  request,
  error,
  sending,
  locked,
  conflict,
  missing,
  now,
  onDraft,
  onSend,
  onDismiss,
  onClose,
  onCloseAutoFocus,
}: {
  workstation: Workstation
  draft: Draft
  request: StartRequest | undefined
  error: string | undefined
  sending: boolean
  locked: boolean
  conflict: boolean
  missing: boolean
  now: number
  onDraft: (draft: Draft) => void
  onSend: (draft: Draft) => void
  onDismiss: () => void
  onClose: () => void
  onCloseAutoFocus: (event: Event) => void
}) {
  const repository = locked
    ? request?.repository || draft.repository
    : chosenRepository(workstation, draft)
  const busy = sending || inFlight(request)
  const phase = request ? startPhase(request, now) : null
  const blocked = workstation.can_start
    ? ""
    : startBlockedReason({
        key: "",
        kind: "registered",
        name: workstation.name,
        workstation,
        sessions: [],
      })
  const full = workstation.capacity?.free === 0
  const ready =
    !busy &&
    !conflict &&
    !blocked &&
    !full &&
    phase !== "unconfirmed" &&
    Boolean(repository) &&
    Boolean(draft.message.trim())
  const submit = (e: React.FormEvent) => {
    e.preventDefault()
    if (ready) onSend({ repository, message: draft.message })
  }
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent
        onCloseAutoFocus={onCloseAutoFocus}
        className="max-h-[calc(100dvh-2rem)] overflow-y-auto text-sm sm:max-w-lg"
      >
        <DialogHeader>
          <DialogTitle className="text-base">Start a session</DialogTitle>
          <DialogDescription>
            On <b className="text-foreground">{workstation.name}</b> · owned by{" "}
            <Breakable text={workstation.owner} />
          </DialogDescription>
        </DialogHeader>
        <form onSubmit={submit} className="space-y-3">
          <div className="space-y-1">
            <label htmlFor="start-repository" className="text-sm font-medium">
              Repository
            </label>
            <Select
              value={repository}
              onValueChange={(v) => onDraft({ ...draft, repository: v })}
              disabled={locked || workstation.repositories.length === 0}
            >
              <SelectTrigger
                id="start-repository"
                aria-label="Repository"
                className="w-full"
              >
                <SelectValue placeholder="Choose a repository" />
              </SelectTrigger>
              <SelectContent>
                {workstation.repositories.map((r) => (
                  <SelectItem key={r.key} value={r.key} disabled={!r.available}>
                    {r.label}
                    {!r.available &&
                      ` (unavailable${r.reason ? `: ${r.reason}` : ""})`}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            {workstation.repositories.length === 0 && !blocked && (
              <p className="text-xs text-muted-foreground">
                This workstation has not listed any repositories yet.
              </p>
            )}
            {workstation.repositories.some((r) => !r.available) && (
              <ul className="text-xs text-muted-foreground">
                {workstation.repositories
                  .filter((r) => !r.available)
                  .map((r) => (
                    <li key={r.key}>
                      {r.label} is unavailable{r.reason ? `: ${r.reason}` : "."}
                    </li>
                  ))}
              </ul>
            )}
          </div>
          <div className="space-y-1">
            <label htmlFor="start-message" className="text-sm font-medium">
              First message
            </label>
            <Textarea
              id="start-message"
              value={draft.message}
              onChange={(e) => onDraft({ ...draft, message: e.target.value })}
              placeholder="What should the new session work on?"
              disabled={locked}
              maxLength={MAX_MESSAGE}
              required
              className="min-h-28"
            />
          </div>
          <div aria-live="polite" className="space-y-1 text-sm">
            {blocked && <p className="text-destructive">{blocked}</p>}
            {!blocked && full && (
              <p className="text-destructive">
                The workstation has no free session slot right now.
              </p>
            )}
            {sending && !request && <p>Checking start request…</p>}
            {phase === "starting" && (
              <p>Starting. The workstation is launching the session…</p>
            )}
            {phase === "awaiting" && (
              <p>
                Awaiting confirmation from the workstation. You can close this:
                the same request is still being checked, and it is never sent
                twice.
              </p>
            )}
            {phase === "unconfirmed" && (
              <p className="text-destructive">
                Not confirmed. The workstation took the request but never
                reported back, and Source will not send it again. Check the
                workstation before you start another session.
              </p>
            )}
            {error && (
              <p role="alert" className="text-destructive">
                {error}
              </p>
            )}
          </div>
          <DialogFooter>
            {(phase === "unconfirmed" || conflict || missing) && (
              <Button type="button" variant="outline" onClick={onDismiss}>
                Dismiss this request
              </Button>
            )}
            <Button type="button" variant="outline" onClick={onClose}>
              Close
            </Button>
            <Button type="submit" disabled={!ready}>
              {busy ? "Starting…" : "Send"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}

// Per-repository ticket execution for one workstation. One change at a time
// per workstation, since each reply carries the whole setting.
function TicketDialog({
  workstation,
  saving,
  error,
  onChange,
  onClose,
  onCloseAutoFocus,
}: {
  workstation: Workstation
  // The repository being changed, if any.
  saving: string | undefined
  error: string | undefined
  onChange: (repository: string, enabled: boolean) => void
  onClose: () => void
  onCloseAutoFocus: (event: Event) => void
}) {
  const execution = workstation.ticket_execution
  const repositories = ticketRepositories(workstation)
  const canEnable = Boolean(execution?.can_enable)
  const canRevoke = Boolean(execution?.can_revoke)
  const alwaysOn = Boolean(execution?.always_on)
  // A dedicated workstation has no switch, so it is off only for this reason.
  const ownerRefused = workstation.dedicated && !alwaysOn
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent
        onCloseAutoFocus={onCloseAutoFocus}
        className="max-h-[calc(100dvh-2rem)] overflow-y-auto text-sm sm:max-w-lg"
      >
        <DialogHeader>
          <DialogTitle className="text-base">Ticket execution</DialogTitle>
          <DialogDescription>
            On <b className="text-foreground">{workstation.name}</b> · owned by{" "}
            <Breakable text={workstation.owner} />
          </DialogDescription>
        </DialogHeader>
        {alwaysOn ? (
          <p className="rounded-lg border p-3 text-sm">
            Dedicated pool, always takes tickets
          </p>
        ) : ownerRefused ? (
          <p className="rounded-lg border p-3 text-sm">
            Dedicated pool, but it takes no tickets: its owner has no account
            here and is not a verified shared machine.
          </p>
        ) : (
          <p className="text-muted-foreground">
            The ticket dispatcher may start sessions on this workstation only
            for repositories enabled here. Every repository is off until
            enabled.
          </p>
        )}
        {repositories.length === 0 ? (
          <p className="text-muted-foreground">
            {alwaysOn
              ? "This workstation has not listed any repository set up for tickets."
              : "This workstation has not listed any repositories you can see."}
          </p>
        ) : (
          <ul aria-label="Repositories" className="divide-y rounded-md border">
            {repositories.map((r) => {
              const allowed = r.enabled ? canRevoke : canEnable
              const busy = saving === r.key
              return (
                <li
                  key={r.key}
                  className="flex flex-wrap items-center gap-2 px-3 py-2"
                >
                  <span className="min-w-0 flex-1 font-mono text-xs break-all">
                    {r.label}
                  </span>
                  <Badge variant={r.enabled ? "secondary" : "outline"}>
                    {alwaysOn ? "Always on" : r.enabled ? "Enabled" : "Off"}
                  </Badge>
                  {allowed && (
                    <Button
                      type="button"
                      size="sm"
                      variant={r.enabled ? "outline" : "default"}
                      aria-label={`${r.enabled ? "Revoke" : "Enable"} ticket execution for ${r.label}`}
                      disabled={Boolean(saving)}
                      onClick={() => onChange(r.key, !r.enabled)}
                    >
                      {busy ? "Saving…" : r.enabled ? "Revoke" : "Enable"}
                    </Button>
                  )}
                </li>
              )
            })}
          </ul>
        )}
        <div aria-live="polite" className="space-y-1">
          {!workstation.dedicated && !canEnable && !canRevoke && (
            <p className="text-muted-foreground">
              You can view this setting but not change it.
            </p>
          )}
          {canRevoke && !canEnable && (
            <p className="text-muted-foreground">
              You can revoke ticket execution here but not enable it.
            </p>
          )}
          {error && (
            <p role="alert" className="text-destructive">
              {error}
            </p>
          )}
        </div>
        <DialogFooter>
          <Button type="button" variant="outline" onClick={onClose}>
            Close
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

function groupStatus(group: Group, now: number) {
  const w = group.workstation
  if (!w) return { label: "Unverified", variant: "outline" as const, note: "" }
  if (w.status === "inactive") {
    return {
      label: "Inactive",
      variant: "outline" as const,
      note: w.last_seen_at
        ? `Last contact ${ago(now - w.last_seen_at)}`
        : "Never connected",
    }
  }
  return group.sessions.length
    ? { label: "Online", variant: "secondary" as const, note: "" }
    : { label: "Idle", variant: "secondary" as const, note: "" }
}

/** A server reason as a sentence: capitalized, with a final period. */
function sentence(text: string): string {
  const t = text.trim()
  if (!t) return "This agent can't receive messages."
  return `${t[0].toUpperCase()}${t.slice(1)}${t.endsWith(".") ? "" : "."}`
}

function AgentRow({
  session,
  current,
  highlighted,
  onPick,
}: {
  session: AgentSession
  current: boolean
  highlighted: boolean
  onPick: (id: string) => void
}) {
  return (
    <button
      type="button"
      data-agent-row={session.id}
      data-highlight={highlighted ? "true" : undefined}
      onClick={() => onPick(session.id)}
      aria-current={current ? "true" : undefined}
      className="grid w-full grid-cols-2 gap-2 border-t px-3 py-3 text-left text-sm hover:bg-muted/60 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none focus-visible:ring-inset aria-[current=true]:bg-muted data-[highlight=true]:bg-primary/10 data-[highlight=true]:ring-2 data-[highlight=true]:ring-primary data-[highlight=true]:ring-inset sm:grid-cols-[minmax(160px,2.4fr)_1.2fr_1.1fr] sm:gap-3 sm:px-4"
    >
      <span className="col-span-2 min-w-0 sm:col-span-1">
        <b className="block break-words">{session.task || session.id}</b>
        <small className="block text-muted-foreground">
          {session.repo || "No repository"}
        </small>
        {highlighted && (
          <small className="block font-medium text-primary">New session</small>
        )}
        {session.messaging === "unavailable" && (
          <small
            className="block text-muted-foreground"
            title={session.messaging_reason}
          >
            Can't receive messages
          </small>
        )}
      </span>
      <span
        className={cn(
          "min-w-0 [overflow-wrap:anywhere] sm:[overflow-wrap:normal]",
          !session.owner_known && "text-muted-foreground"
        )}
      >
        <Breakable text={ownerLabel(session)} />
      </span>
      <span className="min-w-0 font-mono text-xs break-words">
        {refs(session)}
      </span>
    </button>
  )
}

function WorkstationGroup({
  group,
  open,
  sessions,
  now,
  request,
  failed,
  selected,
  revealed,
  onToggle,
  onStart,
  onTickets,
  onManage,
  onPick,
}: {
  group: Group
  open: boolean
  // The group's sessions that pass the filters.
  sessions: AgentSession[]
  now: number
  request: StartRequest | undefined
  failed: boolean
  selected: string | undefined
  revealed: string | null
  onToggle: () => void
  onStart: () => void
  onTickets: () => void
  onManage: () => void
  onPick: (id: string) => void
}) {
  const panelId = useId()
  const reasonId = useId()
  const status = groupStatus(group, now)
  const blocked = startBlockedReason(group)
  const total = group.sessions.length
  const count =
    sessions.length === total
      ? `${total} ${total === 1 ? "agent" : "agents"}`
      : `${sessions.length} of ${total} agents`
  const w = group.workstation
  const execution = w?.ticket_execution
  const enabledCount = execution?.repositories.length ?? 0
  const ticketSummary = execution?.always_on
    ? "Dedicated pool, always takes tickets"
    : enabledCount
      ? `Ticket execution on for ${enabledCount} ${enabledCount === 1 ? "repository" : "repositories"}`
      : "Ticket execution off"
  return (
    <section
      data-group={group.key}
      aria-label={`Workstation ${group.name}`}
      className="overflow-hidden rounded-lg border"
    >
      <div className="flex items-center gap-1 bg-muted/40 px-1.5 py-1.5 sm:gap-2 sm:px-2">
        <button
          type="button"
          aria-expanded={open}
          aria-controls={panelId}
          onClick={onToggle}
          className="flex min-w-0 flex-1 flex-wrap items-center gap-x-3 gap-y-1 rounded-md px-1.5 py-1.5 text-left hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
        >
          <ChevronRight
            aria-hidden
            className={cn(
              "size-4 shrink-0 text-muted-foreground transition-transform",
              open && "rotate-90"
            )}
          />
          <span className="min-w-0 flex-1 basis-40">
            <b className="block text-sm break-words">{group.name}</b>
            <small className="block text-xs [overflow-wrap:anywhere] text-muted-foreground">
              {w ? (
                <Breakable text={w.owner} />
              ) : group.kind === "reported" ? (
                "Name reported by its sessions"
              ) : (
                "Sessions that reported no workstation"
              )}
            </small>
          </span>
          <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
            {request && (
              <Badge
                variant={
                  request.status === "unconfirmed" ? "destructive" : "default"
                }
              >
                {PHASE_LABELS[startPhase(request, now)]}
              </Badge>
            )}
            {failed && !request && (
              <Badge variant="destructive">Start failed</Badge>
            )}
            <Badge variant={status.variant}>{status.label}</Badge>
            {(execution?.always_on || enabledCount > 0) && (
              <Badge variant="outline">Takes tickets</Badge>
            )}
            {status.note && (
              <span
                className="text-xs text-muted-foreground"
                title={
                  w?.last_seen_at
                    ? new Date(w.last_seen_at * 1000).toLocaleString()
                    : undefined
                }
              >
                {status.note}
              </span>
            )}
            <span className="text-xs text-muted-foreground tabular-nums">
              {count}
            </span>
          </span>
        </button>
        <Button
          type="button"
          variant="outline"
          size="icon"
          aria-label={`Start a session on ${group.name}`}
          aria-disabled={blocked ? "true" : undefined}
          aria-describedby={blocked ? reasonId : undefined}
          title={blocked || "Start a session"}
          onClick={() => {
            if (!blocked) onStart()
          }}
          className={cn("shrink-0", blocked && "cursor-not-allowed opacity-50")}
        >
          <Plus />
        </Button>
        {w?.can_manage && (
          <Button
            type="button"
            variant="outline"
            size="icon"
            aria-label={`Accounts and reserve on ${group.name}`}
            title="Accounts and reserve"
            onClick={onManage}
            className="shrink-0"
          >
            <Settings />
          </Button>
        )}
        {execution && (
          <Button
            type="button"
            variant="outline"
            size="icon"
            aria-label={`Ticket execution on ${group.name}`}
            title={ticketSummary}
            onClick={onTickets}
            className="shrink-0"
          >
            <Ticket />
          </Button>
        )}
        {blocked && (
          <span id={reasonId} className="sr-only">
            {blocked}
          </span>
        )}
      </div>
      {open && (
        <div id={panelId}>
          {sessions.map((s) => (
            <AgentRow
              key={s.id}
              session={s}
              current={s.id === selected}
              highlighted={s.id === revealed}
              onPick={onPick}
            />
          ))}
          {sessions.length === 0 && (
            <p className="border-t px-4 py-3 text-sm text-muted-foreground">
              {total
                ? "No agents here match these filters."
                : w?.status === "inactive"
                  ? "No agents. This workstation is not checking in."
                  : "No agents are running on this workstation."}
            </p>
          )}
          {blocked && (
            <p className="border-t px-4 py-2 text-xs text-muted-foreground">
              {blocked}
            </p>
          )}
        </div>
      )}
    </section>
  )
}

export function PendingStartsProvider({ children }: { children: ReactNode }) {
  const pending = useState(historyStarts)
  const [starts] = pending
  const { key } = useLocation()
  // A reload can happen on any dashboard entry, including another sidebar page.
  useLayoutEffect(() => {
    saveHistoryStarts(starts)
  }, [key, starts])
  return (
    <PendingStartsContext.Provider value={pending}>
      {children}
    </PendingStartsContext.Provider>
  )
}

export function AgentsPage() {
  useDocumentTitle("Agents")
  const { sessionId } = useParams()
  const navigate = useNavigate()
  const [data, setData] = useState<AgentDirectory | null>(null)
  const [error, setError] = useState<string | null>(null)
  const pending = useContext(PendingStartsContext)
  if (!pending) throw new Error("AgentsPage requires PendingStartsProvider")
  const [startsOnMount, setPending] = pending
  const [prefs, setPrefs] = useState(() => loadPrefs(startsOnMount))
  useLayoutEffect(() => {
    setPending(savePrefs(prefs))
  }, [prefs, setPending])

  // Starting a session. Drafts and errors are kept per workstation, so closing
  // the dialog or a failed start never loses what was typed.
  const [dialogFor, setDialogFor] = useState<string | null>(null)
  const [drafts, setDrafts] = useState<Record<string, Draft>>({})
  const [requests, setRequests] = useState<Record<string, StartRequest>>({})
  const [startErrors, setStartErrors] = useState<Record<string, string>>({})
  const [sending, setSending] = useState<Record<string, boolean>>({})
  // The new agent to show and mark, even where a filter would hide it.
  const [revealed, setRevealed] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [prefill, setPrefill] = useState<{ id: string; body: string } | null>(
    null
  )
  // Track a client key before POST, then the server ID once known. A
  // missing client key may be retried, but only under that same key.
  const tracked = useRef(prefs.starts)
  const checking = useRef(new Map<string, symbol>())
  // Only a client-key 404 sets an entry. Without the original payload the
  // user can ask Source to retire an unused key, but cannot replay it.
  const [retryable, setRetryable] = useState<Partial<Record<string, boolean>>>(
    {}
  )
  // An immutable payload for same-key retries. Never persist prompt text.
  const submitted = useRef(new Map<string, Draft>())

  // Ticket execution, by workstation id. A change's reply is shown until a
  // directory load that began after it, so an older load never undoes it.
  const [ticketsFor, setTicketsFor] = useState<string | null>(null)
  const [ticketSaving, setTicketSaving] = useState<Record<string, string>>({})
  const [ticketErrors, setTicketErrors] = useState<Record<string, string>>({})
  const [ticketChanges, setTicketChanges] = useState<
    Record<string, { value: TicketExecution; at: number }>
  >({})
  const changes = useRef(0)
  // The workstation whose accounts and reserve are open.
  const [poolFor, setPoolFor] = useState<string | null>(null)

  const load = useCallback(() => {
    const at = changes.current
    agentsApi
      .listAgents()
      .then((d) => {
        setData(d)
        setError(null)
        setTicketChanges((c) => {
          const kept = Object.entries(c).filter(([, v]) => v.at > at)
          return kept.length === Object.keys(c).length
            ? c
            : Object.fromEntries(kept)
        })
      })
      .catch((e: Error) => setError(e.message))
  }, [])
  useEffect(load, [load])
  useInterval(load, REFRESH_MS)

  // What had focus when each dialog opened. The dialogs open from state and a
  // route, not from a trigger element, so focus is handed back here on close.
  const startOpener = useRef<HTMLElement | null>(null)
  const agentOpener = useRef<HTMLElement | null>(null)
  const returnToStartOpener = useCallback(
    (e: Event) => giveBack(e, startOpener),
    []
  )
  const returnToAgentOpener = useCallback(
    (e: Event) => giveBack(e, agentOpener),
    []
  )

  const pick = useCallback(
    (id: string | null) => {
      if (id) agentOpener.current = focused()
      navigate(id ? `/agents/${encodeURIComponent(id)}` : "/agents")
    },
    [navigate]
  )

  const forget = useCallback((workstationId: string) => {
    submitted.current.delete(workstationId)
    tracked.current = without(tracked.current, workstationId)
    setRetryable((r) => without(r, workstationId))
    setRequests((r) => without(r, workstationId))
    setPrefs((p) => ({ ...p, starts: without(p.starts, workstationId) }))
  }, [])

  // Apply what the server says about a start request, from Send or from a check.
  const settle = useCallback(
    (workstationId: string, request: StartRequest) => {
      setStartErrors((e) => without(e, workstationId))
      const { status } = request
      if (
        status === "pending" ||
        status === "claimed" ||
        status === "unconfirmed"
      ) {
        setRetryable((r) => without(r, workstationId))
        tracked.current = { ...tracked.current, [workstationId]: request.id }
        setRequests((r) => ({ ...r, [workstationId]: request }))
        setPrefs((p) =>
          p.starts[workstationId] === request.id
            ? p
            : { ...p, starts: { ...p.starts, [workstationId]: request.id } }
        )
        return
      }
      const message = submitted.current.get(workstationId)?.message ?? ""
      forget(workstationId)
      if (status === "expired" && request.code === "dismissed") return
      if (status === "started" || status === "partial") {
        setDrafts((d) => without(d, workstationId))
        setDialogFor((d) => (d === workstationId ? null : d))
        setPrefs((p) => ({
          ...p,
          open: { ...p.open, [`ws:${workstationId}`]: true },
        }))
        setRevealed(request.session_id)
        load()
        if (status === "partial") {
          // The session exists, so sending again would start a second one.
          // Open it with the message ready to send instead.
          setNotice(
            message
              ? "The session started, but its first message was not delivered. The message is ready to send in the agent's dialog."
              : "The session started, but its first message was not delivered. Enter the message again in the agent's dialog."
          )
          setPrefill({ id: request.session_id, body: message })
          pick(request.session_id)
        } else {
          setNotice(null)
        }
      } else {
        setStartErrors((e) => ({
          ...e,
          [workstationId]: requestErrorText(request),
        }))
      }
    },
    [forget, load, pick]
  )

  const check = useCallback(
    (workstationId: string, id: string, dismissMissing = false) => {
      if (
        id.startsWith("conflict:") ||
        (!dismissMissing && checking.current.has(id)) ||
        tracked.current[workstationId] !== id
      )
        return
      const token = Symbol()
      checking.current.set(id, token)
      const current = () =>
        checking.current.get(id) === token &&
        tracked.current[workstationId] === id
      // Dismissal supersedes an outstanding lookup. Only Source can tell
      // whether a delayed POST won the race or its key is now retired.
      const result = dismissMissing
        ? agentsApi.dismissMissingStart(
            workstationId,
            id.slice("client:".length)
          )
        : agentsApi.getStart(id)
      result
        .then((request) => {
          // Ignore late replies after explicit dismissal or a new start.
          if (current()) settle(workstationId, request)
        })
        .catch((e: unknown) => {
          if (!current()) return
          if (!dismissMissing && apiErrorDetail(e).status === 404) {
            if (!id.startsWith("client:")) {
              forget(workstationId)
              return
            }
            // A slow POST might still arrive after this lookup.
            // Only a retained payload can be replayed under the same key.
            const canRetry = submitted.current.has(workstationId)
            setRetryable((r) => ({ ...r, [workstationId]: canRetry }))
            setStartErrors((errors) => ({
              ...errors,
              [workstationId]: canRetry
                ? "Source has no record of this start yet. We’ll keep checking. You can retry the same request. It will not start twice."
                : "Source has no record of this start yet. We’ll keep checking. The original request may still arrive. Check the workstation before dismissing. Source will only dismiss a request it has not accepted.",
            }))
          } else {
            setStartErrors((errors) => ({
              ...errors,
              [workstationId]:
                "Could not check this start. Source will keep checking the same request.",
            }))
          }
        })
        .finally(() => {
          if (checking.current.get(id) === token) checking.current.delete(id)
        })
    },
    [forget, settle]
  )

  // After a reload, pick up the requests that were still in flight.
  const restored = useRef(false)
  useEffect(() => {
    if (restored.current) return
    restored.current = true
    for (const [workstationId, id] of Object.entries(prefs.starts)) {
      check(workstationId, id)
    }
  }, [check, prefs.starts])

  const ticks = useRef(0)
  useInterval(() => {
    ticks.current += 1
    for (const [workstationId, id] of Object.entries(prefs.starts)) {
      if (sending[workstationId]) continue
      if (
        requests[workstationId]?.status === "unconfirmed" &&
        ticks.current % 5
      )
        continue
      check(workstationId, id)
    }
  }, START_POLL_MS)

  const send = useCallback(
    async (workstationId: string, draft: Draft) => {
      const previous = tracked.current[workstationId]
      if (previous && !retryable[workstationId]) return
      const payload = previous
        ? submitted.current.get(workstationId)
        : { ...draft, message: draft.message.trim() }
      if (!payload) return
      submitted.current.set(workstationId, payload)
      const id = previous ?? `client:${newMessageId()}`
      const starts = { ...tracked.current, [workstationId]: id }
      // A React effect could run after navigation or a lost reply.
      const fallback = savePrefs({ ...prefs, starts })
      saveHistoryStarts(fallback)
      setPending(fallback)
      // A retry supersedes any concurrent lookup of the same key. A late
      // 404 must not re-enable Send while this POST is in progress.
      checking.current.delete(id)
      tracked.current = starts
      setPrefs((p) => ({ ...p, starts }))
      setRetryable((r) => without(r, workstationId))
      setDrafts((d) => ({ ...d, [workstationId]: draft }))
      setSending((s) => ({ ...s, [workstationId]: true }))
      setStartErrors((e) => without(e, workstationId))
      try {
        const request = await agentsApi.startSession(workstationId, {
          repository: payload.repository,
          message: payload.message,
          request_id: id.slice("client:".length),
        })
        if (tracked.current[workstationId] === id)
          settle(workstationId, request)
      } catch (e) {
        if (tracked.current[workstationId] !== id) return
        const detail = apiErrorDetail(e)
        if (detail.status >= 400 && detail.status < 500) {
          if (detail.code === "request_id_reused") {
            // This key identifies a different payload. Never adopt its session
            // or prefill our draft, including after a refresh.
            const conflict = "conflict:" + id
            tracked.current = { ...tracked.current, [workstationId]: conflict }
            setPrefs((p) => ({
              ...p,
              starts: { ...p.starts, [workstationId]: conflict },
            }))
          } else {
            forget(workstationId)
          }
          setStartErrors((errors) => ({
            ...errors,
            [workstationId]: startErrorText(detail.code, detail.message),
          }))
        } else {
          check(workstationId, id)
        }
      } finally {
        setSending((s) => without(s, workstationId))
      }
    },
    [check, forget, prefs, retryable, setPending, settle]
  )

  const changeTickets = useCallback(
    async (workstationId: string, repository: string, enabled: boolean) => {
      setTicketSaving((s) => ({ ...s, [workstationId]: repository }))
      setTicketErrors((e) => without(e, workstationId))
      try {
        const value = await agentsApi.setTicketExecution(workstationId, {
          repository,
          enabled,
        })
        changes.current += 1
        const at = changes.current
        setTicketChanges((c) => ({ ...c, [workstationId]: { value, at } }))
      } catch (e) {
        const detail = apiErrorDetail(e)
        setTicketErrors((errors) => ({
          ...errors,
          [workstationId]: ticketErrorText(
            detail.status,
            detail.message,
            enabled
          ),
        }))
      } finally {
        setTicketSaving((s) => without(s, workstationId))
      }
    },
    []
  )

  const workstations = useMemo(
    () =>
      (data?.workstations ?? []).map((w) =>
        ticketChanges[w.id]
          ? { ...w, ticket_execution: ticketChanges[w.id].value }
          : w
      ),
    [data, ticketChanges]
  )
  const sessions = useMemo(() => data?.items ?? [], [data])
  const groups = useMemo(
    () => buildGroups(workstations, sessions),
    [workstations, sessions]
  )
  const owners = useMemo(() => {
    const byValue = new Map<string, string>()
    for (const s of sessions) byValue.set(ownerValue(s), ownerLabel(s))
    for (const w of data?.workstations ?? []) {
      byValue.set(`owner:${w.owner}`, w.owner)
    }
    return [...byValue]
      .map(([value, label]) => ({ value, label }))
      .sort(
        (a, b) =>
          a.label.localeCompare(b.label) || a.value.localeCompare(b.value)
      )
  }, [sessions, data])
  const boxes = useMemo(() => {
    const names = new Map<string, number>()
    for (const g of groups) names.set(g.name, (names.get(g.name) ?? 0) + 1)
    return groups.map((g) => ({
      value: g.key,
      // Two workstations with one name are told apart by their owner.
      label:
        (names.get(g.name) ?? 0) > 1
          ? `${g.name} (${g.workstation ? g.workstation.owner : "unverified"})`
          : g.name,
    }))
  }, [groups])
  // A saved filter whose option is gone (its last agent ended) shows everything
  // rather than an empty page; the saved value comes back with the option.
  const owner = owners.some((o) => o.value === prefs.owner) ? prefs.owner : ALL
  const box = boxes.some((b) => b.value === prefs.box) ? prefs.box : ALL

  const shown = groups
    .map((group) => {
      const holdsRevealed = group.sessions.some((s) => s.id === revealed)
      const visible = group.sessions.filter(
        (s) => s.id === revealed || owner === ALL || ownerValue(s) === owner
      )
      const matches =
        matchesStatus(group, prefs.status) &&
        (box === ALL || group.key === box) &&
        (owner === ALL || groupOwnerValues(group).has(owner))
      return { group, visible, show: matches || holdsRevealed }
    })
    .filter((g) => g.show)
  const shownAgents = shown.reduce((n, g) => n + g.visible.length, 0)

  // Bring the new agent into view once, when it first appears in the list.
  const scrolled = useRef<string | null>(null)
  useEffect(() => {
    if (!revealed || scrolled.current === revealed) return
    const row = [
      ...document.querySelectorAll<HTMLElement>("[data-agent-row]"),
    ].find((el) => el.dataset.agentRow === revealed)
    if (!row) return
    scrolled.current = revealed
    row.scrollIntoView?.({ block: "nearest" })
  })

  const changeFilter = (change: Partial<AgentsPrefs>) => {
    setPrefs((p) => ({ ...p, ...change }))
    setRevealed(null)
    if (sessionId) pick(null)
  }
  const me = data?.me ?? ""
  const now = data?.now ?? 0
  const dialogWorkstation = workstations.find((w) => w.id === dialogFor)
  const ticketWorkstation = workstations.find(
    (w) => w.id === ticketsFor && w.ticket_execution
  )
  // It closes if the viewer loses the right to manage the workstation.
  const poolWorkstation = workstations.find(
    (w) => w.id === poolFor && w.can_manage
  )
  const registered = groups.filter((g) => g.workstation).length
  const waiting =
    revealed && data && !sessions.some((s) => s.id === revealed)
      ? "The session started. It appears here as soon as it registers."
      : null

  return (
    <div className="mx-auto max-w-[1450px] space-y-5 p-4 sm:p-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Agents</h1>
        <p
          className="text-sm text-emerald-700 dark:text-emerald-300"
          aria-live="polite"
        >
          {data
            ? `● ${shownAgents} of ${sessions.length} live agents · ${registered} ${registered === 1 ? "workstation" : "workstations"}`
            : " "}
        </p>
      </div>
      <div className="flex flex-wrap items-end gap-3">
        <FilterSelect
          label="Owner"
          value={owner}
          options={owners}
          onChange={(v) => changeFilter({ owner: v })}
        />
        <FilterSelect
          label="Workstation"
          value={box}
          options={boxes}
          onChange={(v) => changeFilter({ box: v })}
        />
        <FilterSelect
          label="Status"
          all="All"
          value={prefs.status}
          options={STATUS_OPTIONS}
          onChange={(v) => changeFilter({ status: v as StatusFilter })}
        />
      </div>
      {error && (
        <p className="text-sm text-destructive">
          Could not load agents. {error}
        </p>
      )}
      {(notice || waiting) && (
        <p role="status" className="rounded-md border px-3 py-2 text-sm">
          {notice || waiting}
        </p>
      )}
      {data && shown.length === 0 && (
        <div className="flex flex-wrap items-center gap-3 rounded-lg border px-4 py-4 text-sm text-muted-foreground">
          <p>
            {!groups.length
              ? "No workstations are registered and no agents are live right now."
              : prefs.status === ALL
                ? "No workstations or agents match these filters."
                : owner === ALL && box === ALL
                  ? `No workstations are ${prefs.status}.`
                  : `No ${prefs.status} workstations match these filters.`}
          </p>
          {groups.length > 0 && prefs.status !== ALL && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => changeFilter({ status: ALL })}
            >
              Show all statuses
            </Button>
          )}
        </div>
      )}
      <div className="space-y-3">
        {shown.map(({ group, visible }) => {
          const id = group.workstation?.id
          return (
            <WorkstationGroup
              key={group.key}
              group={group}
              sessions={visible}
              // The viewer's own choice wins; otherwise their own groups open.
              open={prefs.open[group.key] ?? isMine(group, me)}
              now={now}
              request={id ? requests[id] : undefined}
              failed={Boolean(id && startErrors[id] && !prefs.starts[id])}
              selected={sessionId}
              revealed={revealed}
              onToggle={() =>
                setPrefs((p) => ({
                  ...p,
                  open: {
                    ...p.open,
                    [group.key]: !(p.open[group.key] ?? isMine(group, me)),
                  },
                }))
              }
              onStart={() => {
                if (!id) return
                startOpener.current = focused()
                setDialogFor(id)
              }}
              onTickets={() => {
                if (!id) return
                startOpener.current = focused()
                setTicketsFor(id)
              }}
              onManage={() => {
                if (!id) return
                startOpener.current = focused()
                setPoolFor(id)
              }}
              onPick={pick}
            />
          )
        })}
      </div>
      {dialogFor && dialogWorkstation && (
        <StartDialog
          workstation={dialogWorkstation}
          draft={drafts[dialogFor] ?? EMPTY_DRAFT}
          request={requests[dialogFor]}
          locked={Boolean(prefs.starts[dialogFor])}
          conflict={Boolean(prefs.starts[dialogFor]?.startsWith("conflict:"))}
          missing={retryable[dialogFor] === false}
          error={
            prefs.starts[dialogFor]?.startsWith("conflict:")
              ? startErrorText("request_id_reused", "")
              : startErrors[dialogFor]
          }
          sending={Boolean(
            prefs.starts[dialogFor] &&
            !prefs.starts[dialogFor].startsWith("conflict:") &&
            !requests[dialogFor] &&
            !retryable[dialogFor]
          )}
          now={now}
          onDraft={(draft) => setDrafts((d) => ({ ...d, [dialogFor]: draft }))}
          onSend={(draft) => void send(dialogFor, draft)}
          onDismiss={() => {
            const id = prefs.starts[dialogFor]
            if (tracked.current[dialogFor] !== id) return
            if (id?.startsWith("client:") && retryable[dialogFor] === false) {
              setRetryable((r) => without(r, dialogFor))
              check(dialogFor, id, true)
            } else if (
              id?.startsWith("conflict:") ||
              requests[dialogFor]?.status === "unconfirmed"
            ) {
              forget(dialogFor)
              setStartErrors((e) => without(e, dialogFor))
            }
          }}
          onClose={() => setDialogFor(null)}
          onCloseAutoFocus={returnToStartOpener}
        />
      )}
      {ticketsFor && ticketWorkstation && (
        <TicketDialog
          workstation={ticketWorkstation}
          saving={ticketSaving[ticketsFor]}
          error={ticketErrors[ticketsFor]}
          onChange={(repository, enabled) =>
            void changeTickets(ticketsFor, repository, enabled)
          }
          onClose={() => {
            setTicketErrors((e) => without(e, ticketsFor))
            setTicketsFor(null)
          }}
          onCloseAutoFocus={returnToStartOpener}
        />
      )}
      {poolWorkstation && (
        <PoolDialog
          key={poolWorkstation.id}
          workstation={poolWorkstation}
          onClose={() => setPoolFor(null)}
          onCloseAutoFocus={returnToStartOpener}
        />
      )}
      <Dialog
        open={Boolean(sessionId)}
        onOpenChange={(open) => {
          if (!open) pick(null)
        }}
      >
        <DialogContent
          showCloseButton={false}
          onCloseAutoFocus={returnToAgentOpener}
          className="max-h-[calc(100dvh-2rem)] overflow-y-auto p-4 text-sm sm:max-w-2xl sm:p-5"
        >
          {sessionId && (
            <AgentPanel
              key={sessionId}
              sessionId={sessionId}
              initialBody={prefill?.id === sessionId ? prefill.body : ""}
              notice={prefill?.id === sessionId && notice ? notice : undefined}
              onClose={() => pick(null)}
            />
          )}
        </DialogContent>
      </Dialog>
    </div>
  )
}
