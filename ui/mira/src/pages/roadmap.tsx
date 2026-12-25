// The Roadmap's place in the menu. Its views read /api/registry/roadmaps.
export function RoadmapPage() {
  return (
    <div className="space-y-2 p-4 md:p-6">
      <h1 className="text-2xl font-semibold tracking-tight">Roadmap</h1>
      <div className="rounded-[6px] border bg-card p-7 text-center text-muted-foreground">
        <p className="font-medium text-foreground">Nothing to show here yet</p>
        <p className="mt-1 text-sm">The Roadmap views are on the way.</p>
      </div>
    </div>
  )
}
