import { useState } from "react"
import { Link } from "react-router"

import { Button } from "@/components/ui/button"
import { Card } from "@/components/ui/card"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { registryApi, type HeldScope, type RegistryDetail, type RegistryObject } from "@/lib/api/registry"
import { useAuth } from "@/lib/auth"
import {
  type DecisionPreview,
  PENDING_SUMMARY,
  SCOPE_LABELS,
  STATUS_LABELS,
  decidedAt,
  decisionDate,
  plainTitle,
  shortRepo,
  titlePending,
} from "@/lib/decision-format"
import { decisionPath, zoomPath } from "@/lib/decision-links"
import { useAsync } from "@/lib/hooks"
import { cn } from "@/lib/utils"
import { ROBOT, whoOf } from "@/lib/who"
import { withBase } from "@/lib/base-path"

import { ScopeQuestion } from "./scope-question"

// The one decision detail panel (fork-owned; see FORK.md). The Decisions page
// shows it beside its list and the Work page slides it in over a ticket, so
// both show the same record the same way, with the same actions and link.

/** A decision's title, marked as a placeholder while no plain title is written. */
export function DecisionTitle({ obj, className }: { obj: RegistryObject; className?: string }) {
  const pending = titlePending(obj)
  return (
    <span className={cn(pending && "font-normal text-muted-foreground italic", className)}>
      {plainTitle(obj)}
    </span>
  )
}

const PILL = "inline-flex items-center whitespace-nowrap rounded-md px-2 py-0.5 text-[11px] font-medium"
const PILL_STYLES: Record<string, string> = {
  neutral: "bg-muted text-foreground",
  ok: "bg-green-100 text-green-700 dark:bg-green-950 dark:text-green-400",
  old: "bg-zinc-200 text-zinc-600 dark:bg-zinc-800 dark:text-zinc-400",
}

function Pill({ tone, children }: { tone: keyof typeof PILL_STYLES; children: React.ReactNode }) {
  return <span className={cn(PILL, PILL_STYLES[tone])}>{children}</span>
}

export function StatusPill({ status }: { status: string }) {
  const tone = status === "recorded" ? "ok" : "old"
  return <Pill tone={tone}>{STATUS_LABELS[status] ?? status}</Pill>
}

export function ScopePill({ scope }: { scope: string }) {
  return <Pill tone="neutral">{SCOPE_LABELS[scope] ?? scope}</Pill>
}

/** Corrects who a decision is for. It saves only on the button, because leaving
 *  Personal shows the decision to everyone. */
