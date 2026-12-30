// Links into the Decisions and Work pages (fork-owned; see FORK.md).

/** The page URL that opens one record in the detail panel. Other pages link here. */
export function decisionPath(id: string): string {
  return `/decisions/${encodeURIComponent(id)}`
}

/** The Processes zoom view, opened at the ticket a decision belongs to. */
export function zoomPath(decision: string): string {
  return `/map?${new URLSearchParams({ show: "zoom", decision })}`
}

/**
 * The key a work item's page is addressed by: its ticket in lower case
 * (``eng-123``) when the ticket is a ticket key, else its id.
 */
export function workKey(work: { id: string; ticket?: string }): string {
  return work.ticket && isTicketKey(work.ticket) ? work.ticket.toLowerCase() : work.id
}

/** The page URL of one work item, e.g. ``/work/eng-123``. */
export function workPath(work: { id: string; ticket?: string }): string {
  return `/work/${encodeURIComponent(workKey(work))}`
}

/** Whether a Work page address is a ticket key (``eng-123``) rather than an id. */
export function isTicketKey(key: string): boolean {
  return /^[a-z][a-z0-9]*-[0-9]+$/i.test(key)
}

/** A Work page address as people write it: ``eng-123`` reads ``ENG-123``; an id as is. */
export function workKeyLabel(key: string): string {
  return isTicketKey(key) ? key.toUpperCase() : key
}
