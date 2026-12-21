import { useRef, useState } from "react"

import { Button } from "@/components/ui/button"
import { Select, SelectContent, SelectItem, SelectTrigger } from "@/components/ui/select"
import { processMapApi } from "@/lib/api/process-map"
import type { WorkItem, WorkJob } from "@/lib/api/registry"
import { useAsync } from "@/lib/hooks"
import { workKey } from "@/lib/decision-links"
import { jobOptions, jobPath, rolesWith, stateName, type JobOption } from "@/lib/work-job"
import { cn } from "@/lib/utils"

// What the Work page shows about a ticket's map job (fork-owned; see FORK.md).
// Every change goes through processMapApi.placeWork, the one placement path.

/** A pick list of jobs; choosing one places the ticket there. */
function JobPicker({
  options,
  onPick,
  disabled,
  label = "Pick a job",
}: {
  options: JobOption[]
  onPick: (job: string) => void
  disabled?: boolean
  label?: string
}) {
  return (
    <Select value="" onValueChange={onPick} disabled={disabled}>
      <SelectTrigger aria-label={label} size="sm" className="h-7 w-auto max-w-56 gap-1 px-2.5 text-xs shadow-none">
        <span className="truncate">{label}</span>
      </SelectTrigger>
      <SelectContent>
        {options.map((o) => (
          <SelectItem key={o.value} value={o.value}>
            {o.label}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}

/** Run one placement call and report the error in words. */
function usePlace(item: WorkItem, mapKey: string, onDone: () => void) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  // Set for the whole call: `busy` only updates on the next render, so a fast second click would slip through.
  const inFlight = useRef(false)
  const run = async (state: "placed" | "none", job?: string) => {
    if (inFlight.current) return
    inFlight.current = true
    setBusy(true)
    setError("")
    try {
      await processMapApi.placeWork(workKey(item), { map: mapKey, job, state })
      onDone()
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not place this ticket.")
    } finally {
      inFlight.current = false
      setBusy(false)
    }
  }
  return { busy, error, run }
}

/** Under a To place row: the suggestion with Confirm, or a job to pick. */
export function PlaceControls({
  item,
  mapKey,
  options,
  onDone,
}: {
  item: WorkItem
  mapKey: string
  options: JobOption[]
  onDone: () => void
}) {
  const { busy, error, run } = usePlace(item, mapKey, onDone)
  const suggestion = item.job?.state === "suggested" && item.job.job ? item.job : null
  return (
    <div
      data-place-controls={item.id}
      className="flex flex-wrap items-center gap-2 border-b bg-fill px-4 py-1.5 pl-10 text-xs text-muted-foreground"
    >
      {suggestion ? (
        <>
          <span className="min-w-0 flex-1 basis-60">
            Suggested: <b className="font-medium text-foreground">{jobPath(suggestion)}</b>
            {suggestion.reason ? ` — ${suggestion.reason}` : ""}
          </span>
          <Button size="sm" className="h-7 px-2.5 text-xs" disabled={busy} onClick={() => run("placed", suggestion.job)}>
            Confirm
          </Button>
        </>
      ) : (
        <span className="min-w-0 flex-1 basis-60">No suggestion yet.</span>
      )}
      <JobPicker options={options} disabled={busy} onPick={(job) => run("placed", job)} label={suggestion ? "Pick another job" : "Pick a job"} />
      <Button variant="outline" size="sm" className="h-7 px-2.5 text-xs" disabled={busy} onClick={() => run("none")}>
        Serves no job
      </Button>
      {error && (
        <span role="alert" className="basis-full text-destructive">
          {error}
        </span>
      )}
    </div>
  )
}

/** One map's place for a ticket, with who answers for the job. */
function PlacementLine({
  item,
  placement,
  showMap,
  onChanged,
}: {
  item: WorkItem
  placement: WorkJob
  showMap: boolean
  onChanged: () => void
}) {
  // Each map's jobs load on their own, so one slow or failed map holds back no other.
  const [attempt, setAttempt] = useState(0)
  const mapRead = useAsync(() => processMapApi.get(placement.map), [placement.map, attempt])
  const options = jobOptions(mapRead.data)
  const jobId = placement.state === "placed" || placement.state === "suggested" ? placement.job : undefined
  const [detailAttempt, setDetailAttempt] = useState(0)
  const detail = useAsync(
    () => (jobId ? processMapApi.job(placement.map, jobId) : Promise.resolve(null)),
    [placement.map, jobId, detailAttempt],
  )
  const { busy, error, run } = usePlace(item, placement.map, onChanged)
  const accountable = rolesWith(detail.data?.raci, "A")
  const responsible = rolesWith(detail.data?.raci, "R")
  const [changing, setChanging] = useState(false)
  return (
    <div className="min-w-0 space-y-1" data-job-state={placement.state}>
      {showMap && <div className="text-xs text-muted-foreground">{placement.map}</div>}
      <div className={cn(placement.state === "placed" ? "text-foreground" : "text-muted-foreground")}>
        {placement.state === "placed" || placement.state === "suggested" ? jobPath(placement) : stateName(placement.state)}
      </div>
      {placement.state === "suggested" && (
        <div className="text-xs text-muted-foreground">
          Suggested{placement.reason ? `: ${placement.reason}` : ""}
        </div>
      )}
      {placement.state === "placed" && (accountable.length > 0 || responsible.length > 0) && (
        <div className="text-xs text-muted-foreground">
          {accountable.length > 0 && <>Accountable: {accountable.join(", ")}. </>}
          {responsible.length > 0 && <>Responsible: {responsible.join(", ")}.</>}
        </div>
      )}
      <div className="flex flex-wrap items-center gap-1.5">
        {placement.state === "suggested" && placement.job && (
          <Button size="sm" className="h-7 px-2.5 text-xs" disabled={busy} onClick={() => run("placed", placement.job)}>
            Confirm
          </Button>
        )}
        {changing || placement.state !== "placed" ? (
          <JobPicker
            options={options}
            disabled={busy}
            label={placement.state === "placed" ? "Move to another job" : "Pick a job"}
            onPick={(job) => {
              setChanging(false)
              void run("placed", job)
            }}
          />
        ) : (
          <Button variant="outline" size="sm" className="h-7 px-2.5 text-xs" disabled={busy} onClick={() => setChanging(true)}>
            Change
          </Button>
        )}
        {placement.state !== "none" && (
          <Button variant="outline" size="sm" className="h-7 px-2.5 text-xs" disabled={busy} onClick={() => run("none")}>
            Serves no job
          </Button>
        )}
      </div>
      {error && (
        <p role="alert" className="text-xs text-destructive">
          {error}
        </p>
      )}
      {detail.error && (
        <p role="alert" className="text-xs text-destructive">
          Could not load who answers for this job: {detail.error}{" "}
          <button type="button" className="underline" onClick={() => setDetailAttempt((n) => n + 1)}>
            Retry
          </button>
        </p>
      )}
      {mapRead.error && (
        <p role="alert" className="text-xs text-destructive">
          Could not load this map's jobs: {mapRead.error}{" "}
          <button type="button" className="underline" onClick={() => setAttempt((n) => n + 1)}>
            Retry
          </button>
        </p>
      )}
    </div>
  )
}

/** The Job field of a ticket's page; nothing while no map is imported. */
export function JobField({
  item,
  onChanged,
}: {
  item: WorkItem
  onChanged: () => void
}) {
  const placements = item.placements ?? []
  if (placements.length === 0) return null
  return (
    <>
      <dt className="text-muted-foreground">Job</dt>
      <dd className="min-w-0 space-y-2">
        {placements.map((p) => (
          <PlacementLine
            key={p.map}
            item={item}
            placement={p}
            showMap={placements.length > 1}
            onChanged={onChanged}
          />
        ))}
      </dd>
    </>
  )
}
