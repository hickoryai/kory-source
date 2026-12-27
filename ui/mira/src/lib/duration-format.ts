/** A review or wait time in whole minutes (``54m``, ``95m``), or an em dash when there is none. */
export function formatMinutes(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms) || ms < 0) return "—"
  return ms < 60_000 ? "<1m" : `${Math.round(ms / 60_000)}m`
}

/** Keep fractional ticks distinct and long durations accurate to the minute. */
export function formatMinuteTick(ms: number): string {
  const minutes = ms / 60_000
  return `${minutes >= 100 ? Math.round(minutes) : Number(minutes.toPrecision(2))}m`
}
