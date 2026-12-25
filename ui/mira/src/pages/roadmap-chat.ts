// The chat each action would start. Plain text: the reader copies it into Kory Code.

import type { Packet } from "@/lib/api/roadmap"

import { BRIEF_WORDS, dated, fmt, plural } from "./roadmap-model"

export const STEER = "Steer in Kory Code"

export const ACTIONS: Record<string, string[]> = {
  Late: ["Ask the owner", "Move the date", "Cut scope", "Add a box"],
  Conflict: ["Move this date", "Move the other date"],
  "No proof": ["Ask for the rollout", "Send back to Building"],
  "Stale proof": ["Ask why use stopped"],
  "No owner": ["Assign a person"],
  "No measure": ["Pick a measure", "Define a measure"],
  "Brief to approve": ["Approve brief", "Send back"],
  "New system proposed": ["Approve new system", "Use an existing system"],
  "Decision due": ["Record the decision"],
  "Conversation to hold": ["Draft the questions", "Record the answer"],
  "User test to run": ["Invite the tester", "Record the result"],
}

/** The thing a chat is about. */
export interface Subject {
  name: string
  kind: string
  /** How the agent tools find it, such as `roadmap "library", item "cp-cards"`. */
  reference: string
  /** "Owner", "Sponsor" or "Decision owner"; empty to leave the line out. */
  role: string
  owner: string
  asOf: string
  facts: string[]
  /** The "Needs you" types that apply. */
  types: string[]
  proposes?: string
  decision?: string
}

export function chatText(action: string, s: Subject): string {
  const who = s.owner || (s.role === "Sponsor" ? "the leader" : "the sponsor")
  const asks: Record<string, string> = {
    [STEER]: "Help me steer this item. Read the facts, then tell me what you would do next.",
    "Ask the owner": `Ask ${who} why this is late and when it will ship. Show me the message before you send it.`,
    "Move the date": "Propose a new date for this item. Show me what else that date moves before you change it.",
    "Cut scope": "Show me what we can leave out so this ships sooner. Say what staff would lose.",
    "Add a box": "Put one more box on this item. If none is free, show me what it would stop.",
    "Move this date": "Move this date. Show me what else it moves.",
    "Move the other date": "Move the date of what this item needs. Tell me if its owner can make that date.",
    "Ask for the rollout": `Ask ${who} for the rollout plan: who gets it, who trains them and by when.`,
    "Send back to Building": "This does not work for staff yet. Send it back to Building and list what must change.",
    "Ask why use stopped": `Find out why staff stopped using this. Check the usage first, then ask ${who}.`,
    "Assign a person": `Assign ${s.role === "Sponsor" ? "a sponsor" : "an owner"}. Show me who has the most free capacity and what they own now.`,
    "Pick a measure": "Find measures in the KPI registry that prove this goal. Give me the best two.",
    "Define a measure": "The KPI registry may have no measure for this goal. Draft one, with a start value and a target.",
    "Approve brief": "I approve this brief. Record it, then start the build when a box is free.",
    "Send back": "Send this brief back. My note: ",
    "Approve new system": `I approve ${s.proposes || "the new system"}. Record why no existing system covers it.`,
    "Use an existing system": `Do not build ${s.proposes || "the new system"}. Rewrite the brief to use what exists, then show it to me again.`,
    "Draft the questions": "Draft the questions for this conversation. Keep it to five. Tell me what you already found.",
    "Record the answer": "I held this conversation. Ask me for the answer, then update the requirements.",
    "Invite the tester": "Invite the tester and send the script. Offer two times this week.",
    "Record the result": "The user test ran. Ask me for the result and record it on this item.",
    "Record the decision": `Record my decision on “${s.decision ?? ""}”. Ask me for the answer and the reason.`,
  }
  const lines = [`Item: ${s.name} (${s.kind})`, `Roadmap tools: ${s.reference}`]
  if (s.role) lines.push(`${s.role}: ${s.owner || "nobody yet"}`)
  lines.push(`Facts on ${s.asOf}: ${s.facts.join(" ")}`)
  return `${asks[action]}\n\n${lines.join("\n")}`
}

/** What a chat about one item says about it. */
export function itemSubject(roadmap: string, packet: Packet, asOf: string): Subject {
  const item = packet.item
  const build = (packet.parts[3]?.content ?? {}) as Record<string, unknown>
  const facts = [
    `${item.word}${item.late_days ? `, ${plural(item.late_days, "day")}` : ""}, due ${dated(item, asOf)}.`,
    `${BRIEF_WORDS[item.brief]}.`,
  ]
  return {
    name: item.title,
    kind: item.kind === "deliverable" ? `deliverable of ${item.milestone ?? item.initiative.name}` : `checkpoint of ${item.initiative.name}`,
    reference: `roadmap "${roadmap}", item "${item.key}"`,
    role: "Owner",
    owner: item.owner?.name ?? "",
    asOf: fmt(asOf, asOf),
    facts,
    types: packet.needs_types,
    proposes: typeof build.proposes === "string" ? build.proposes : "",
  }
}
