import { useEffect, useRef, useState } from "react"

import { Checkbox } from "@/components/ui/checkbox"
import { agentsApi, type AgentSettings } from "@/lib/api/agents"
import { useAuth } from "@/lib/auth"
import { useDocumentTitle } from "@/lib/hooks"

// Settings → Agent Settings → Communication Preferences. Every member edits
// only their own choices; only an administrator can change the organization
// override, and the override never edits anyone's saved choices.

function CheckRow({
  id,
  checked,
  disabled,
  onChange,
  children,
}: {
  id: string
  checked: boolean
  disabled?: boolean
  onChange: (checked: boolean) => void
  children: React.ReactNode
}) {
  return (
    <div className="flex items-center gap-3 py-1.5">
      <Checkbox
        id={id}
        checked={checked}
        disabled={disabled}
        onCheckedChange={(v) => onChange(v === true)}
      />
      <label
        htmlFor={id}
        className="text-sm break-all peer-disabled:cursor-not-allowed peer-disabled:opacity-60"
      >
        {children}
      </label>
    </div>
  )
}

export function AgentSettingsPage() {
  useDocumentTitle("Agent Settings")
  const { user } = useAuth()
  const [settings, setSettings] = useState<AgentSettings | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const title = useRef<HTMLHeadingElement>(null)

  useEffect(() => {
    agentsApi
      .getAgentSettings()
      .then(setSettings)
      .catch((e: Error) => setError(e.message))
    title.current?.focus()
  }, [])

  const savePersonal = async (allow_team: boolean, grants: string[]) => {
    if (!settings) return
    const previous = settings
    setSettings({
      ...settings,
      personal: { ...settings.personal, allow_team, grants },
    })
    setSaving(true)
    setError(null)
    try {
      const personal = await agentsApi.setPersonalAgentSettings({
        allow_team,
        grants,
      })
      setSettings((s) => (s ? { ...s, personal } : s))
    } catch {
      setSettings(previous)
      setError("Your preferences were not saved. Try again.")
    } finally {
      setSaving(false)
    }
  }

  const saveOrganization = async (allow_all: boolean) => {
    if (!settings) return
    const previous = settings
    setSettings({
      ...settings,
      organization: { ...settings.organization, allow_all },
    })
    setSaving(true)
    setError(null)
    try {
      await agentsApi.setOrganizationAgentSettings({ allow_all })
    } catch {
      setSettings(previous)
      setError("The organization setting was not saved.")
    } finally {
      setSaving(false)
    }
  }

  const org = settings?.organization
  const personal = settings?.personal
  const override = Boolean(org?.allow_all)

  return (
    <div className="mx-auto max-w-[1450px] space-y-5 p-4 sm:p-6">
      <h1
        ref={title}
        tabIndex={-1}
        className="text-2xl font-semibold tracking-tight outline-none"
      >
        Agent Settings
      </h1>
      <article className="max-w-3xl space-y-4 rounded-lg border p-4 sm:p-5">
        <div>
          <h2 className="text-lg font-semibold tracking-tight">
            Communication Preferences
          </h2>
          <p className="text-sm text-muted-foreground">
            These permissions apply to team members and their agents. A
            permitted sender can queue a message or interrupt an active turn.
          </p>
        </div>
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
        {!settings && !error && (
          <p className="text-sm text-muted-foreground">Loading…</p>
        )}
        {settings && org && personal && (
          <>
            <section aria-labelledby="org-heading">
              <h3 id="org-heading" className="text-sm font-semibold">
                Organization
              </h3>
              <CheckRow
                id="org-allow-all"
                checked={org.allow_all}
                disabled={!org.can_edit || saving}
                onChange={saveOrganization}
              >
                Allow all agents to communicate
              </CheckRow>
              {!org.can_edit && (
                <p className="text-xs text-muted-foreground">
                  Only an administrator can change this setting.
                </p>
              )}
              <p className="mt-2 border-l-2 border-primary/60 pl-3 text-sm">
                {override
                  ? "Organization access is on. Everyone can communicate. Your personal choices are saved for when the override is off."
                  : "Owners control access to their agents."}
              </p>
            </section>
            <fieldset
              disabled={override || saving}
              className="space-y-1 disabled:opacity-70"
            >
              <legend className="text-sm font-semibold">
                My agents · {user?.username ?? personal.person}
              </legend>
              <CheckRow
                id="allow-team"
                checked={personal.allow_team}
                disabled={override || saving}
                onChange={(v) => savePersonal(v, personal.grants)}
              >
                Allow all team members to talk to my agents
              </CheckRow>
              <h3 className="pt-3 text-sm font-semibold">
                Explicit permissions
              </h3>
              {settings.members.length === 0 && (
                <p className="text-sm text-muted-foreground">
                  No other team members yet.
                </p>
              )}
              {settings.members.map((member, i) => (
                <CheckRow
                  key={member}
                  id={`grant-${i}`}
                  checked={personal.grants.includes(member)}
                  disabled={override || personal.allow_team || saving}
                  onChange={(v) =>
                    savePersonal(
                      personal.allow_team,
                      v
                        ? [...personal.grants, member]
                        : personal.grants.filter((g) => g !== member)
                    )
                  }
                >
                  {member}
                </CheckRow>
              ))}
            </fieldset>
          </>
        )}
      </article>
    </div>
  )
}
