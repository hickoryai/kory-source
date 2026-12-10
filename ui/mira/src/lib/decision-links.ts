// Links into the Decisions and Work pages (fork-owned; see FORK.md).

/** The page URL that opens one record in the detail panel. Other pages link here. */
export function decisionPath(id: string): string {
  return `/decisions/${encodeURIComponent(id)}`
}

/** The page URL that opens one work item in the Work page's detail panel. */
export function workPath(id: string): string {
  return `/work/${encodeURIComponent(id)}`
}
