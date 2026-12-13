import type { RegistryObject } from "@/lib/api/registry"

// Words and dates the Decisions page and the shared decision panel both use
// (fork-owned; see FORK.md).

export const STATUS_LABELS: Record<string, string> = {
  recorded: "Live",
  superseded: "Superseded",
  retired: "Retired",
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

/** A decision's title in plain words (Kory Source ``wording``); other kinds keep their own title. */
export function plainTitle(obj: { title: string; plain_title?: string }): string {
  return obj.plain_title || obj.title
}
