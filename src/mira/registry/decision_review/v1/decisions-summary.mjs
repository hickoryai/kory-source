// Format the Decisions section.
// The investigate review mode classifies. This script prints one short
// plain-language note per behavior change. Every change that departs from a decision and
// each major change nobody asked for prints once more as a Blocker under the section.
// Neither names registry ids or verdicts, and a change a person asked for, or a
// smaller addition, prints nothing. Kory Source's automatic review posts its own inline Blockers, so it keeps
// only the section.
// With KORY_SOURCE_DECISION_CHECKS=off, only a change that breaks a protected rule or
// does what a person explicitly prohibited prints as a Blocker.

import { realpathSync } from "node:fs";
import { pathToFileURL } from "node:url";

const UNCHECKED = "Decisions were not checked.";
const CONFLICT_VERDICTS = new Set(["contradicted-without-approval"]);
const NEW_BEHAVIOR_VERDICTS = new Set(["extrapolates", "extrapolated-without-approval"]);
const CHECKS_ON = (process.env.KORY_SOURCE_DECISION_CHECKS ?? "").trim().toLowerCase() !== "off";
const BLOCKS = "blocks the merge until settled";
const NO_EFFECT = "for information, does not block";
const ONLY_SMALL = "No large decision changes. Smaller ones were screened out.";
const SOME_SMALL = "Smaller decision changes were screened out.";
const NOT_SCREENED =
  "A possible conflict with a past decision was not screened, so it is not shown.";
const GO_ON = "Next: write it as an assumption in the pull request description and go on.";
const PROTECTED = new Set(["production_data", "access_control", "secrets"]);
const STAKES = new Set(["money", "access", "safety", "data", "hard_to_undo"]);
const VERDICT_WORDS =
  /\b(?:contradicted-without-approval|extrapolated-without-approval|changed-with-approval|implicitly-superseded)\b/g;
