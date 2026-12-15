// Who wrote a registry record: a person, an agent (and whose), or unknown.
// Shared by the Decisions and Work pages (fork-owned; see FORK.md).

import type { AgentAttribution, RegistryObject } from "@/lib/api/registry"

/** The robot that marks bot-authored comments; agent records use it too. */
export const ROBOT = "🤖"

/**
 * "Owner's Claude agent in Kory Code", from stored attribution only. A missing
 * owner reads "unknown owner"; a missing agent or place is left out, never guessed.
 */
export function agentName(attr: AgentAttribution | null | undefined): string {
  const where = attr?.where ? ` in ${attr.where}` : ""
  if (attr?.owner) return `${attr.owner}'s ${attr.agent ? `${attr.agent} agent` : "agent"}${where}`
  return `${attr?.agent ? `${attr.agent} agent` : "Agent"}${where}, unknown owner`
}

export type Who = { kind: "person" | "agent" | "unknown"; name: string }

/** A person record that stores no name, or only a session id, as older records do. */
export const UNNAMED_PERSON = "A person (name not recorded)"
const SESSION_ID = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i

/** A stored author or decider as a person's name, never a bare session id. */
export function personName(value: string | null | undefined): string {
  const name = (value ?? "").trim()
  return !name || SESSION_ID.test(name) ? UNNAMED_PERSON : name
}

/**
 * Who made a record. A person is a human author at the explicit_human tier.
 * An agent author or an agent_authored tier is an agent. Anything else is
 * unknown. An agent's record never reads as a person's.
 */
export function whoOf(
  obj: Pick<RegistryObject, "author_kind" | "author" | "authority_tier" | "agent_attribution">,
): Who {
  if (obj.author_kind === "agent" || obj.authority_tier === "agent_authored") {
    return { kind: "agent", name: agentName(obj.agent_attribution) }
  }
  if (obj.author_kind === "human" && obj.authority_tier === "explicit_human") {
    return { kind: "person", name: personName(obj.author) }
  }
  return { kind: "unknown", name: "Unknown author" }
}

/**
 * Who decided a record: the agent's label for an agent's own record (it stores
 * no name), else the stored decider as a person's name.
 */
export function decidedBy(
  obj: Pick<RegistryObject, "author_kind" | "author" | "authority_tier" | "agent_attribution" | "decided_by">,
): string {
  const who = whoOf(obj)
  const name = personName(obj.decided_by)
  // An agent's own record stores no decider, or (older records) its session id.
  if (who.kind === "agent" && name === UNNAMED_PERSON) return who.name
  return name
}

/** One or two capital letters for an avatar: "Jordan Patel" → "JP", "pat.lee@x" → "PL". */
export function initials(name: string): string {
  const base = name.includes("@") ? name.split("@")[0] : name
  const words = base.split(/[\s._-]+/).filter(Boolean)
  if (words.length >= 2) return (words[0][0] + words[1][0]).toUpperCase()
  return (words[0] ?? "?").slice(0, 2).toUpperCase()
}
