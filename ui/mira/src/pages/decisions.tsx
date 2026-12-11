import { useEffect, useRef, useState } from "react"
import { useNavigate, useParams } from "react-router"

import { DecisionDetail, Pill, StatusPill } from "@/components/dashboard/decision-detail"
import { Button } from "@/components/ui/button"
import { Card } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { registryApi, type DecisionQuery, type RegistryObject } from "@/lib/api/registry"
import { useAuth } from "@/lib/auth"
import {
  STATUS_LABELS,
  decidedAt,
  easternDate,
  kindLabel,
  shortRepo,
} from "@/lib/decision-format"
import { decisionPath } from "@/lib/decision-links"
import { useAsync, useDocumentTitle } from "@/lib/hooks"
import { cn } from "@/lib/utils"
import { ROBOT, whoOf } from "@/lib/who"

// Kory Source Decisions page (fork-owned; see FORK.md). One searchable list of
// every decision, rule, constraint and requirement, with who decided each.

const PAGE_SIZE = 50
const CLAIM_KINDS = ["decision", "rule", "constraint", "requirement"]
const ALL = "all"

const STATUS_OPTIONS = [
  ...Object.entries(STATUS_LABELS).map(([value, label]) => ({ value, label })),
  { value: ALL, label: "Any status" },
]
const WHO_OPTIONS = [
  { value: ALL, label: "Anyone" },
  { value: "person", label: "People" },
  { value: "agent", label: "Agents" },
  { value: "unknown", label: "Unknown author" },
]

function whoLabel(obj: RegistryObject): string {
  const who = whoOf(obj)
  return who.kind === "agent" ? `${ROBOT} ${who.name}` : who.name
}

function WhoCell({ obj }: { obj: RegistryObject }) {
  const who = whoOf(obj)
  if (who.kind === "agent") {
    return (
      <span>
        <span role="img" aria-label="Agent">
          {ROBOT}
        </span>{" "}
        {who.name}
      </span>
    )
  }
  if (who.kind === "unknown") return <span className="text-muted-foreground">{who.name}</span>
  return <span>{who.name}</span>
}

function metaLine(obj: RegistryObject): string {
  const parts = [obj.id]
  if (obj.repo) parts.push(shortRepo(obj.repo))
  else if (obj.scope === "org") parts.push("all repos")
  if (obj.concepts && obj.concepts.length > 0) parts.push(`concept: ${obj.concepts.join(", ")}`)
  return parts.join(" · ")
}

/** One page of the list, with the offset of the rows it holds. */
type DecisionPage = Awaited<ReturnType<typeof registryApi.decisions>> & { offset: number }

const count = (n: number | undefined) => (n ?? 0).toLocaleString("en-US")

function Tile({ value, label, failed }: { value: number | undefined; label: string; failed: boolean }) {
  return (
    <div className="rounded-lg border bg-card px-3 py-2.5">
      <b className="block text-xl font-semibold">{value !== undefined ? count(value) : failed ? "—" : "…"}</b>
      <span className="text-xs text-muted-foreground">{label}</span>
    </div>
  )
}

