import { type ReactNode, useEffect, useState } from "react"
import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  Line,
  LineChart,
  XAxis,
  YAxis,
} from "recharts"

import { DateWindowPicker } from "@/components/date-window-picker"
import {
  Card,
  CardContent,
  CardDescription,
  CardFooter,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import {
  type ChartConfig,
  ChartContainer,
  ChartLegend,
  ChartLegendContent,
  ChartTooltip,
  ChartTooltipContent,
} from "@/components/ui/chart"
import { Skeleton } from "@/components/ui/skeleton"
import { api, type TimeSeriesPointModel } from "@/lib/api"
import { useDateWindow } from "@/lib/date-window"
import { formatMinutes } from "@/lib/duration-format"
import { useAsync, useDocumentTitle } from "@/lib/hooks"
import { withBase } from "@/lib/base-path"

export function DashboardPage() {
  useDocumentTitle("Dashboard")
  const [period, setPeriod] = useState<"day" | "week" | "month">("day")

  const { selection, dateWindow, select } = useDateWindow()

  // `useAsync` keeps the previous result when a read fails, so check the error
  // before showing a number: it could belong to other dates.
  const { data: stats, loading: statsLoading, error: statsError } = useAsync(
    () => api.getOrgStats(dateWindow),
    [dateWindow],
  )
  const { data: timeseries, loading: timeseriesLoading, error: timeseriesError } = useAsync(
    () => api.getTimeseries(period, dateWindow),
    [period, dateWindow],
  )
  // Review queue — PRs waiting on a review and rounds in flight right now,
  // plus the mean wait of rounds started in the chosen dates.
  const { data: queueData, loading: queueLoading, error: queueError } = useAsync(
    () => api.getReviewQueueStats(dateWindow),
    [dateWindow],
  )
  const queue = queueError ? null : queueData
  // Vulnerability widget — populated by the OSV poller. Swallow errors so a
  // missing endpoint or transient failure shows an em dash.
  const { data: vulnSummary, loading: vulnLoading } = useAsync(
    () => api.getVulnerabilitiesSummary().catch(() => null),
    [],
  )

  const [indexingJobs, setIndexingJobs] = useState<
    { repo: string; status: string; files_done: number; started_at: number }[]
  >([])

  // Poll fast (3s) when something is indexing, slow (30s) when idle.
  const hasActiveJob = indexingJobs.some((j) => j.status === "indexing")
  useEffect(() => {
    const poll = () => {
      api.getIndexingStatus().then(setIndexingJobs).catch(() => {})
    }
    poll()
    const interval = setInterval(poll, hasActiveJob ? 3000 : 30000)
    return () => clearInterval(interval)
  }, [hasActiveJob])

  const activeJobs = indexingJobs.filter((j) => j.status === "indexing")

  const rs = statsError ? undefined : stats?.review_stats

  // Issues per category over the chosen dates.
  const categories: Record<string, number> = Object.create(null)
  for (const point of timeseries ?? []) {
    for (const [category, count] of Object.entries(point.categories ?? {})) {
      categories[category] = (categories[category] ?? 0) + count
    }
  }

  const renderChart = (chart: (data: TimeSeriesPointModel[], useBars: boolean) => ReactNode) => {
    if (timeseriesLoading) return <ChartSkeleton />
    if (timeseriesError) return <ReadError what="this chart" error={timeseriesError} />
    if (!timeseries?.length) return <Empty />
    // A line needs two points.
    return chart(timeseries, period !== "day" || timeseries.length < 2)
  }

  return (
    <div className="space-y-6 p-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">Dashboard</h1>
          <p className="text-sm text-muted-foreground">
            Review activity and code quality metrics
          </p>
        </div>
        <DateWindowPicker selection={selection} dateWindow={dateWindow} onSelect={select} />
      </div>

      {/* Indexing status */}
      {activeJobs.length > 0 && (
        <Card className="relative overflow-hidden border-primary/30 bg-primary/5">
          {/* Shimmer bar */}
          <div className="absolute inset-x-0 top-0 h-px bg-gradient-to-r from-transparent via-primary to-transparent [background-size:200%_100%] [animation:shimmer_2s_linear_infinite]" />
          <CardContent className="flex items-center gap-4 p-4">
            <div className="relative flex h-8 w-8 items-center justify-center">
              <div className="absolute inset-1 rounded-full border-2 border-primary/40 border-t-primary [animation:spin_1s_linear_infinite]" />
            </div>
            <div className="flex-1">
              <p className="text-sm font-medium">
                Indexing {activeJobs.length}{" "}
                {activeJobs.length === 1 ? "repository" : "repositories"}
              </p>
              <p className="truncate text-xs text-muted-foreground">
                {activeJobs.map((j) => j.repo).join(", ")}
              </p>
            </div>
          </CardContent>
        </Card>
      )}

      {/* Stat cards */}
      <div className="grid gap-4 md:grid-cols-3">
        <Card>
          <CardHeader className="pb-2">
            <CardDescription>PRs Awaiting Review · now</CardDescription>
            <CardTitle className="text-4xl tabular-nums">
              {queueLoading ? (
                <Skeleton className="h-9 w-16" />
              ) : queue ? (
                queue.awaiting
              ) : (
                "—"
              )}
            </CardTitle>
          </CardHeader>
          <CardFooter className="flex-col items-start gap-1 text-sm">
            {queueLoading ? (
              <>
                <Skeleton className="h-4 w-32" />
                <Skeleton className="h-4 w-44" />
              </>
            ) : queueError ? (
              <ReadError what="the review queue" error={queueError} />
            ) : (
              <>
                <div className="font-medium">
                  {queue ? queue.in_flight : "—"} being reviewed now
                </div>
                <div className="text-muted-foreground">
                  {formatWait(queue?.avg_wait_ms_24h)} avg review wait time
                </div>
              </>
            )}
          </CardFooter>
        </Card>

        <Card>
          <CardHeader className="pb-2">
            <CardDescription>Avg Review Time</CardDescription>
            <CardTitle className="text-4xl tabular-nums">
              {statsLoading ? (
                <Skeleton className="h-9 w-20" />
              ) : rs && rs.avg_duration_ms > 0 ? (
                formatMinutes(rs.avg_duration_ms)
              ) : (
                "—"
              )}
            </CardTitle>
          </CardHeader>
          <CardFooter className="flex-col items-start gap-1 text-sm">
            {statsLoading ? (
              <>
                <Skeleton className="h-4 w-36" />
                <Skeleton className="h-4 w-32" />
              </>
            ) : statsError ? (
              <ReadError what="review totals" error={statsError} />
            ) : (
              <>
                <div className="font-medium">
                  {rs ? fmt(rs.total_lines_changed) : "0"} lines reviewed
                </div>
                <div className="text-muted-foreground">
                  {rs ? fmt(rs.total_tokens) : "0"} tokens used
                </div>
              </>
            )}
          </CardFooter>
        </Card>

        <SecurityAlertsCard summary={vulnSummary ?? null} loading={vulnLoading} />
      </div>

      {/* Period selector */}
      <div className="flex gap-1">
        {(["day", "week", "month"] as const).map((p) => (
          <button
            key={p}
            onClick={() => setPeriod(p)}
            className={`inline-flex h-8 items-center rounded-md border px-3 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${
              period === p
                ? "border-primary bg-primary/10 text-primary"
                : "border-input bg-background text-muted-foreground hover:bg-accent hover:text-accent-foreground"
            }`}
          >
            {p === "day" ? "Daily" : p === "week" ? "Weekly" : "Monthly"}
          </button>
        ))}
      </div>

      {/* Line charts */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>Lines Reviewed</CardTitle>
            <CardDescription>Lines of code scanned per period</CardDescription>
          </CardHeader>
          <CardContent>
            {renderChart((data, useBars) => (
              <LinesChart key={period} data={data} useBars={useBars} />
            ))}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Reviews Over Time</CardTitle>
            <CardDescription>Reviews and issues found</CardDescription>
          </CardHeader>
          <CardContent>
            {renderChart((data, useBars) => (
              <ReviewsChart key={period} data={data} useBars={useBars} />
            ))}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Token Usage</CardTitle>
            <CardDescription>LLM tokens consumed over time</CardDescription>
          </CardHeader>
          <CardContent>
            {renderChart((data, useBars) => (
              <TokensChart key={period} data={data} useBars={useBars} />
            ))}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Review Time</CardTitle>
            <CardDescription>Average review and wait times in minutes</CardDescription>
          </CardHeader>
          <CardContent>
            {renderChart((data) => (
              <ReviewTimeChart key={period} data={data} />
            ))}
          </CardContent>
        </Card>
      </div>


      {/* Category bar chart — full width */}
      {(timeseriesLoading || timeseriesError || Object.keys(categories).length > 0) && (
        <Card>
          <CardHeader>
            <CardTitle>Issue Categories</CardTitle>
            <CardDescription>
              Issues found by type in the chosen dates
            </CardDescription>
          </CardHeader>
          <CardContent>
            {renderChart(() => (
              <CategoryBarChart key={period} categories={categories} />
            ))}
          </CardContent>
        </Card>
      )}
    </div>
  )
}

// ── Helpers ──

function fmt(n: number): string {
  return n.toLocaleString()
}

function Empty() {
  return (
    <div className="flex h-[250px] items-center justify-center text-sm text-muted-foreground">
      No reviews in these dates.
    </div>
  )
}

function ReadError({ what, error }: { what: string; error: string }) {
  return (
    <p role="alert" className="text-sm break-words text-destructive">
      Couldn't load {what}: {error}
    </p>
  )
}

function ChartSkeleton() {
  return <Skeleton className="aspect-auto h-[250px] w-full" />
}

function formatDate(d: string) {
  if (d.includes("W")) {
    // "2026-W15" → "Week 15"
    const week = d.split("W")[1]
    return `Week ${parseInt(week)}`
  }
  if (d.length === 7) {
    // "2026-04" → "Apr 2026"
    const [y, m] = d.split("-")
    const months = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]
    return `${months[parseInt(m) - 1]} ${y}`
  }
  // day format — show M/D
  const parts = d.split("-")
  return `${parseInt(parts[1])}/${parseInt(parts[2])}`
}

// ── Reviews line chart ──

const reviewsConfig = {
  reviews: { label: "Reviews", color: "var(--chart-1)" },
  comments: { label: "Issues", color: "var(--chart-2)" },
} satisfies ChartConfig

function ReviewsChart({ data, useBars }: { data: TimeSeriesPointModel[]; useBars: boolean }) {
  const xAxis = (
    <XAxis dataKey="date" tickLine={false} axisLine={false} tickMargin={8} tickFormatter={formatDate} />
  )
  if (useBars) {
    return (
      <ChartContainer config={reviewsConfig} className="aspect-auto h-[250px] w-full">
        <BarChart data={data}>
          <CartesianGrid vertical={false} />
          {xAxis}
          <ChartTooltip content={<ChartTooltipContent />} />
          <Bar dataKey="reviews" fill="var(--color-reviews)" radius={[4, 4, 0, 0]} />
          <Bar dataKey="comments" fill="var(--color-comments)" radius={[4, 4, 0, 0]} />
        </BarChart>
      </ChartContainer>
    )
  }
  return (
    <ChartContainer config={reviewsConfig} className="aspect-auto h-[250px] w-full">
      <LineChart data={data}>
        <CartesianGrid vertical={false} />
        {xAxis}
        <ChartTooltip content={<ChartTooltipContent />} />
        <Line type="monotone" dataKey="reviews" stroke="var(--color-reviews)" strokeWidth={2} dot={false} />
        <Line type="monotone" dataKey="comments" stroke="var(--color-comments)" strokeWidth={2} dot={false} />
      </LineChart>
    </ChartContainer>
  )
}

// ── Tokens chart ──

const tokensConfig = {
  tokens_used: { label: "Tokens", color: "var(--chart-3)" },
} satisfies ChartConfig

function TokensChart({ data, useBars }: { data: TimeSeriesPointModel[]; useBars: boolean }) {
  const xAxis = (
    <XAxis dataKey="date" tickLine={false} axisLine={false} tickMargin={8} tickFormatter={formatDate} />
  )
  if (useBars) {
    return (
      <ChartContainer config={tokensConfig} className="aspect-auto h-[250px] w-full">
        <BarChart data={data}>
          <CartesianGrid vertical={false} />
          {xAxis}
          <ChartTooltip content={<ChartTooltipContent />} />
          <Bar dataKey="tokens_used" fill="var(--color-tokens_used)" radius={[4, 4, 0, 0]} />
        </BarChart>
      </ChartContainer>
    )
  }
  return (
    <ChartContainer config={tokensConfig} className="aspect-auto h-[250px] w-full">
      <AreaChart data={data}>
        <CartesianGrid vertical={false} />
        {xAxis}
        <ChartTooltip content={<ChartTooltipContent />} />
        <Area type="monotone" dataKey="tokens_used" stroke="var(--color-tokens_used)" fill="var(--color-tokens_used)" fillOpacity={0.15} strokeWidth={2} />
      </AreaChart>
    </ChartContainer>
  )
}

// ── Lines chart ──

const linesConfig = {
  lines_changed: { label: "Lines", color: "var(--chart-4)" },
} satisfies ChartConfig

function LinesChart({ data, useBars }: { data: TimeSeriesPointModel[]; useBars: boolean }) {
  const xAxis = (
    <XAxis dataKey="date" tickLine={false} axisLine={false} tickMargin={8} tickFormatter={formatDate} />
  )
  if (useBars) {
    return (
      <ChartContainer config={linesConfig} className="aspect-auto h-[250px] w-full">
        <BarChart data={data}>
          <CartesianGrid vertical={false} />
          {xAxis}
          <ChartTooltip content={<ChartTooltipContent />} />
          <Bar dataKey="lines_changed" fill="var(--color-lines_changed)" radius={[4, 4, 0, 0]} />
        </BarChart>
      </ChartContainer>
    )
  }
  return (
    <ChartContainer config={linesConfig} className="aspect-auto h-[250px] w-full">
      <AreaChart data={data}>
        <CartesianGrid vertical={false} />
        {xAxis}
        <ChartTooltip content={<ChartTooltipContent />} />
        <Area type="monotone" dataKey="lines_changed" stroke="var(--color-lines_changed)" fill="var(--color-lines_changed)"
          fillOpacity={0.15}
          strokeWidth={2}
        />
      </AreaChart>
    </ChartContainer>
  )
}

const timingConfig = {
  avg_review_ms: { label: "Review Time", theme: { light: "#08786a", dark: "#5eead4" } },
  avg_wait_ms: { label: "Wait Time", theme: { light: "#a14e0c", dark: "#fbbf24" } },
} satisfies ChartConfig

function ReviewTimeChart({ data }: { data: TimeSeriesPointModel[] }) {
  if (!data.some((point) => point.avg_review_ms != null || point.avg_wait_ms != null)) {
    return <div className="flex h-[250px] items-center justify-center text-sm text-muted-foreground">
      No timing data in these dates.
    </div>
  }
  return (
    <ChartContainer config={timingConfig} className="aspect-auto h-[250px] w-full">
      <LineChart data={data} margin={{ left: 4, right: 12, top: 8 }}>
        <CartesianGrid vertical={false} />
        <XAxis dataKey="date" tickLine={false} axisLine={false} tickMargin={8} tickFormatter={formatDate} />
        <YAxis width={50} tickLine={false} axisLine={false} tickFormatter={(ms: number) =>
          String(Number((ms / 60_000).toPrecision(2))) + "m"
        } />
        <ChartTooltip content={<ChartTooltipContent formatter={(value, name) => (
          <div className="flex w-full justify-between gap-4">
            <span>{timingConfig[name as keyof typeof timingConfig].label}</span>
            <span className="font-medium tabular-nums">{formatMinutes(Number(value))}</span>
          </div>
        )} />} />
        <ChartLegend content={<ChartLegendContent />} />
        <Line dataKey="avg_review_ms" stroke="var(--color-avg_review_ms)" strokeWidth={2} dot={{ r: 2 }} />
        <Line dataKey="avg_wait_ms" stroke="var(--color-avg_wait_ms)" strokeWidth={2} strokeDasharray="5 3" dot={{ r: 2 }} />
      </LineChart>
    </ChartContainer>
  )
}

// ── Category bar chart ──

const CATEGORY_LABELS: Record<string, string> = {
  bug: "Bugs",
  security: "Security",
  performance: "Performance",
  "error-handling": "Error Handling",
  "race-condition": "Race Conditions",
  "resource-leak": "Resource Leaks",
  maintainability: "Maintainability",
  clarity: "Clarity",
  configuration: "Configuration",
  other: "Other",
}

const catConfig = {
  count: { label: "Issues", color: "var(--chart-2)" },
} satisfies ChartConfig

function CategoryBarChart({ categories }: { categories: Record<string, number> }) {
  const data = Object.entries(categories)
    .sort(([, a], [, b]) => b - a)
    .map(([name, count]) => ({ name: CATEGORY_LABELS[name] || name, count }))

  return (
    // Grow with the list, so every category keeps a readable row.
    <ChartContainer
      config={catConfig}
      className="aspect-auto w-full"
      style={{ height: Math.max(250, data.length * 30) }}
    >
      <BarChart data={data} layout="vertical" margin={{ left: 20 }}>
        <YAxis dataKey="name" type="category" interval={0} tickLine={false} axisLine={false} width={110} tick={{ fontSize: 12 }} />
        <XAxis type="number" hide />
        <ChartTooltip cursor={false} content={<ChartTooltipContent />} />
        <Bar dataKey="count" fill="var(--color-count)" radius={4} />
      </BarChart>
    </ChartContainer>
  )
}

// Mean wait of review rounds started in the chosen dates, or an em dash when
// there were no samples.
function formatWait(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms) || ms < 0) return "—"
  const seconds = Math.round(ms / 1000)
  if (seconds < 60) return `${seconds}s`
  const minutes = Math.round(seconds / 60)
  if (minutes < 60) return `${minutes}m`
  const hours = Math.floor(minutes / 60)
  const rest = minutes % 60
  return rest ? `${hours}h ${rest}m` : `${hours}h`
}

