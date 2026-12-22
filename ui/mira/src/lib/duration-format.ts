/** A review or wait time in whole minutes (``54m``, ``95m``), or an em dash when there is none. */
export function formatMinutes(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms) || ms < 0) return "—"
  return ms < 60_000 ? "<1m" : `${Math.round(ms / 60_000)}m`
}
