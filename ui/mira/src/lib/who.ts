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
    return { kind: "person", name: obj.author || "A person" }
  }
  return { kind: "unknown", name: "Unknown author" }
}

/** One or two capital letters for an avatar: "Jordan Patel" → "JP", "pat.lee@x" → "PL". */
export function initials(name: string): string {
  const base = name.includes("@") ? name.split("@")[0] : name
  const words = base.split(/[\s._-]+/).filter(Boolean)
  if (words.length >= 2) return (words[0][0] + words[1][0]).toUpperCase()
  return (words[0] ?? "?").slice(0, 2).toUpperCase()
}
