// A workstation's accounts and its owner's personal reserve. The numbers come
// from the workstation's last check-in report; nothing here recomputes them.

import { useCallback, useEffect, useId, useRef, useState } from "react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import {
  agentsApi,
  apiErrorDetail,
  type PoolAccount,
  type PoolTotal,
  type Workstation,
  type WorkstationPool,
} from "@/lib/api/agents"
import { cn } from "@/lib/utils"

import {
  ago,
  parseReserve,
  readingTime,
  until,
  windowIsStale,
  windowReserve,
} from "./agents-model"

const REFRESH_MS = 10_000

// Both diagonals in the current text color, so the band reads in light and dark.
const HATCH =
  "repeating-linear-gradient(45deg, currentColor 0 1px, transparent 1px 4px), " +
  "repeating-linear-gradient(-45deg, currentColor 0 1px, transparent 1px 4px)"

function errorText(error: unknown, action: string): string {
  const { status, message } = apiErrorDetail(error)
  if (status === 403) {
    return "Only the workstation's owner and Source admins can open this."
  }
  if (status === 404) return "This workstation is no longer registered."
  return status === 400 && message
    ? `Could not ${action}: ${message}.`
    : `Could not ${action}. Try again.`
}

function Meter({
  label,
  name,
  percent,
  estimated = false,
  detail,
  detailTitle,
  stale = false,
  reserve,
}: {
  label: string
  // The accessible name, where the label alone would repeat between accounts.
  name: string
  percent: number
  estimated?: boolean
  detail?: string
  detailTitle?: string
  stale?: boolean
  // Share of the bar held back, hatched at its right end.
  reserve: number
}) {
  const filled = Math.min(100, percent)
  return (
    <div className="space-y-1">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 text-xs">
        <span className="min-w-0 break-words">
          {label}
          {stale && <span className="text-muted-foreground"> · stale</span>}
        </span>
        <span className="text-muted-foreground tabular-nums">
          <b className="font-medium text-foreground">
            {estimated && "≈"}
            {percent}%
          </b>
          {detail && <span title={detailTitle}> · {detail}</span>}
        </span>
      </div>
      <div className="relative h-2 overflow-hidden rounded-full bg-muted">
        <div
          role="progressbar"
          aria-label={name}
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={filled}
          aria-valuetext={`${estimated ? "about " : ""}${percent}% used${stale ? ", stale" : ""}`}
          className={cn(
            "h-full rounded-full",
            stale
              ? "bg-muted-foreground/40"
              : percent >= 100
                ? "bg-destructive"
                : percent >= 80
                  ? "bg-amber-500"
                  : "bg-primary"
          )}
          style={{ width: `${filled}%` }}
        />
        {reserve > 0 && (
          <div
            role="img"
            aria-label={`Reserve: last ${reserve}% kept unused`}
            title={`Reserve: last ${reserve}% kept unused`}
            className="absolute inset-y-0 right-0 border-l border-foreground/60 text-foreground/50"
            style={{ width: `${reserve}%`, backgroundImage: HATCH }}
          />
        )}
      </div>
    </div>
  )
}

function Overall({
  totals,
  reserve,
}: {
  totals: { session: PoolTotal | null; week: PoolTotal | null }
  reserve: number
}) {
  const rows = [
    ["Session", totals.session],
    ["Week", totals.week],
  ] as const
  return (
    <section
      aria-label="Overall usage"
      className="space-y-2.5 rounded-lg border bg-muted/30 p-3"
    >
      <h3 className="text-sm font-semibold">Overall</h3>
      {rows.map(([label, total]) =>
        total ? (
          <Meter
            key={label}
            label={label}
            name={`Overall ${label.toLowerCase()} usage`}
            percent={total.percent}
            estimated={total.estimated}
            reserve={reserve}
          />
        ) : (
          <p key={label} className="text-xs text-muted-foreground">
            {label}: not reported
          </p>
        )
      )}
    </section>
  )
}

function Account({
  account,
  reserve,
  now,
}: {
  account: PoolAccount
  reserve: number | null
  now: number
}) {
  const provider = `${account.provider[0].toUpperCase()}${account.provider.slice(1)}`
  const name = `${provider} (${account.label})`
  return (
    <section
      aria-label={name}
      className="min-w-0 space-y-2.5 rounded-lg border p-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
        <h3 className="min-w-0 text-sm font-semibold [overflow-wrap:anywhere]">
          {name}
        </h3>
        <span className="flex flex-wrap items-center gap-2 text-xs [overflow-wrap:anywhere] text-muted-foreground">
          {account.plan}
          <Badge variant={account.signed_in ? "secondary" : "destructive"}>
            {account.signed_in ? "Signed in" : "Signed out"}
          </Badge>
        </span>
      </div>
      {account.windows.length === 0 && (
        <p className="text-xs text-muted-foreground">No usage reported.</p>
      )}
      {account.windows.map((w) => {
        const stale = windowIsStale(w, now)
        const label =
          w.scope && !w.label.includes(w.scope)
            ? `${w.label} (${w.scope})`
            : w.label
        return (
          <Meter
            key={JSON.stringify([w.id, w.scope])}
            label={label}
            name={`${name} ${label} usage`}
            percent={w.percent}
            stale={stale}
            detail={
              w.resets_at === null
                ? undefined
                : stale
                  ? `reset ${ago(now - w.resets_at)}`
                  : `resets ${until(w.resets_at - now)}`
            }
            detailTitle={
              w.resets_at === null
                ? undefined
                : new Date(w.resets_at * 1000).toLocaleString()
            }
            reserve={windowReserve(w, account.reserve, reserve)}
          />
        )
      })}
    </section>
  )
}