function ScopeControl({
  obj,
  busy,
  onSave,
}: {
  obj: RegistryObject
  busy: boolean
  onSave: (scope: string) => void
}) {
  const [scope, setScope] = useState(obj.scope)
  return (
    <>
      <SectionTitle>Scope</SectionTitle>
      <div className="flex flex-wrap items-center gap-2">
        <Select value={scope} onValueChange={setScope}>
          <SelectTrigger aria-label="Decision scope" className="min-w-40">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {Object.entries(SCOPE_LABELS).map(([value, label]) => (
              <SelectItem key={value} value={value} disabled={value === "repo" && !obj.repo}>
                {label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Button size="sm" variant="outline" disabled={busy || scope === obj.scope} onClick={() => onSave(scope)}>
          Change scope
        </Button>
      </div>
      <p className="mt-1.5 text-xs text-muted-foreground">
        A Personal decision is visible to its owner, their agents, and admins signed in to this page. A Repository
        or Organization decision is visible to everyone who can already read its source.
      </p>
    </>
  )
}

const WORDING_TITLES: Record<string, string> = {
  hand_typed: "Exact wording (visible only to you)",
  prompt_answer: "Prompt answer",
  bot_steering: "Bot steering",
}

/** Exactly one original-wording section: a person's own words, a picked answer, or a bot's text. */
export function WordingSection({ obj }: { obj: RegistryObject }) {
  const wording = obj.wording
  if (!wording) return null
  // A person's exact words show only to that person: nobody else sees the section.
  if (wording.source === "hand_typed" && !wording.visible) return null
  return (
    <>
      <SectionTitle>{WORDING_TITLES[wording.source] ?? "Original wording"}</SectionTitle>
      <p className="rounded-md border px-2.5 py-2 text-sm whitespace-pre-wrap">
        {wording.text || "No text recorded."}
      </p>
    </>
  )
}

export function SectionTitle({ children }: { children: React.ReactNode }) {
  return (
    <h3 className="mt-4 mb-1.5 text-xs font-medium tracking-wide text-muted-foreground uppercase">
      {children}
    </h3>
  )
}

function sourceLabel(obj: RegistryObject): string {
  if (obj.source_system) return `${obj.source_system} source`
  if (obj.session) return "Session"
  return "Source"
}

function prLinks(obj: RegistryObject): { href: string; label: string }[] {
  const raw = (obj.pr || "").trim()
  if (!raw) return []
  const out: { href: string; label: string }[] = []
  for (const part of raw.split(/[\s,]+/).filter(Boolean)) {
    const url = part.match(/^https?:\/\/[^/]+\/([^/]+\/[^/]+)\/pull\/(\d+)/)
    if (url) {
      out.push({ href: part, label: `${shortRepo(url[1])} #${url[2]}` })
      continue
    }
    const ref = part.match(/^(?:([\w.-]+\/[\w.-]+))?#?(\d+)$/)
    const repo = ref?.[1] || obj.repo
    if (ref && repo) {
      out.push({ href: `https://github.com/${repo}/pull/${ref[2]}`, label: `${shortRepo(repo)} #${ref[2]}` })
    }
  }
  return out
}

function whoSentence(obj: RegistryObject, date: string): string {
  const who = whoOf(obj)
  if (who.kind === "person") return `${who.name} decided this on ${date}.`
  if (who.kind === "agent") return `${ROBOT} ${who.name} inferred this on ${date}.`
  return `Recorded on ${date}. Who said it is not known.`
}

function historyLine(node: RegistryObject, isCurrent: boolean): string {
  const date = decisionDate(decidedAt(node))
  const who = whoOf(node)
  const status = STATUS_LABELS[node.status] ?? node.status
  if (isCurrent) {
    const verb =
      who.kind === "person"
        ? `${who.name} decided this`
        : who.kind === "agent"
          ? `${ROBOT} ${who.name} inferred this`
          : "This was recorded"
    return `${date} · ${verb}. ${status}.`
  }
  const verb =
    who.kind === "person"
      ? `${who.name} decided`
      : who.kind === "agent"
        ? `${ROBOT} ${who.name} inferred`
        : "Someone recorded"
  // An earlier record with no written plain title is named by its id alone.
  if (titlePending(node)) return `${date} · ${verb} an earlier version. ${status}.`
  return `${date} · ${verb} “${plainTitle(node)}.” ${status}.`
}

/** One record: what it says, who decided it and when, its history, code and PRs, and its actions. */
export function DecisionDetail({
  objectId,
  preview,
  isAdmin,
  onChanged,
  className,
  afterWho,
  zoomLink,
}: {
  objectId: string
  /** The clicked row's plain words (``previewOf``), shown until the record loads. */
  preview?: DecisionPreview
  isAdmin: boolean
  /** Called after a confirm, a retire or a scope change succeeds. */
  onChanged: () => void
  className?: string
  /** Extra sections shown after "Who and when" (the Decisions page adds the map). */
  afterWho?: React.ReactNode
  /** The Decisions page links a decision with a ticket to the zoom view. */
  zoomLink?: boolean
}) {
  const { user } = useAuth()
  const userId = user?.id ?? null
  // Each response is kept with the account and id it was read for, and shown
  // only while both still match: ``useAsync`` keeps its last data while the
  // next request loads, and a sign-in can change the account without a reload.
  const readFor = `${userId}:${objectId}`
  const detailRun = useAsync(
    async () => ({ readFor, obj: await registryApi.detail(objectId) }),
    [readFor],
  )
  // The history loads beside the record; the summary never waits for it.
  const chainRun = useAsync(
    async () => ({ readFor, nodes: await registryApi.chain(objectId) }),
    [readFor],
  )
  const current = detailRun.data?.readFor === readFor
  const detail = {
    data: current ? detailRun.data!.obj : null,
    loading: detailRun.loading || (!current && !detailRun.error),
    error: detailRun.loading ? null : detailRun.error,
  }
  const chainCurrent = chainRun.data?.readFor === readFor
  const chain = {
    data: chainCurrent ? chainRun.data!.nodes : null,
    loading: chainRun.loading || (!chainCurrent && !chainRun.error),
    error: chainRun.loading ? null : chainRun.error,
  }
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState<string | null>(null)
  // A switch to shared that waits, for the account and decision it was made for.
  const [held, setHeld] = useState<{ readFor: string; question: HeldScope } | null>(null)

  /** ``action`` returns why it failed, or true when nothing changed yet. */
  const act = async (action: () => Promise<string | boolean | null>) => {
    setBusy(true)
    setMessage(null)
    try {
      const outcome = await action()
      if (typeof outcome === "string") setMessage(outcome)
      else if (!outcome) onChanged()
    } catch (err) {
      setMessage(err instanceof Error ? err.message : "Request failed")
    } finally {
      setBusy(false)
    }
  }

  const decide = (action: "confirm" | "retire") =>
    act(async () => {
      const outcome = await registryApi.batchDecision([objectId], action)
      const failed = outcome.results.find((r) => !r.ok)
      return failed ? (failed.error ?? `Could not ${action} this record`) : null
    })

  const shareLink = async () => {
    const url = `${window.location.origin}${withBase(decisionPath(objectId))}`
    try {
      await navigator.clipboard.writeText(url)
      setMessage("Link copied.")
    } catch {
      setMessage(url)
    }
  }

  // The row the list already showed, until the full record arrives: only for
  // the account that read it, and only its plain words.
  const seen =
    detail.loading && !detail.error && preview && preview.userId === userId && preview.obj.id === objectId
      ? preview.obj
      : undefined
  if (detail.loading && !seen) {
    return <Card className={cn("p-4 text-sm text-muted-foreground", className)}>Loading…</Card>
  }
  if (!seen && !detail.data) {
    return <Card className={cn("p-4 text-sm text-destructive", className)}>{detail.error ?? "Not found"}</Card>
  }
  const obj: RegistryObject & Partial<RegistryDetail> = detail.data ?? (seen as RegistryObject)
  const loaded = Boolean(detail.data)
  // A decision says what it is in plain words, then shows one original wording.
  // Other kinds (and a server without plain text) keep their summary and body.
  const plain = obj.wording !== undefined || obj.plain_title_written !== undefined
  const summaryPending = plain && obj.plain_summary_written === false
  const said = plain ? (summaryPending ? "" : obj.plain_summary) : obj.summary || obj.body
  const extra = !plain && obj.summary && obj.body && obj.body !== obj.summary ? obj.body : ""
  const prs = prLinks(obj)
  const nodes = chain.data ?? []
  // The work items whose link to this decision is in force.
  const recordedBy = (obj.relationships ?? [])
    .filter((r) => r.type === "records" && r.target_id === obj.id && !["rejected", "withdrawn", "kept_existing"].includes(r.status))
    .map((r) => r.source_id)

  return (
    <Card className={cn("gap-0 p-4", className)}>
      <div className="flex flex-wrap gap-1.5">
        <StatusPill status={obj.status} />
        <ScopePill scope={obj.scope} />
      </div>
      <h2 className="mt-1.5 mb-1 text-[17px] font-semibold">
        <DecisionTitle obj={obj} />
      </h2>
      <div className="text-xs text-muted-foreground">
        {obj.id} · confidence {obj.confidence.toFixed(2)}
      </div>

      <SectionTitle>What it says</SectionTitle>
      {summaryPending ? (
        <p className="text-sm text-muted-foreground italic">{PENDING_SUMMARY}</p>
      ) : (
        <p className="text-sm whitespace-pre-wrap">{said || "No text recorded."}</p>
      )}
      {extra && <p className="mt-2 text-sm whitespace-pre-wrap text-muted-foreground">{extra}</p>}
      <WordingSection obj={obj} />

      <SectionTitle>Who and when</SectionTitle>
      <div className="rounded-md bg-muted px-2.5 py-2 text-sm">
        {whoSentence(obj, decisionDate(decidedAt(obj)))}
        {obj.source_url ? (
          <>
            <br />
            Source:{" "}
            <a href={obj.source_url} target="_blank" rel="noreferrer" className="text-primary underline">
              {sourceLabel(obj)}
            </a>
          </>
        ) : obj.session ? (
          <>
            <br />
            Session: <span className="font-mono text-xs">{obj.session}</span>
          </>
        ) : null}
      </div>

      {obj.can_set_scope && (
        <ScopeControl
          // An unsaved choice belongs to this decision and this saved scope only.
          key={`${obj.id}:${obj.scope}`}
          obj={obj}
          busy={busy}
          onSave={(scope) =>
            act(async () => {
              const outcome = await registryApi.setScope(objectId, scope)
              if ("held" in outcome) setHeld({ readFor, question: outcome.held })
              return "held" in outcome
            })
          }
        />
      )}
      {obj.can_set_scope && obj.scope === "personal" && (
        <ScopeQuestion
          key={`${readFor}:${held?.question.id ?? ""}:${held?.question.scope ?? ""}`}
          objectId={objectId}
          asked={held?.readFor === readFor ? held.question : null}
          onDone={() => {
            setHeld((pending) =>
              pending?.readFor === readFor && pending.question.id === held?.question.id ? null : pending
            )
            onChanged()
          }}
        />
      )}

      <SectionTitle>History</SectionTitle>
      {chain.loading && <p className="text-sm text-muted-foreground">Loading…</p>}
      {chain.error && <p className="text-sm text-destructive">{chain.error}</p>}
      {nodes.length > 0 && (
        <ul className="m-0 list-none border-l-2 p-0">
          {nodes.map((node) => {
            const current = node.id === obj.id
            return (
              <li key={node.id} className="relative pb-3 pl-3.5 text-sm last:pb-0">
                <span
                  className={cn(
                    "absolute top-1 -left-[6px] size-2.5 rounded-full border-2",
                    current ? "border-green-600 bg-green-600" : "border-muted-foreground bg-card",
                  )}
                />
                {historyLine(node, current)}
                {!current && <span className="ml-1 font-mono text-xs text-muted-foreground">{node.id}</span>}
              </li>
            )
          })}
        </ul>
      )}

      {afterWho}
      {zoomLink && loaded && (obj.ticket || recordedBy.length > 0) && (
        <p className="mt-3 text-sm">
          <Link className="text-primary underline" to={zoomPath(obj.id)}>
            Show in the zoom view
          </Link>
        </p>
      )}

      <SectionTitle>Where it lives in code</SectionTitle>
      {!loaded ? (
        <p className="text-sm text-muted-foreground">{detail.error ?? "Loading…"}</p>
      ) : (obj.anchors ?? []).length === 0 ? (
        <p className="text-sm text-muted-foreground">Not anchored to code yet.</p>
      ) : (
        <div className="space-y-1">
          {(obj.anchors ?? []).map((a) => (
            <code
              key={a.anchor_id || `${a.path}:${a.qualified_name}`}
              className="block rounded bg-muted px-2 py-1 text-xs break-words"
            >
              {a.path}
              {a.qualified_name ? ` · ${a.qualified_name}` : ""}
            </code>
          ))}
        </div>
      )}

      <SectionTitle>Pull requests that cite it</SectionTitle>
      {prs.length === 0 ? (
        <p className="text-sm text-muted-foreground">No pull request cites it yet.</p>
      ) : (
        <div className="text-sm">
          {prs.map((pr, i) => (
            <span key={pr.href}>
              {i > 0 && " · "}
              <a href={pr.href} target="_blank" rel="noreferrer" className="text-primary underline">
                {pr.label}
              </a>
            </span>
          ))}
        </div>
      )}

      <div className="mt-4 flex flex-wrap gap-2">
        {loaded && isAdmin && obj.status === "recorded" && whoOf(obj).kind !== "person" && (
          <Button size="sm" disabled={busy} onClick={() => decide("confirm")}>
            Confirm as mine
          </Button>
        )}
        {loaded && obj.can_retire && obj.status === "recorded" && (
          <Button size="sm" variant="outline" disabled={busy} onClick={() => decide("retire")}>
            Retire
          </Button>
        )}
        <Button size="sm" variant="outline" onClick={shareLink}>
          Share Link
        </Button>
      </div>
      {message && <p className="mt-2 text-xs break-all text-muted-foreground">{message}</p>}
    </Card>
  )
}
