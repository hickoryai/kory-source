// Format the Decisions section and its blocker findings.
// The investigate review mode classifies. This script only prints the rows.

import { realpathSync } from "node:fs";
import { pathToFileURL } from "node:url";

const UNCHECKED = "Decisions were not checked.";

export function formatDecisions(input) {
  if (!isReview(input)) return { section: UNCHECKED, findings: "" };
  const rows = Array.isArray(input.rows) ? input.rows : [];
  const contradictions = [];
  const extrapolations = [];
  const approved = [];
  const history = [];
  for (const row of rows) {
    const verdict = oneLine(row?.verdict);
    if (verdict === "contradicted-without-approval") {
      contradictions.push(row);
    } else if (verdict === "extrapolated-without-approval") {
      extrapolations.push(row);
    } else if (input.decision_changes === true && verdict === "changed-with-approval" && keepApproved(row)) {
      approved.push(row);
    } else if (input.decision_changes === true && verdict === "implicitly-superseded" && decisionId(row) !== "") {
      history.push(row);
    }
  }
  const lines = ["## Decisions", ""];
  if (contradictions.length === 0 && extrapolations.length === 0 && approved.length === 0 && history.length === 0) {
    lines.push("No decision changes.");
  } else {
    if (contradictions.length > 0) {
      lines.push("contradicted-without-approval");
      for (const row of contradictions) lines.push(...contradictionLines(row), "");
    }
    if (extrapolations.length > 0) {
      lines.push("extrapolated-without-approval");
      for (const row of extrapolations) lines.push(...extrapolationLines(row), "");
    }
    if (approved.length > 0) {
      lines.push("changed-with-approval");
      for (const row of approved) lines.push(...approvedLines(row), "");
    }
    if (history.length > 0) {
      lines.push("implicitly-superseded");
      for (const row of history) lines.push(historyLine(row));
      lines.push("");
    }
  }
  const section = lines.join("\n").replace(/\n+$/, "");
  const findings = [...contradictions.map(findingBlock), ...extrapolations.map(extrapolationBlock)].join("\n\n");
  return { section, findings };
}

function isReview(input) {
  return (
    Boolean(input) &&
    typeof input === "object" &&
    input.mode === "review" &&
    input.registry === "ok" &&
    Array.isArray(input.rows)
  );
}

const MISSING = "(missing from investigate output)";
const INCOMPLETE = "The investigate row was incomplete; a person must check it.";

function keepApproved(row) {
  if (oneLine(row?.relation) === "extrapolates") return isApprovedExtrapolation(row);
  return decisionId(row) !== "" && row.approval === "human" && oneLine(row.approver) !== "" && link(row) !== "";
}

function isApprovedExtrapolation(row) {
  return (
    oneLine(row?.relation) === "extrapolates" &&
    row?.approval === "human" &&
    decisionId(row) !== "" &&
    quote(row?.human_clause) !== "" &&
    quote(row?.pr_clause) !== ""
  );
}

function contradictionLines(row) {
  return [`- ${shownId(row)}`, `- Human: "${shownQuote(row?.human_clause)}"`, `- This PR: "${shownQuote(row?.pr_clause)}"`];
}

function extrapolationLines(row) {
  const lines = [];
  const id = decisionId(row);
  const human = quote(row?.human_clause);
  const pairIncomplete = (id === "") !== (human === "");
  if (id !== "" || pairIncomplete) lines.push(`- ${id === "" ? MISSING : id}`);
  if (human !== "" || pairIncomplete) lines.push(`- Human: "${human === "" ? MISSING : human}"`);
  lines.push(`- This PR: "${shownQuote(row?.pr_clause)}"`);
  return lines;
}

function approvedLines(row) {
  if (!isApprovedExtrapolation(row)) {
    return [`- ${decisionId(row)} approved by ${oneLine(row.approver)}. ${link(row)}`];
  }
  const who = oneLine(row.approver);
  const url = link(row);
  let lead = `- ${decisionId(row)} approved this extrapolation`;
  if (who !== "") lead += ` by ${who}`;
  lead += ".";
  if (url !== "") lead += ` ${url}`;
  return [lead, `- Human: "${quote(row.human_clause)}"`, `- This PR: "${quote(row.pr_clause)}"`];
}