function SecurityAlertsCard({
  summary,
  loading,
}: {
  summary: import("@/lib/api").VulnerabilitySummary | null
  loading: boolean
}) {
  const buckets: { label: string; count: number; cls: string }[] = summary
    ? [
        { label: "Critical", count: summary.critical, cls: "text-red-300" },
        { label: "High", count: summary.high, cls: "text-orange-300" },
        { label: "Moderate", count: summary.moderate, cls: "text-yellow-300" },
        { label: "Low", count: summary.low, cls: "text-zinc-300" },
      ]
    : []

  return (
    <Card>
      <CardHeader className="pb-2">
        <div className="flex items-center justify-between">
          <div>
            <CardDescription>Security Alerts · now</CardDescription>
            <CardTitle className="text-4xl tabular-nums">
              {loading ? (
                <Skeleton className="h-9 w-12" />
              ) : summary ? (
                summary.total
              ) : (
                "—"
              )}
            </CardTitle>
          </div>
          <a
            href={withBase("/vulnerabilities")}
            className="text-xs font-medium text-muted-foreground underline-offset-2 hover:underline"
          >
            View all →
          </a>
        </div>
      </CardHeader>
      <CardFooter>
        {loading ? (
          <Skeleton className="h-4 w-40" />
        ) : !summary ? (
          <div className="text-sm text-muted-foreground">
            Security alerts are unavailable.
          </div>
        ) : summary.total === 0 ? (
          <div className="text-sm text-muted-foreground">
            No known vulnerabilities across the org.
          </div>
        ) : (
          <div className="flex flex-wrap items-center gap-x-6 gap-y-1 text-sm">
            {buckets
              .filter((b) => b.count > 0)
              .map((b) => (
                <div key={b.label} className="flex items-center gap-1.5">
                  <span className={`tabular-nums font-semibold ${b.cls}`}>
                    {b.count}
                  </span>
                  <span className="text-muted-foreground">{b.label}</span>
                </div>
              ))}
          </div>
        )}
      </CardFooter>
    </Card>
  )
}
