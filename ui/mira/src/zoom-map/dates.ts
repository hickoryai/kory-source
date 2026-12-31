/** Calendar days as the Roadmap writes them. */

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

/** "Apr 4", with the year when it is not the year of `asOf`. */
export function fmt(iso: string | null | undefined, asOf: string): string {
  if (!iso) return ""
  const [year, month, day] = iso.split("-").map(Number)
  const text = `${MONTHS[month - 1]} ${day}`
  return year === Number(asOf.slice(0, 4)) ? text : `${text}, ${year}`
}
