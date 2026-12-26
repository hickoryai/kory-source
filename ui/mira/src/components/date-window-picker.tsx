import { type FormEvent, useId, useState } from "react"

import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import type { DateWindow } from "@/lib/api"
import {
  customRangeError,
  DATE_PRESETS,
  type DateSelection,
  localDay,
} from "@/lib/date-window"

/** The date picker shared by the Dashboard and Activity pages. */
export function DateWindowPicker({
  selection,
  dateWindow,
  onSelect,
}: {
  selection: DateSelection
  dateWindow: DateWindow
  onSelect: (selection: DateSelection) => void
}) {
  const choose = (value: string) => {
    if (value === "custom") {
      // Start from the days already shown, so the page does not jump.
      onSelect({
        preset: "custom",
        from: localDay(new Date(dateWindow.start * 1000)),
        to: localDay(new Date((dateWindow.end - 1) * 1000)),
      })
      return
    }
    const preset = DATE_PRESETS.find((p) => p.value === value)
    if (preset) onSelect({ preset: preset.value })
  }

  return (
    <div className="flex flex-wrap items-start gap-2 sm:justify-end">
      {selection.preset === "custom" && (
        <CustomDates
          key={`${selection.from}/${selection.to}`}
          from={selection.from}
          to={selection.to}
          onApply={(from, to) => onSelect({ preset: "custom", from, to })}
        />
      )}
      <Select value={selection.preset} onValueChange={choose}>
        <SelectTrigger aria-label="Dates" className="w-36 data-[size=default]:h-8">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {DATE_PRESETS.map((p) => (
            <SelectItem key={p.value} value={p.value}>
              {p.label}
            </SelectItem>
          ))}
          <SelectItem value="custom">Custom dates</SelectItem>
        </SelectContent>
      </Select>
    </div>
  )
}

function CustomDates({
  from: initialFrom,
  to: initialTo,
  onApply,
}: {
  from: string
  to: string
  onApply: (from: string, to: string) => void
}) {
  const errorId = useId()
  const [from, setFrom] = useState(initialFrom)
  const [to, setTo] = useState(initialTo)
  const error = customRangeError(from, to)

  const apply = (event: FormEvent) => {
    event.preventDefault()
    if (!error) onApply(from, to)
  }

  return (
    // The dates apply on submit: a half-typed date is often a valid other date.
    <form onSubmit={apply} noValidate>
      <div className="flex flex-wrap items-center gap-2">
        <Input
          type="date"
          aria-label="Start date"
          aria-invalid={error !== null}
          aria-describedby={error ? errorId : undefined}
          className="h-8 w-36"
          value={from}
          onChange={(e) => setFrom(e.target.value)}
        />
        <span className="text-xs text-muted-foreground">to</span>
        <Input
          type="date"
          aria-label="End date"
          aria-invalid={error !== null}
          aria-describedby={error ? errorId : undefined}
          className="h-8 w-36"
          value={to}
          onChange={(e) => setTo(e.target.value)}
        />
        <Button
          type="submit"
          variant="outline"
          className="h-8"
          disabled={error !== null || (from === initialFrom && to === initialTo)}
        >
          Apply
        </Button>
      </div>
      {error && (
        <p id={errorId} role="alert" className="mt-1 text-xs text-destructive">
          {error}
        </p>
      )}
    </form>
  )
}
