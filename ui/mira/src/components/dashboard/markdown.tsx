import { useEffect, useRef, useState } from "react"
import ReactMarkdown, { type Components } from "react-markdown"
import rehypeSanitize from "rehype-sanitize"
import remarkGfm from "remark-gfm"

import { cn } from "@/lib/utils"

// Ticket descriptions and comments as markdown (GitHub flavour: tables, task
// lists, strikethrough, autolinks). Raw HTML in the text is never rendered,
// react-markdown drops unsafe link protocols (javascript:, data:), and
// rehype-sanitize cleans what remains. A ```mermaid block is drawn as a diagram;
// mermaid loads only when a page has one, and runs with securityLevel "strict".

type HastNode = { type: string; value?: string; tagName?: string; properties?: Record<string, unknown>; children?: HastNode[] }

function textOf(node: HastNode | undefined): string {
  if (!node) return ""
  if (node.type === "text") return node.value ?? ""
  return (node.children ?? []).map(textOf).join("")
}

function mermaidSource(pre: HastNode | undefined): string | null {
  const code = pre?.children?.find((c) => c.type === "element" && c.tagName === "code")
  const classes = code?.properties?.className
  const list = Array.isArray(classes) ? classes.map(String) : typeof classes === "string" ? [classes] : []
  return list.includes("language-mermaid") ? textOf(code).replace(/\n$/, "") : null
}

let mermaidReady: Promise<typeof import("mermaid").default> | null = null

function loadMermaid() {
  mermaidReady ??= import("mermaid").then(({ default: mermaid }) => {
    const dark = document.documentElement.classList.contains("dark")
    mermaid.initialize({ startOnLoad: false, securityLevel: "strict", theme: dark ? "dark" : "default" })
    return mermaid
  })
  return mermaidReady
}

// Renders run one at a time, each with its own element id: two at once (React
// runs an effect twice in development) can leave mermaid's queue waiting.
let renders: Promise<unknown> = Promise.resolve()
let rendered = 0

function draw(code: string): Promise<string> {
  const id = `mermaid-${++rendered}`
  const next = renders.then(async () => {
    const mermaid = await loadMermaid()
    try {
      return (await mermaid.render(id, code)).svg
    } finally {
      // A failed render leaves its error drawing in the body.
      document.getElementById(`d${id}`)?.remove()
    }
  })
  renders = next.catch(() => undefined)
  return next
}

/** One ```mermaid block. If it cannot be drawn, its source is shown instead. */
export function MermaidDiagram({ code }: { code: string }) {
  const box = useRef<HTMLDivElement>(null)
  const [state, setState] = useState<"drawing" | "drawn" | "failed">("drawing")

  useEffect(() => {
    let cancelled = false
    draw(code)
      .then((svg) => {
        if (cancelled || !box.current) return
        // securityLevel "strict" sanitizes the SVG mermaid returns.
        box.current.innerHTML = svg
        setState("drawn")
      })
      .catch(() => {
        if (!cancelled) setState("failed")
      })
    return () => {
      cancelled = true
    }
  }, [code])

  return (
    <div className="my-3" data-mermaid={state}>
      <div ref={box} className={cn("overflow-x-auto", state !== "drawn" && "hidden")} />
      {state !== "drawn" && (
        <>
          {state === "failed" && (
            <p className="mb-1 text-xs text-muted-foreground">This diagram could not be drawn; its source:</p>
          )}
          <pre className={cn(state === "drawing" && "opacity-60")}>
            <code>{code}</code>
          </pre>
        </>
      )}
    </div>
  )
}

const components: Components = {
  pre({ node, children, ...rest }) {
    const source = mermaidSource(node as HastNode | undefined)
    // Keyed by its source: an edited diagram is drawn afresh.
    if (source !== null) return <MermaidDiagram key={source} code={source} />
    return <pre {...rest}>{children}</pre>
  },
  a({ children, href, title }) {
    const external = Boolean(href && /^https?:/i.test(href))
    return (
      <a href={href} title={title} {...(external ? { target: "_blank", rel: "noreferrer noopener" } : {})}>
        {children}
      </a>
    )
  },
}

/** Markdown text, sanitized. ``compact`` tightens spacing for comments. */
export function Markdown({ text, className, compact }: { text: string; className?: string; compact?: boolean }) {
  return (
    <div className={cn("markdown text-[13px] break-words", compact && "markdown-compact", className)}>
      <ReactMarkdown remarkPlugins={[remarkGfm]} rehypePlugins={[rehypeSanitize]} components={components}>
        {text}
      </ReactMarkdown>
    </div>
  )
}
