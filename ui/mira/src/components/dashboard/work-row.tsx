import { Link } from "react-router"

import type { WorkItem, WorkStatus } from "@/lib/api/registry"
import { workPath } from "@/lib/decision-links"
import { cn } from "@/lib/utils"
import { ROBOT, initials, whoOf, type Who } from "@/lib/who"
import { PILL, TONES, dueDate } from "@/lib/work-format"

// One Work ticket's row and its parts (fork-owned; see FORK.md): the Work list
// and a ticket's Relations show the same row.

// ── icons ─────────────────────────────────────────────────────────────

export function StatusIcon({ status, className }: { status: WorkStatus; className?: string }) {
  const common = { width: 14, height: 14, viewBox: "0 0 14 14", className: cn("shrink-0", className) }
  switch (status) {
    case "progress":
      return (
        <svg {...common} aria-hidden="true">
          <circle cx="7" cy="7" r="6" fill="none" className="stroke-state-progress" strokeWidth="1.6" />
          <path d="M7 3a4 4 0 0 1 0 8z" className="fill-state-progress" />
        </svg>
      )
    case "review":
      return (
        <svg {...common} aria-hidden="true">
          <circle cx="7" cy="7" r="6" fill="none" className="stroke-state-review" strokeWidth="1.6" />
          <path d="M7 3a4 4 0 1 1-4 4h4z" className="fill-state-review" />
        </svg>
      )
    case "todo":
      return (
        <svg {...common} aria-hidden="true">
          <circle cx="7" cy="7" r="6" fill="none" className="stroke-state-idle" strokeWidth="1.6" />
        </svg>
      )
    case "backlog":
      return (
        <svg {...common} aria-hidden="true">
          <circle cx="7" cy="7" r="6" fill="none" className="stroke-state-idle" strokeWidth="1.6" strokeDasharray="2 2" />
        </svg>
      )
    case "done":
      return (
        <svg {...common} aria-hidden="true">
          <circle cx="7" cy="7" r="7" className="fill-state-done" />
          <path d="M4 7.2l2 2 4-4.2" className="stroke-background" strokeWidth="1.6" fill="none" />
        </svg>
      )
    case "canceled":
      return (
        <svg {...common} aria-hidden="true">
          <circle cx="7" cy="7" r="7" className="fill-state-idle" />
          <path d="M4.8 4.8l4.4 4.4M9.2 4.8l-4.4 4.4" className="stroke-background" strokeWidth="1.6" />
        </svg>
      )
  }
}

export function PriorityIcon({ priority, className }: { priority: number; className?: string }) {
  const common = {
    width: 14,
    height: 14,
    viewBox: "0 0 14 14",
    className: cn("shrink-0 text-foreground", className),
  }
  if (priority === 1) {
    return (
      <svg {...common} aria-hidden="true">
        <rect x="1" y="1" width="12" height="12" rx="3" className="fill-state-urgent" />
        <rect x="6.2" y="3.5" width="1.6" height="4.5" className="fill-background" />
        <rect x="6.2" y="9" width="1.6" height="1.6" className="fill-background" />
      </svg>
    )
  }
  if (priority >= 2 && priority <= 4) {
    // High fills three bars, medium two, low one.
    const filled = 5 - priority
    return (
      <svg {...common} aria-hidden="true">
        {[
          { x: 1, y: 8, h: 5 },
          { x: 5.5, y: 5, h: 8 },
          { x: 10, y: 2, h: 11 },
        ].map((bar, i) => (
          <rect
            key={bar.x}
            x={bar.x}
            y={bar.y}
            width="3"
            height={bar.h}
            fill="currentColor"
            opacity={i < filled ? 1 : 0.3}
          />
        ))}
      </svg>
    )
  }
  return (
    <svg {...common} aria-hidden="true">
      {[1.5, 5.5, 9.5].map((x) => (
        <rect key={x} x={x} y="6.2" width="3" height="1.6" rx=".8" fill="currentColor" opacity=".45" />
      ))}
    </svg>
  )
}

// ── people and agents ─────────────────────────────────────────────────

export function Avatar({ name, className }: { name: string; className?: string }) {
  return (
    <span
      title={name}
      className={cn(
        "grid size-5 shrink-0 place-items-center rounded-full bg-state-done text-[10px] font-medium text-background",
        className,
      )}
    >
      {initials(name)}
    </span>
  )
}

export function Robot({ name, className }: { name: string; className?: string }) {
  return (
    <span
      role="img"
      aria-label={name}
      title={name}
      className={cn("grid size-5 shrink-0 place-items-center text-[15px] leading-none", className)}
    >
      {ROBOT}
    </span>
  )
}

/** A person's avatar, the robot for an agent, or nothing when nobody is known. */
export function WhoMark({ who }: { who: Who }) {
  if (who.kind === "agent") return <Robot name={who.name} />
  if (who.kind === "person") return <Avatar name={who.name} />
  return <span className="size-5 shrink-0" />
}

/** The row's avatar: its owner when it has one, else the agent that wrote it. */
export function RowWho({ item }: { item: WorkItem }) {
  if (item.owner) return <Avatar name={item.owner} />
  const who = whoOf(item)
  return who.kind === "agent" ? <Robot name={who.name} /> : <span className="size-5" />
}

// ── small parts ───────────────────────────────────────────────────────

export function Pill({ tone = "neutral", children }: { tone?: keyof typeof TONES; children: React.ReactNode }) {
  return <span className={cn(PILL, TONES[tone])}>{children}</span>
}

export function DecisionPills({ item }: { item: WorkItem }) {
  const { by_person, by_agent } = item.decision_counts
  return (
    <span className="flex items-center gap-1">
      {by_person > 0 && <Pill tone="ok">{by_person === 1 ? "1 decision" : `${by_person} decisions`}</Pill>}
      {by_agent > 0 && <Pill tone="agent">{`${by_agent} by agents`}</Pill>}
      {item.blocked && <Pill>blocked</Pill>}
    </span>
  )
}


// ── the row ───────────────────────────────────────────────────────────

/** Grid columns of a Work row: one shared by the list and a ticket's relations. */
export const WORK_ROW_GRID =
  "grid w-full grid-cols-[16px_minmax(0,1fr)_auto] items-center gap-2.5 border-b px-4 py-1.5 text-left text-[13px] hover:bg-row-hover md:grid-cols-[18px_74px_16px_minmax(0,1fr)_auto_auto_64px]"

/** One ticket as the Work list shows it: priority, key, status icon, title, decisions, owner, due. */
export function WorkRow({ item, className }: { item: WorkItem; className?: string }) {
  return (
    <Link to={workPath(item)} className={cn(WORK_ROW_GRID, className)} data-work-row={item.id}>
      <PriorityIcon priority={item.priority ?? 0} className="hidden md:block" />
      <span className="hidden truncate text-muted-foreground tabular-nums md:block">{item.ticket || item.id}</span>
      <span title={item.status_label} aria-label={item.status_label} role="img">
        <StatusIcon status={item.status_group} />
      </span>
      <span className="truncate">{item.title}</span>
      <span className="hidden md:block">
        <DecisionPills item={item} />
      </span>
      <span className="hidden md:block">
        <RowWho item={item} />
      </span>
      <span className="text-right text-xs text-muted-foreground">{dueDate(item.due_date)}</span>
    </Link>
  )
}
