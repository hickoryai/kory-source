import { Pencil, Plus, Power, Trash2 } from "lucide-react"
import { type ReactNode, useCallback, useEffect, useRef, useState } from "react"

import { Avatar, AvatarFallback } from "@/components/ui/avatar"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { toast } from "@/components/ui/sonner"
import { Textarea } from "@/components/ui/textarea"

interface Entry {
  id: number
  title: string
  content: string
  enabled?: boolean
}

export interface EntrySource {
  list: () => Promise<Entry[]>
  create: (title: string, content: string) => Promise<unknown>
  update: (id: number, title: string, content: string) => Promise<unknown>
  remove: (id: number) => Promise<unknown>
  toggle?: (id: number) => Promise<unknown>
}

interface Draft {
  id?: number
  title: string
  content: string
}

const message = (e: unknown) => (e instanceof Error ? e.message : String(e))

/**
 * A card that lists titled texts and edits them: review rules and review context.
 *
 * Every write reloads the list, and only the newest load is shown. Give the card
 * a `key` that names its source, so a draft never outlives the source it was
 * written for.
 */
export function EntryList({
  source,
  title,
  description,
  empty,
  icon,
  titlePlaceholder,
  contentPlaceholder,
  picker,
  refresh = 0,
  onLateWrite,
}: {
  /** Keep the same object between renders: a new one loads the list again. */
  source: EntrySource | null
  title: string
  description: string
  empty: string
  icon: ReactNode
  titlePlaceholder: string
  contentPlaceholder: string
  picker?: ReactNode
  /** Change it to load the list again. */
  refresh?: number
  /** A write finished after this card was replaced. */
  onLateWrite?: () => void
}) {
  const [entries, setEntries] = useState<Entry[] | null>(null)
  const [loadError, setLoadError] = useState("")
  const [draft, setDraft] = useState<Draft | null>(null)
  const [busy, setBusy] = useState(false)
  const writing = useRef(false)
  const newestLoad = useRef(0)
  const mounted = useRef(false)

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
    }
  }, [])

  const load = useCallback(() => {
    if (!source) return Promise.resolve()
    const number = ++newestLoad.current
    return source.list().then(
      (rows) => {
        if (number !== newestLoad.current) return
        setEntries(rows)
        setLoadError("")
      },
      (e) => {
        if (number === newestLoad.current) setLoadError(message(e))
      },
    )
  }, [source])

  useEffect(() => {
    void load()
  }, [load, refresh])

  const write = async (action: () => Promise<unknown>, failure: string) => {
    if (writing.current) return
    writing.current = true
    setBusy(true)
    try {
      await action()
      if (mounted.current) await load()
      else onLateWrite?.()
    } catch (e) {
      toast.error(failure, { description: message(e) })
    } finally {
      writing.current = false
      setBusy(false)
    }
  }

  const save = () => {
    if (!source || !draft?.title.trim()) return
    void write(async () => {
      if (draft.id) await source.update(draft.id, draft.title, draft.content)
      else await source.create(draft.title, draft.content)
      setDraft(null)
    }, "Couldn't save")
  }

  const locked = busy || !entries

  return (
    <Card>
      <CardHeader>
        <div className="flex items-start justify-between gap-4">
          <div>
            <div className="flex items-center gap-2">
              <CardTitle>{title}</CardTitle>
              {entries && (
                <Badge variant="secondary" className="tabular-nums">
                  {entries.length}
                </Badge>
              )}
            </div>
            <CardDescription>{description}</CardDescription>
          </div>
          <Button
            size="sm"
            disabled={locked}
            onClick={() => setDraft({ title: "", content: "" })}
          >
            <Plus className="mr-1 h-3 w-3" /> Add
          </Button>
        </div>
      </CardHeader>
      <CardContent>
        {picker}
        {draft && (
          <fieldset disabled={busy} className="mb-6 space-y-3 rounded-lg border p-4">
            <Input
              aria-label="Title"
              placeholder={titlePlaceholder}
              value={draft.title}
              onChange={(e) => setDraft({ ...draft, title: e.target.value })}
            />
            <Textarea
              aria-label="Content"
              className="min-h-[150px] font-mono text-sm"
              placeholder={contentPlaceholder}
              value={draft.content}
              onChange={(e) => setDraft({ ...draft, content: e.target.value })}
            />
            <div className="flex gap-2">
              <Button size="sm" onClick={save} disabled={busy || !draft.title.trim()}>
                Save
              </Button>
              <Button size="sm" variant="ghost" onClick={() => setDraft(null)}>
                Cancel
              </Button>
            </div>
          </fieldset>
        )}
        {loadError && (
          <div role="alert" className="mb-4 flex items-center gap-3 text-sm text-destructive">
            Couldn't load: {loadError}
            <Button size="sm" variant="outline" onClick={() => void load()}>
              Retry
            </Button>
          </div>
        )}
        {source && !entries && !loadError && (
          <p className="text-sm text-muted-foreground">Loading…</p>
        )}
        {entries?.length === 0 && !draft && (
          <p className="text-sm text-muted-foreground">{empty}</p>
        )}
        {source && entries && (
          <div className="space-y-4">
            {entries.map((entry) => (
              <div
                key={entry.id}
                className={`flex items-start ${entry.enabled === false ? "opacity-50" : ""}`}
              >
                <Avatar className="mt-0.5 h-9 w-9">
                  <AvatarFallback className="text-xs">{icon}</AvatarFallback>
                </Avatar>
                <div className="ml-4 min-w-0 flex-1 space-y-1">
                  <p className="text-sm font-medium leading-none">{entry.title}</p>
                  <pre className="whitespace-pre-wrap text-sm text-muted-foreground">
                    {entry.content}
                  </pre>
                </div>
                <div className="ml-4 flex gap-1">
                  {source.toggle && (
                    <Button
                      size="icon"
                      variant="ghost"
                      className="h-8 w-8"
                      disabled={locked}
                      aria-label={`${entry.enabled ? "Disable" : "Enable"} ${entry.title}`}
                      onClick={() =>
                        void write(() => source.toggle!(entry.id), "Couldn't change")
                      }
                    >
                      <Power
                        className={`h-3 w-3 ${entry.enabled ? "text-green-500" : "text-muted-foreground"}`}
                      />
                    </Button>
                  )}
                  <Button
                    size="icon"
                    variant="ghost"
                    className="h-8 w-8"
                    disabled={locked}
                    aria-label={`Edit ${entry.title}`}
                    onClick={() =>
                      setDraft({ id: entry.id, title: entry.title, content: entry.content })
                    }
                  >
                    <Pencil className="h-3 w-3" />
                  </Button>
                  <Button
                    size="icon"
                    variant="ghost"
                    className="h-8 w-8"
                    disabled={locked}
                    aria-label={`Delete ${entry.title}`}
                    onClick={() =>
                      void write(async () => {
                        await source.remove(entry.id)
                        setDraft((current) => (current?.id === entry.id ? null : current))
                      }, "Couldn't delete")
                    }
                  >
                    <Trash2 className="h-3 w-3" />
                  </Button>
                </div>
              </div>
            ))}
          </div>
        )}
      </CardContent>
    </Card>
  )
}
