// Dates of a moment in time, in the viewer's own time zone (fork-owned; see
// FORK.md). A calendar day with no clock time, such as a due date, does not
// belong here: it is shown as written.

type Moment = number | string | null | undefined

const DATE = { month: "short", day: "numeric", year: "numeric" } as const

/** `value` is epoch seconds or an ISO time. Returns null when there is no valid time. */
function moment(value: Moment): Date | null {
  if (!value || (typeof value === "number" && value < 0)) return null
  const date = new Date(typeof value === "number" ? value * 1000 : value)
  return Number.isNaN(date.getTime()) ? null : date
}

const format = (value: Moment, options: Intl.DateTimeFormatOptions) => {
  const date = moment(value)
  return date ? new Intl.DateTimeFormat("en-US", options).format(date) : ""
}

/** "Dec 12, 2026", or "" when there is no time. */
export const localDate = (value: Moment) => format(value, DATE)

/** "Dec 12", or "" when there is no time. */
export const localShortDate = (value: Moment) => format(value, { month: "short", day: "numeric" })

/** "Dec 12, 2026, 6:30 PM MST", or "" when there is no time. */
export const localDateTime = (value: Moment) =>
  format(value, { ...DATE, hour: "numeric", minute: "2-digit", timeZoneName: "short" })
