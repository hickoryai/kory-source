import { Link } from "react-router"

import { SectionTitle } from "@/components/dashboard/decision-detail"
import type { DecisionJob } from "@/lib/api/registry"

import { jobLink } from "./decision-jobs-model"

// "Where it sits on the map" for one decision, and the Job pill for a list row.
// A decision has no placement of its own: it follows its ticket (see FORK.md).

function failure(error: unknown) {
  return error instanceof Error ? error.message : String(error)
}

export function JobPill({ jobs, error }: { jobs: DecisionJob[] | undefined; error?: unknown }) {
  if (error) return <span className="text-xs text-destructive">{failure(error)}</span>
  if (!jobs) return <span className="text-xs text-muted-foreground">…</span>
  const first = jobs[0]
  if (!first) return <span className="text-xs text-muted-foreground">Not on a job yet</span>
  return (
    <span
      title={first.job.title}
      className="inline-block max-w-56 truncate rounded-md bg-muted px-2 py-0.5 align-middle text-xs"
    >
      {first.job.title}
      {jobs.length > 1 ? ` +${jobs.length - 1}` : ""}
    </span>
  )
}

export function MapSection({
  jobs,
  hasTicket,
  error,
}: {
  jobs: DecisionJob[] | undefined
  hasTicket?: boolean
  error?: unknown
}) {
  return (
    <>
      <SectionTitle>Where it sits on the map</SectionTitle>
      {error ? (
        <p className="text-sm text-destructive">{failure(error)}</p>
      ) : !jobs ? (
        <p className="text-sm text-muted-foreground">Loading…</p>
      ) : jobs.length === 0 ? (
        <div className="rounded-md border px-2.5 py-2 text-sm">
          <b>Not on a job yet.</b>
          <p className="mt-1 text-xs text-muted-foreground">
            {hasTicket === undefined
              ? "It has no ticket, or its ticket sits on no job."
              : hasTicket
                ? "Its ticket sits on no job."
                : "It has no ticket."}{" "}
            Nobody on the map is
            Accountable for it.
          </p>
        </div>
      ) : (
        <div className="space-y-2">
          {jobs.map((j) => (
            <div key={`${j.map.key}:${j.job.id}`} className="rounded-md border px-2.5 py-2 text-sm">
              <div className="text-xs text-muted-foreground">
                {j.map.name}
                {j.context.length > 0 && ` · ${j.context.map((c) => c.title).reverse().join(" › ")}`}
              </div>
              <Link to={jobLink(j)} className="font-semibold hover:underline">
                {j.job.title}
              </Link>
              <div className="mt-1 flex items-center gap-2 text-xs">
                <span className="rounded bg-muted px-1.5 font-semibold">A</span>
                {j.accountable.length > 0 ? (
                  <>
                    <span>{j.accountable.join(", ")}</span>
                    <span className="ml-auto text-muted-foreground">keeps this decision true</span>
                  </>
                ) : (
                  <span className="text-muted-foreground">Nobody Accountable</span>
                )}
              </div>
            </div>
          ))}
          <p className="text-xs text-muted-foreground">Reached through {jobs[0].ticket}.</p>
        </div>
      )}
    </>
  )
}