function ReserveForm({
  saved,
  onSave,
}: {
  saved: number
  onSave: (percent: number) => Promise<void>
}) {
  const id = useId()
  // null until edited, so a refresh never overwrites what is being typed.
  const [draft, setDraft] = useState<string | null>(null)
  const [state, setState] = useState<"" | "saving" | "saved">("")
  const [error, setError] = useState("")
  const text = draft ?? String(saved)
  const percent = parseReserve(text)
  const busy = state === "saving"
  return (
    <form
      aria-label="Personal reserve"
      className="space-y-2 rounded-lg border p-3"
      onSubmit={async (e) => {
        e.preventDefault()
        if (percent === null || busy) return
        setState("saving")
        setError("")
        try {
          await onSave(percent)
          setDraft(null)
          setState("saved")
        } catch (failure) {
          setError(errorText(failure, "save the reserve"))
          setState("")
        }
      }}
    >
      <label htmlFor={id} className="block text-sm font-semibold">
        Personal reserve (%)
      </label>
      <p id={`${id}-help`} className="text-xs text-muted-foreground">
        The share of these accounts kept for the owner's own work. It is hatched
        on the bars below.
      </p>
      <div className="flex items-center gap-2">
        <Input
          id={id}
          type="number"
          inputMode="numeric"
          min={0}
          max={100}
          step={1}
          value={text}
          disabled={busy}
          aria-describedby={`${id}-help ${id}-state`}
          aria-invalid={percent === null || undefined}
          onChange={(e) => {
            setDraft(e.target.value)
            setState("")
            setError("")
          }}
          className="w-24"
        />
        <Button
          type="submit"
          size="sm"
          disabled={busy || percent === null || percent === saved}
        >
          {busy ? "Saving…" : "Save"}
        </Button>
        <span id={`${id}-state`} aria-live="polite" className="text-xs">
          {percent === null ? (
            <span className="text-destructive">
              Enter a whole number from 0 to 100.
            </span>
          ) : (
            state === "saved" && "Saved"
          )}
        </span>
      </div>
      {error && (
        <p role="alert" className="text-xs text-destructive">
          {error}
        </p>
      )}
    </form>
  )
}

export function PoolDialog({
  workstation,
  onClose,
  onCloseAutoFocus,
}: {
  workstation: Workstation
  onClose: () => void
  onCloseAutoFocus: (event: Event) => void
}) {
  const { id } = workstation
  const [pool, setPool] = useState<WorkstationPool | null>(null)
  const [error, setError] = useState("")
  // A load that began before a save finished must not bring back the old value.
  const saves = useRef(0)

  const load = useCallback(() => {
    const at = saves.current
    agentsApi
      .getWorkstationPool(id)
      .then((next) => {
        if (saves.current !== at) return
        setPool(next)
        setError("")
      })
      .catch((e: unknown) => setError(errorText(e, "load the accounts")))
  }, [id])
  useEffect(() => {
    load()
    const timer = window.setInterval(load, REFRESH_MS)
    return () => window.clearInterval(timer)
  }, [load])

  const save = async (percent: number) => {
    saves.current += 1
    try {
      setPool(await agentsApi.setWorkstationReserve(id, percent))
    } finally {
      saves.current += 1
    }
  }

  const report = pool?.report
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent
        onCloseAutoFocus={onCloseAutoFocus}
        className="max-h-[calc(100dvh-2rem)] grid-cols-[minmax(0,1fr)] gap-3 overflow-y-auto text-sm sm:max-w-lg"
      >
        <DialogHeader className="pr-8">
          <DialogTitle className="text-base">Accounts and reserve</DialogTitle>
          <DialogDescription className="[overflow-wrap:anywhere]">
            On <b className="text-foreground">{workstation.name}</b> · owned by{" "}
            {workstation.owner}
          </DialogDescription>
        </DialogHeader>
        {error && (
          <p role="alert" className="text-xs text-destructive">
            {error}
          </p>
        )}
        {!pool && !error && <p className="text-muted-foreground">Loading…</p>}
        {pool &&
          (pool.reserve_percent === null ? (
            <p className="rounded-lg border p-3 text-sm">
              Dedicated pool, no reserve
            </p>
          ) : (
            <ReserveForm saved={pool.reserve_percent} onSave={save} />
          ))}
        {pool && !report && (
          <p className="rounded-lg border p-3 text-sm text-muted-foreground">
            This workstation has not reported its accounts.
          </p>
        )}
        {pool && report && (
          <>
            <p
              className="text-xs text-muted-foreground"
              title={new Date(readingTime(report) * 1000).toLocaleString()}
            >
              Read {ago(pool.now - readingTime(report))}
            </p>
            <Overall
              totals={report.overall}
              reserve={pool.reserve_percent ?? 0}
            />
            {report.accounts.length === 0 && (
              <p className="text-xs text-muted-foreground">
                This workstation reported no accounts.
              </p>
            )}
            {report.accounts.map((account) => (
              <Account
                key={`${account.provider}:${account.id}`}
                account={account}
                reserve={pool.reserve_percent}
                now={pool.now}
              />
            ))}
          </>
        )}
      </DialogContent>
    </Dialog>
  )
}
