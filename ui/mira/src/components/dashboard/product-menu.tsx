import { ChevronDown } from "lucide-react"
import { useState } from "react"

import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { withBase } from "@/lib/base-path"

// The Kory leaf, painted with the leaf token: green in light, amber in dark.
function Leaf({ className = "size-[22px]" }: { className?: string }) {
  return (
    <span
      aria-hidden
      className={`inline-block shrink-0 bg-leaf ${className}`}
      style={{
        maskImage: `url(${withBase("/kory-green.svg")})`,
        WebkitMaskImage: `url(${withBase("/kory-green.svg")})`,
        maskRepeat: "no-repeat",
        WebkitMaskRepeat: "no-repeat",
        maskPosition: "center",
        WebkitMaskPosition: "center",
        maskSize: "contain",
        WebkitMaskSize: "contain",
      }}
    />
  )
}

const mono = "font-mono"
// Kory Code's product menu, row for row: name on the left, tick at the far right.
const row =
  "h-8 w-full justify-between gap-4 rounded-sm px-[9px] font-mono text-[13px] leading-none font-medium focus:ring-2 focus:ring-inset focus:ring-ring"

/**
 * The Kory leaf and the product name. With a configured address for the
 * other product, a click opens a small solid menu that lists both products
 * and checks the current one, in the same order in both tools. Without one it
 * is a plain mark and name, with no chevron and no menu.
 */
export function ProductMenu({
  otherUrl,
  version,
}: {
  otherUrl: string | null
  version?: string | null
}) {
  const [open, setOpen] = useState(false)
  const label = (
    <>
      <Leaf />
      <span className="flex flex-col leading-tight group-data-[collapsible=icon]:hidden">
        <span className={`text-sm font-semibold tracking-tight ${mono}`}>kory_source</span>
        {version && (
          <span className="text-[10px] text-muted-foreground tabular-nums">
            v{version}
          </span>
        )}
      </span>
    </>
  )

  if (!otherUrl) {
    return (
      <div
        data-testid="product-mark"
        className="flex h-12 items-center gap-2.5 border-b border-sidebar-border px-3.5 group-data-[collapsible=icon]:justify-center group-data-[collapsible=icon]:px-0"
      >
        {label}
      </div>
    )
  }

  return (
    <DropdownMenu open={open} onOpenChange={setOpen}>
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          className="flex h-12 w-full items-center gap-2.5 border-b border-sidebar-border px-3.5 text-left outline-hidden hover:bg-sidebar-accent focus-visible:ring-2 focus-visible:ring-sidebar-ring group-data-[collapsible=icon]:justify-center group-data-[collapsible=icon]:px-0"
        >
          {label}
          <ChevronDown className="ml-auto size-3.5 opacity-60 group-data-[collapsible=icon]:hidden" />
          <span className="sr-only">Switch product</span>
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align="start"
        alignOffset={10}
        sideOffset={4}
        className="w-[188px] bg-popover p-1"
      >
        <DropdownMenuItem asChild className={row}>
          <a href={otherUrl}>kory_code</a>
        </DropdownMenuItem>
        <DropdownMenuItem asChild className={`${row} bg-accent`}>
          <a href={withBase("/")} aria-current="true">
            kory_source
            <span aria-hidden data-testid="product-tick" className="text-leaf">
              ✓
            </span>
          </a>
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
