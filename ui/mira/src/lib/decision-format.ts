import type { RegistryObject } from "@/lib/api/registry"

// Words and dates the Decisions page and the shared decision panel both use
// (fork-owned; see FORK.md).

export const STATUS_LABELS: Record<string, string> = {
  recorded: "Live",
  superseded: "Superseded",
  retired: "Retired",
}

/** Who a decision is for. Only its owner and admins see a Personal one. */
export const SCOPE_LABELS: Record<string, string> = {
  personal: "Personal",
  repo: "Repository",
  org: "Organization",
}

const EASTERN_DATE = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York",
  month: "short",
  day: "numeric",
  year: "numeric",
})

/** When the claim was made: the source's own time for imported history. */
export function decidedAt(obj: RegistryObject): number {
  return obj.source_created_at && obj.source_created_at > 0 ? obj.source_created_at : obj.created_at
}

export function easternDate(epoch: number): string {
  return epoch > 0 ? EASTERN_DATE.format(new Date(epoch * 1000)) : "Unknown date"
}

export function shortRepo(repo: string): string {
  return repo.includes("/") ? repo.split("/").slice(1).join("/") : repo
}

/** Shown, marked as a placeholder, where no plain title has been written yet. */
export const PENDING_TITLE = "Plain summary not written yet"
export const PENDING_SUMMARY = "A plain summary has not been written for this decision yet."

type Titled = { title: string; plain_title?: string; plain_title_written?: boolean }

/** Whether a decision has no written plain title, so its title is a placeholder. */
export function titlePending(obj: Titled): boolean {
  return obj.plain_title_written === false
}

/** A decision's title in plain words (Kory Source ``wording``); other kinds keep their own title.
 *  A decision with no written plain title says so instead of showing a placeholder
 *  or its original wording as if it were a summary. */
export function plainTitle(obj: Titled): string {
  if (titlePending(obj)) return PENDING_TITLE
  return obj.plain_title || obj.title
}

/** What a list row may show in the decision panel before the panel's own
 *  request returns: its plain words only. A row's original wording (and a
 *  stand-in that may be a person's own words) never reaches the preview. */
export interface DecisionPreview {
  obj: RegistryObject
  /** The signed-in account the row was read for; any other account ignores it. */
  userId: number | null
}

// Every field that can hold a decision's original wording or its typist.
const ORIGINAL_FIELDS = ["title", "summary", "body", "rationale", "alternatives", "typed_by", "wording"]

export function previewOf(row: RegistryObject, userId: number | null): DecisionPreview {
  const obj: Record<string, unknown> = { ...row }
  for (const key of ORIGINAL_FIELDS) delete obj[key]
  const titled = row.plain_title_written === true
  const summed = row.plain_summary_written === true
  return {
    userId,
    obj: {
      ...(obj as unknown as RegistryObject),
      title: "",
      summary: "",
      body: "",
      plain_title: titled ? row.plain_title : "",
      plain_summary: summed ? row.plain_summary : "",
      plain_title_written: titled,
      plain_summary_written: summed,
    },
  }
}