function historyLine(row) {
  return `- ${decisionId(row)}. History.`;
}

function findingBlock(row) {
  const { path, line } = anchor(row);
  const lines = [
    "🛑 Blocker — must fix before merge",
    `${path}:${line}`,
    "Contradicts a human decision",
    "",
    relationSentence(oneLine(row.relation)),
    `Human (${shownId(row)}): "${shownQuote(row?.human_clause)}"`,
    `This PR: "${shownQuote(row?.pr_clause)}"`,
  ];
  if (contradictionIncomplete(row)) lines.push(INCOMPLETE);
  lines.push("A person has to keep the human decision, supersede it, or defer. Merging does not resolve this.");
  return lines.join("\n");
}

function extrapolationBlock(row) {
  const { path, line } = anchor(row);
  const id = decisionId(row);
  const human = quote(row?.human_clause);
  const pairIncomplete = (id === "") !== (human === "");
  const lines = [
    "🛑 Blocker — must fix before merge",
    `${path}:${line}`,
    "Extrapolates without a human approval",
    "",
    "This pull request extrapolates without a human approval.",
  ];
  if (human !== "" || pairIncomplete) {
    const clause = human === "" ? MISSING : human;
    lines.push(id === "" ? `Human (${MISSING}): "${clause}"` : `Human (${id}): "${clause}"`);
  }
  lines.push(`This PR: "${shownQuote(row?.pr_clause)}"`);
  if (extrapolationIncomplete(row)) lines.push(INCOMPLETE);
  lines.push("A later human decision has to approve this. Merging does not resolve this.");
  return lines.join("\n");
}

function relationSentence(relation) {
  if (relation === "narrows" || relation === "widens" || relation === "reverses") {
    return `This pull request ${relation} a human decision without a human approval.`;
  }
  return "This pull request contradicts a human decision without a human approval.";
}

function anchor(row) {
  const raw = oneLine(row?.file_anchor);
  if (raw === "") return { path: "pull_request", line: 1 };
  const lined = raw.match(/^(.*):(\d+)$/);
  if (lined && lined[1] !== "" && Number(lined[2]) > 0) return { path: lined[1], line: Number(lined[2]) };
  const space = raw.indexOf(" ");
  if (space > 0) return { path: raw.slice(0, space), line: 1 };
  return { path: raw, line: 1 };
}

function oneLine(value) {
  return typeof value === "string" ? value.replace(/[\r\n]+/g, " ").trim() : "";
}

function quote(value) {
  return oneLine(value);
}

function shownQuote(value) {
  const text = quote(value);
  return text === "" ? MISSING : text;
}

function shownId(row) {
  const id = decisionId(row);
  return id === "" ? MISSING : id;
}

function contradictionIncomplete(row) {
  return decisionId(row) === "" || quote(row?.human_clause) === "" || quote(row?.pr_clause) === "";
}

function extrapolationIncomplete(row) {
  const id = decisionId(row);
  const human = quote(row?.human_clause);
  if (quote(row?.pr_clause) === "") return true;
  return (id === "") !== (human === "");
}

function link(row) {
  return oneLine(row?.source_url);
}

function decisionId(row) {
  return oneLine(row?.decision_id);
}

function readStdin() {
  return new Promise((resolve, reject) => {
    const chunks = [];
    process.stdin.on("data", (chunk) => chunks.push(chunk));
    process.stdin.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
    process.stdin.on("error", reject);
  });
}

async function main() {
  const raw = await readStdin();
  const input = JSON.parse(raw);
  const { section, findings } = formatDecisions(input);
  process.stdout.write(section);
  if (findings) process.stdout.write(`\n\n${findings}`);
  process.stdout.write("\n");
}

function isCli() {
  if (!process.argv[1]) return false;
  try {
    return import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href;
  } catch {
    return false;
  }
}

if (isCli()) {
  main().catch((error) => {
    console.error(error.message);
    process.exit(1);
  });
}