function FilterSelect({
  value,
  onChange,
  options,
  label,
  className,
}: {
  value: string
  onChange: (value: string) => void
  options: { value: string; label: string }[]
  label: string
  className?: string
}) {
  return (
    <Select value={value} onValueChange={onChange}>
      <SelectTrigger aria-label={label} className={cn("min-w-0 flex-[1_1_45%] md:flex-none", className)}>
        <SelectValue />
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

export function DecisionsPage() {
  useDocumentTitle("Decisions")
  const { user } = useAuth()
  const isAdmin = Boolean(user?.is_admin)
  const { objectId: routeId } = useParams()
  const navigate = useNavigate()

  const [text, setText] = useState("")
  const [q, setQ] = useState("")
  const [kind, setKind] = useState(ALL)
  const [status, setStatus] = useState("approved")
  const [who, setWho] = useState(ALL)
  const [repo, setRepo] = useState(ALL)
  const [offset, setOffset] = useState(0)
  const [refreshKey, setRefreshKey] = useState(0)
  // /decisions/<id> opens the page with that record in the detail panel.
  const selectedId = routeId ?? null
  const detailRef = useRef<HTMLDivElement>(null)

  // Search as the person types, without a request per keystroke.
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setQ(text.trim())
      setOffset(0)
    }, 300)
    return () => window.clearTimeout(timer)
  }, [text])

  const query: DecisionQuery = {
    q,
    kinds: kind === ALL ? CLAIM_KINDS : [kind],
    status: status === ALL ? undefined : status,
    who: who === ALL ? undefined : (who as DecisionQuery["who"]),
    repo: repo === ALL ? undefined : repo,
    limit: PAGE_SIZE,
    offset,
  }
  const counts = useAsync(() => registryApi.decisionCounts(), [refreshKey])
  // Identifies the newest page request, so a stale one cannot move the offset.
  const pageRun = useRef(0)
  // The page a step back already fetched, reused when the offset change re-runs the query.
  const steppedBack = useRef<{ key: string; page: DecisionPage } | null>(null)
  const page = useAsync(async () => {
    const run = ++pageRun.current
    const key = JSON.stringify([q, kind, status, who, repo, offset, refreshKey])
    const stepped = steppedBack.current
    steppedBack.current = null
    if (stepped && stepped.key === key) return stepped.page
    const result = await registryApi.decisions(query)
    // An action can empty the page being shown (e.g. retiring its only row).
    // Step back to the last page that still has records instead.
    if (result.items.length === 0 && offset > 0 && result.total > 0) {
      const lastStart = Math.floor((result.total - 1) / PAGE_SIZE) * PAGE_SIZE
      const back = await registryApi.decisions({ ...query, offset: lastStart })
      const shownPage = { ...back, offset: lastStart }
      // Move the offset too, so later approve, reject or retire refreshes
      // fetch this page directly instead of the emptied one first.
      if (run === pageRun.current && lastStart !== offset) {
        steppedBack.current = {
          key: JSON.stringify([q, kind, status, who, repo, lastStart, refreshKey]),
          page: shownPage,
        }
        setOffset(lastStart)
      }
      return shownPage
    }
    return { ...result, offset: result.items.length === 0 ? 0 : offset }
  }, [q, kind, status, who, repo, offset, refreshKey])

  const items = page.data?.items ?? []
  const total = page.data?.total ?? 0
  // The offset of the rows on screen, which can trail `offset` after a step back.
  const shown = page.data?.offset ?? offset
  const activeId = selectedId ?? items[0]?.id ?? null

  const filter = (setter: (value: string) => void) => (value: string) => {
    setter(value)
    setOffset(0)
  }

  const open = (id: string) => {
    navigate(decisionPath(id), { replace: true })
    // On a phone the panel sits below the list; bring it into view.
    if (window.matchMedia("(max-width: 1279px)").matches) {
      window.setTimeout(() => detailRef.current?.scrollIntoView({ behavior: "smooth" }), 0)
    }
  }

  const refresh = () => setRefreshKey((key) => key + 1)
  const repos = counts.data?.repos ?? []
  const first = items.length === 0 ? 0 : shown + 1
  const last = shown + items.length

  return (
    <div className="space-y-4 p-4 md:p-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Decisions</h1>
        <p className="text-sm text-muted-foreground">
          Every decision, rule, constraint and requirement in Kory Source. Who made it, when, and
          whether it still holds.
        </p>
      </div>

      <div className="grid grid-cols-2 gap-2.5 md:grid-cols-4">
        <Tile failed={Boolean(counts.error)} value={counts.data?.in_effect} label="In effect" />
        <Tile failed={Boolean(counts.error)} value={counts.data?.proposed} label="Proposed, waiting for a person" />
        <Tile failed={Boolean(counts.error)} value={counts.data?.superseded} label="Superseded" />
        <Tile failed={Boolean(counts.error)} value={counts.data?.open_conflicts} label="Open conflicts" />
      </div>

      <div className="flex flex-wrap gap-2">
        <Input
          value={text}
          onChange={(e) => setText(e.target.value)}
          placeholder="Search titles and text — e.g. review confidence ready"
          aria-label="Search decisions"
          className="min-w-0 flex-[1_1_260px]"
        />
        <FilterSelect
          label="Kind"
          value={kind}
          onChange={filter(setKind)}
          options={[
            { value: ALL, label: "All kinds" },
            ...CLAIM_KINDS.map((k) => ({ value: k, label: kindLabel(k) })),
          ]}
        />
        <FilterSelect label="Status" value={status} onChange={filter(setStatus)} options={STATUS_OPTIONS} />
        <FilterSelect label="Who" value={who} onChange={filter(setWho)} options={WHO_OPTIONS} />
        <FilterSelect
          label="Repository"
          value={repo}
          onChange={filter(setRepo)}
          options={[{ value: ALL, label: "All repos" }, ...repos.map((r) => ({ value: r, label: r }))]}
          className="md:max-w-64"
        />
      </div>

      <div className="grid items-start gap-3.5 xl:grid-cols-[minmax(0,1fr)_420px]">
        <Card className="gap-0 overflow-hidden py-0">
          {page.error && <p className="p-3 text-sm text-destructive">{page.error}</p>}
          {!page.loading && !page.error && items.length === 0 && (
            <p className="p-3 text-sm text-muted-foreground">No records match these filters.</p>
          )}

          {items.length > 0 && (
            <>
              <table className="hidden w-full border-collapse text-sm md:table">
                <thead>
                  <tr className="border-b text-left text-xs text-muted-foreground">
                    <th className="px-3 py-2 font-medium">Decision</th>
                    <th className="px-3 py-2 font-medium">Kind</th>
                    <th className="px-3 py-2 font-medium">Who</th>
                    <th className="px-3 py-2 font-medium">Decided</th>
                    <th className="px-3 py-2 font-medium">Status</th>
                  </tr>
                </thead>
                <tbody>
                  {items.map((obj) => (
                    <tr
                      key={obj.id}
                      onClick={() => open(obj.id)}
                      className={cn(
                        "cursor-pointer border-b align-top last:border-0 hover:bg-blue-50 dark:hover:bg-blue-950/40",
                        obj.id === activeId && "bg-blue-50 dark:bg-blue-950/40",
                      )}
                    >
                      <td className="px-3 py-2.5">
                        <button
                          type="button"
                          className="text-left font-semibold hover:underline"
                          onClick={(e) => {
                            e.stopPropagation()
                            open(obj.id)
                          }}
                        >
                          {obj.title}
                        </button>
                        <div className="mt-0.5 text-xs text-muted-foreground">{metaLine(obj)}</div>
                      </td>
                      <td className="px-3 py-2.5">
                        <Pill tone="neutral">{kindLabel(obj.kind)}</Pill>
                      </td>
                      <td className="px-3 py-2.5">
                        <WhoCell obj={obj} />
                      </td>
                      <td className="whitespace-nowrap px-3 py-2.5">{easternDate(decidedAt(obj))}</td>
                      <td className="px-3 py-2.5">
                        <StatusPill status={obj.status} />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>

              <div className="md:hidden">
                {items.map((obj) => (
                  <button
                    type="button"
                    key={obj.id}
                    onClick={() => open(obj.id)}
                    className={cn(
                      "block w-full border-b p-3 text-left last:border-0",
                      obj.id === activeId && "bg-blue-50 dark:bg-blue-950/40",
                    )}
                  >
                    <div className="font-semibold">{obj.title}</div>
                    <div className="mt-0.5 text-xs text-muted-foreground">
                      {kindLabel(obj.kind)} · {whoLabel(obj)} · {easternDate(decidedAt(obj))}
                    </div>
                    <div className="mt-1">
                      <StatusPill status={obj.status} />
                    </div>
                  </button>
                ))}
              </div>
            </>
          )}

          <div className="flex items-center justify-between border-t px-3 py-2.5 text-xs text-muted-foreground">
            <span>
              {page.loading ? "Loading…" : `${count(first)}–${count(last)} of ${count(total)}`}
            </span>
            <span className="flex items-center gap-1">
              <Button
                variant="link"
                size="sm"
                className="h-auto px-0 text-xs"
                disabled={shown === 0 || page.loading}
                onClick={() => setOffset(Math.max(0, shown - PAGE_SIZE))}
              >
                Previous
              </Button>
              ·
              <Button
                variant="link"
                size="sm"
                className="h-auto px-0 text-xs"
                disabled={last >= total || page.loading}
                onClick={() => setOffset(shown + PAGE_SIZE)}
              >
                Next
              </Button>
            </span>
          </div>
        </Card>

        <div ref={detailRef} className="xl:sticky xl:top-3">
          {activeId ? (
            <DecisionDetail
              key={`${activeId}:${refreshKey}`}
              objectId={activeId}
              isAdmin={isAdmin}
              onChanged={refresh}
            />
          ) : (
            <Card className="p-4 text-sm text-muted-foreground">Pick a record to see what it says.</Card>
          )}
        </div>
      </div>
    </div>
  )
}
