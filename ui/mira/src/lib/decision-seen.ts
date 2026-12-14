import type { RegistryObject } from "@/lib/api/registry"

// Decision rows a list or the Work page already loaded, as the signed-in reader
// may read them (fork-owned; see FORK.md). The shared decision panel shows a
// clicked row's title and summary at once while the full record loads.

const SEEN = new Map<string, RegistryObject>()
const SEEN_LIMIT = 500

/** Remember rows for the decision panel to show before its own request returns. */
export function rememberDecisions(objs: RegistryObject[]): void {
  for (const obj of objs) {
    SEEN.delete(obj.id)
    SEEN.set(obj.id, obj)
  }
  while (SEEN.size > SEEN_LIMIT) {
    const oldest = SEEN.keys().next().value
    if (oldest === undefined) break
    SEEN.delete(oldest)
  }
}

export function seenDecision(id: string): RegistryObject | undefined {
  return SEEN.get(id)
}