const REGISTRY_ID = /\b(?:reg|dec|cpt|evd|doc)_[A-Za-z0-9_]+/g;
const HAS_REGISTRY_ID = /\b(?:reg|dec|cpt|evd|doc)_[A-Za-z0-9_]+/;
const SAFE_SOURCE_URL = /^https?:\/\/[^\s()<>\[\]`]+$/i;
const ISO_DATE = /^(\d{4})-(\d{2})-(\d{2})(?:$|[T ])/;
const MONTHS = [
  "January", "February", "March", "April", "May", "June",
  "July", "August", "September", "October", "November", "December",
];
const HARD_BREAK = "  \n";
const NOT_DESCRIBED = "The review did not describe this change in plain words.";
const NO_FACTS = "someone (name not recorded)";
const UNNAMED_PERSON = "a person (name not recorded)";
const BADGE = "🛑 Blocker — must fix before merge";
const NO_PLACE = "the pull request as a whole";

export function formatDecisions(input) {
  if (!isReview(input)) return { section: UNCHECKED, findings: "" };
  let conflicts = [];
  let additions = [];
  let hidden = false;
  let waiting = false;
  for (const item of input.rows) {
    const row = item && typeof item === "object" && !Array.isArray(item) ? item : {};
    const verdict = oneLine(row.verdict);
    if (CONFLICT_VERDICTS.has(verdict)) {
      if (screenedOut(row)) hidden = true;
      else if (unscreened(row)) waiting = true;
      else mergeConflict(conflicts, row);
    } else if (NEW_BEHAVIOR_VERDICTS.has(verdict) && isNewBehavior(row)) {
      mergeAddition(additions, row);
    }
  }
  // One note per change. A conflict that no longer blocks never hides new behavior that does.
  const blocking = new Set(additions.filter((note) => note.stops).map((note) => note.key));
  conflicts = conflicts.filter((note) => note.stops || !blocking.has(note.key));
  const taken = new Set(conflicts.map((note) => note.key));
  additions = additions.filter((note) => !taken.has(note.key));
  const notes = [...conflicts.map(conflictNote), ...additions.map(additionNote)];
  const findings = [
    ...conflicts.filter((note) => note.stops).map(conflictBlocker),
    ...additions.filter((note) => note.stops).map(additionBlocker),
  ];
  const lines = ["## Decisions", ""];
  if (notes.length > 0) lines.push(notes.join("\n\n"));
  if (hidden) lines.push(notes.length > 0 ? "\n" + SOME_SMALL : waiting ? SOME_SMALL : ONLY_SMALL);
  if (!notes.length && !hidden && !waiting) lines.push("No decision changes.");
  if (waiting) lines.push(lines[lines.length - 1] === "" ? NOT_SCREENED : "\n" + NOT_SCREENED);
  return { section: lines.join("\n"), findings: findings.join("\n\n") };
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

// A smaller addition is no finding. A row that names no size still counts.
function isNewBehavior(row) {
  return row.requested !== true && row.approval !== "human" && oneLine(row.major_change) !== "none";
}

// New behavior stops the merge only while the checks are on.
function additionStops() {
  return CHECKS_ON;
}

// Whether the reviewer's steps say that this conflict stops the merge. A row without them
// is a note, unless the checks are on. With them on, a real, large conflict stops it too, and
// a small one is a note. `passed`: the owner accepted these words, which never covers a
// protected rule, or with the checks on a row without valid steps.
function stops(row) {
  const steps = field(row.screening);
  if (!validSteps(steps) && (CHECKS_ON || !knownStop(steps))) return CHECKS_ON;
  if (!realConflict(steps)) return false;
  if (PROTECTED.has(steps.protected)) return true;
  if (row.passed === true) return false;
  return steps.prohibits_exact_action === true || (CHECKS_ON && steps.stakes.length > 0);
}

function realConflict(steps) {
  return (
    steps.same_subject === true && steps.both_hold === false &&
    (steps.standing_rule === true || steps.prohibits_exact_action === true)
  );
}

// Whether steps that are not complete still show a protected rule or a prohibition. Such a
// conflict stops the merge whatever it would cost, so `stakes` can be missing.
// A prohibition stops it whatever kind of rule it is, so then `protected` and
// `standing_rule` can be missing too.
function knownStop(steps) {
  const known = steps.standing_rule === true && PROTECTED.has(steps.protected);
  return (
    steps.same_subject === true && steps.both_hold === false &&
    (known || steps.prohibits_exact_action === true)
  );
}

function validSteps(steps) {
  const answers = [
    steps.same_subject, steps.standing_rule, steps.both_hold, steps.prohibits_exact_action,
  ];
  return (
    answers.every((answer) => typeof answer === "boolean") &&
    (steps.protected === "none" || PROTECTED.has(steps.protected)) &&
    Array.isArray(steps.stakes) && steps.stakes.every((stake) => STAKES.has(stake))
  );
}

// Whether the steps say that this conflict is not real or not large. Only a real, large one
// reaches a person.
function screenedOut(row) {
  const steps = field(row.screening);
  if (CHECKS_ON || !validSteps(steps)) return false;
  return (
    !realConflict(steps) ||
    (steps.protected === "none" && !steps.prohibits_exact_action && steps.stakes.length === 0)
  );
}

// Whether nothing says if this conflict is real and large. One line says so.
function unscreened(row) {
  const steps = field(row.screening);
  return !CHECKS_ON && !validSteps(steps) && !knownStop(steps);
}

function mergeConflict(notes, row) {
  const change = behavior(row);
  const source = earlierOf(row);
  const earlier = sourceText(source, true);
  const key = change ? behaviorKey(change) : "\0" + earlier;
  for (const note of notes) {
    if (note.key === key) {
      if (hasFacts(source) && !note.earlier.includes(earlier)) {
        note.earlier = note.earlier.filter((item) => item !== NO_FACTS);
        note.earlier.push(earlier);
      }
      note.chooser = betterChooser(note.chooser, conflictChooser(row));
      if (stops(row) && !note.stops) {
        note.stops = true;
        note.place = clean(row.file_anchor);
      }
      return;
    }
  }
  notes.push({
    key, behavior: change, earlier: [earlier], chooser: conflictChooser(row),
    place: clean(row.file_anchor), stops: stops(row),
  });
}

function mergeAddition(notes, row) {
  const change = behavior(row);
  const near = closest(row);
  const key = change ? behaviorKey(change) : "\u0001" + additionChooser(row) + "\u0001" + near;
  for (const note of notes) {
    if (note.key === key) {
      if (near && !note.closest.includes(near)) note.closest.push(near);
      note.chooser = betterChooser(note.chooser, additionChooser(row));
      if (additionStops() && !note.stops) {
        note.stops = true;
        note.place = clean(row.file_anchor);
      }
      return;
    }
  }
  notes.push({
    key, behavior: change, chooser: additionChooser(row), closest: near ? [near] : [],
    place: clean(row.file_anchor), stops: additionStops(),
  });
}

function conflictNote(note) {
  const title = `ℹ️ Decision note (${note.stops ? BLOCKS : NO_EFFECT})`;
  const next = note.stops ? [] : ["Next: go on with the work."];
  return [title, ...conflictFacts(note), ...next].join(HARD_BREAK);
}

function conflictFacts(note) {
  return [
    `What this PR changes: ${note.behavior || NOT_DESCRIBED}`,
    ...note.earlier.map((text) => `Earlier decision: ${text}`),
    `Who chose this PR's version: ${note.chooser || "not recorded"}`,
  ];
}

function conflictBlocker(note) {
  return blocker(
    note,
    "This change departs from an earlier decision",
    conflictFacts(note),
    "Follow the earlier decision, or have a person decide to change it.",
  );
}

