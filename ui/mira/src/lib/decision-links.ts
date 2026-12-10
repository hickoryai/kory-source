// Links into the Decisions page (fork-owned; see FORK.md).

/** The page URL that opens one record in the detail panel. Other pages link here. */
export function decisionPath(id: string): string {
  return `/decisions/${encodeURIComponent(id)}`
}
