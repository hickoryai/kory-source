/** A row of buttons of which one is pressed. */
export function Segmented({
  value,
  options,
  onChange,
  label,
}: {
  value: string
  options: [string, string][]
  onChange: (v: string) => void
  label: string
}) {
  return (
    <div className="inline-flex max-w-full flex-wrap overflow-hidden rounded-[5px] border bg-card" role="group" aria-label={label}>
      {options.map(([v, l]) => (
        <button
          key={v}
          type="button"
          className="h-8 px-3 text-xs font-medium text-muted-foreground whitespace-nowrap border-l border-t -mt-px first:border-l-0 aria-pressed:bg-accent aria-pressed:text-foreground"
          aria-pressed={value === v}
          onClick={() => onChange(v)}
        >
          {l}
        </button>
      ))}
    </div>
  )
}
