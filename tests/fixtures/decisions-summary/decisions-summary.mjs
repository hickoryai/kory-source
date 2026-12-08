// Format the Decisions section.
// The investigate review mode classifies. This script only prints the rows.
// Findings are always empty. A decision row is not a review comment.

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
    } else if (verdict === "extrapolates" || verdict === "extrapolated-without-approval") {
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
    if (contradictions.length > 0 || extrapolations.length > 0) {
      lines.push("These rows are FYI. They do not block a merge.", "");
    }
    if (contradictions.length > 0) {
      lines.push("contradicted-without-approval");
      for (const row of contradictions) lines.push(...contradictionLines(row), "");
    }
    if (extrapolations.length > 0) {
      lines.push("extrapolates");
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
  return { section, findings: "" };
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
  return [
    `- ${shownId(row)}`,
    `- ${relationSentence(oneLine(row?.relation))}`,
    `- Human: "${shownQuote(row?.human_clause)}"`,
    `- This PR: "${shownQuote(row?.pr_clause)}"`,
  ];
}

function extrapolationLines(row) {
  const lines = [`- Who: ${whoMade(row)}`];
  const id = decisionId(row);
  const human = quote(row?.human_clause);
  const pairIncomplete = (id === "") !== (human === "");
  if (id !== "" || pairIncomplete) lines.push(`- ${id === "" ? MISSING : id}`);
  lines.push(`- Human: "${human === "" ? MISSING : human}"`);
  lines.push(`- This PR: "${shownQuote(row?.pr_clause)}"`);
  return lines;
}

function whoMade(row) {
  const kind = oneLine(row?.author_kind);
  if (kind === "human" || kind === "agent") return kind;
  return "unknown";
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

function relationSentence(relation) {
  if (relation === "narrows" || relation === "widens" || relation === "reverses") {
    return `This pull request ${relation} a human decision without a human approval.`;
  }
  return "This pull request contradicts a human decision without a human approval.";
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