function additionNote(note) {
  const title = `ℹ️ New behavior nobody asked for (${note.stops ? BLOCKS : NO_EFFECT})`;
  return [title, ...additionFacts(note), ...(note.stops ? [] : [GO_ON])].join(HARD_BREAK);
}

function additionFacts(note) {
  return [
    `What this PR adds: ${note.behavior || NOT_DESCRIBED}`,
    `Chosen by: ${note.chooser || "not recorded"}`,
    ...note.closest.map((text) => `Closest thing a person asked for: ${text}`),
  ];
}

function additionBlocker(note) {
  return blocker(
    note,
    "New behavior nobody asked for",
    additionFacts(note),
    "Remove this behavior, or have a person decide to keep it.",
  );
}

function blocker(note, title, facts, remedy) {
  return [BADGE, note.place || NO_PLACE, title, "", facts.join(HARD_BREAK), "", remedy].join("\n");
}

function behavior(row) {
  return clean(row.behavior);
}

function behaviorKey(text) {
  return text.toLowerCase().split(/\s+/).filter(Boolean).join(" ");
}

function field(value) {
  return value && typeof value === "object" && !Array.isArray(value) ? value : {};
}

function earlierOf(row) {
  const earlier = { ...field(row.earlier) };
  if (clean(earlier.quote) === "") earlier.quote = row.human_clause;
  if (url(earlier.url) === "") earlier.url = row.source_url;
  return earlier;
}

function closest(row) {
  const near = field(row.closest_request);
  if (!hasFacts(near)) return "";
  return sourceText(near, false);
}

function hasFacts(source) {
  return Boolean(
    clean(source.person) || date(source.date) || clean(source.source) || clean(source.quote) || url(source.url),
  );
}

function sourceText(source, withIn) {
  const parts = [clean(source.person) || NO_FACTS];
  const when = date(source.date);
  if (when) parts.push(when);
  const where = clean(source.source);
  if (where) parts.push(withIn ? `in ${where}` : where);
  let text = parts.join(", ");
  const said = clean(source.quote);
  if (said) text += `: "${said}"`;
  const link = url(source.url);
  if (link) text += ` (${link})`;
  return text;
}

function chooser(row) {
  const chosen = field(row.chosen_by);
  let kind = oneLine(chosen.kind);
  if (kind !== "person" && kind !== "agent") {
    const legacy = oneLine(row.author_kind);
    kind = legacy === "human" ? "person" : legacy === "agent" ? "agent" : "";
  }
  return { kind, chosen };
}

function agentLabel(chosen) {
  const model = clean(chosen.model);
  return model ? `the coding agent (${model})` : "the coding agent";
}

function betterChooser(current, incoming) {
  function rank(label) {
    if (!label) return 0;
    if (label === "the coding agent" || label === "the coding agent, not a person" ||
        label.startsWith(UNNAMED_PERSON)) return 1;
    return label.startsWith("the coding agent (") ? 2 : 3;
  }
  return rank(incoming) > rank(current) ? incoming : current;
}

function personLabel(chosen) {
  const person = clean(chosen.person) || UNNAMED_PERSON;
  const when = date(chosen.date);
  let text = when ? `${person}, ${when}` : person;
  const link = url(chosen.url);
  if (link) text += ` (${link})`;
  return text;
}

function conflictChooser(row) {
  const { kind, chosen } = chooser(row);
  if (kind === "agent") return `${agentLabel(chosen)}, not a person`;
  if (kind === "person") return personLabel(chosen);
  return "";
}

function additionChooser(row) {
  const { kind, chosen } = chooser(row);
  if (kind === "agent") return agentLabel(chosen);
  if (kind === "person") return personLabel(chosen);
  return "";
}

function date(value) {
  if (typeof value === "number") {
    if (!(value > 0)) return "";
    const moment = new Date(value * 1000);
    if (Number.isNaN(moment.getTime())) return "";
    return `${MONTHS[moment.getUTCMonth()]} ${moment.getUTCDate()}, ${moment.getUTCFullYear()}`;
  }
  const text = clean(value);
  const match = ISO_DATE.exec(text);
  if (!match) return text;
  const [year, month, day] = match.slice(1).map(Number);
  if (month < 1 || month > 12 || day < 1) return text;
  const lastDay = new Date(0);
  lastDay.setUTCFullYear(year, month, 0);
  if (day > lastDay.getUTCDate()) return text;
  return `${MONTHS[month - 1]} ${day}, ${year}`;
}

function url(value) {
  const link = oneLine(value);
  if (!SAFE_SOURCE_URL.test(link) || HAS_REGISTRY_ID.test(link)) return "";
  return link;
}

function clean(value) {
  const text = oneLine(value);
  if (text === "") return "";
  return text.replace(REGISTRY_ID, "").replace(VERDICT_WORDS, "").replace(/[ \t]{2,}/g, " ").trim();
}

function oneLine(value) {
  return typeof value === "string" ? value.replace(/[\r\n]+/g, " ").trim() : "";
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
