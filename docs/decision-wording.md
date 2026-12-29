# Decision wording: plain text for everyone, a person's words only for them

Every decision in the registry shows, in this order:

1. a **plain title**;
2. **What it says**, a plain summary;
3. exactly one original wording:
   - **Exact wording (visible only to you)**: a person typed it. Only that
     person reads it. Everyone else sees one muted line saying so.
   - **Prompt answer**: a person picked one of the options a bot's question
     offered. Everyone reads it.
   - **Bot steering**: an LLM wrote it. Everyone reads it, with any of a
     person's words it quotes or copies replaced by
     `[their exact words are hidden]`.

## Fields

Migration `017_decision_wording.sql` adds four columns to `registry_decisions`:

| Column | Meaning |
| --- | --- |
| `plain_title`, `plain_summary` | What the decision is, in plain words. The creating session sends both with `put_decision`. LLM extractors return both with the extracted decision. Written plain text is still scrubbed of people's words. |
| `wording_source` | `hand_typed`, `prompt_answer` or `bot_steering`. Empty means not classified yet. An empty value reads as `hand_typed` with no typist, which nobody may read. |
| `typed_by` | The typist of a `hand_typed` record, in lower case. Returned only to that person. |

Until a plain title and summary are written, others see
`A decision recorded on <date>` and `A plain summary has not been written yet.`
They never see the hand-typed wording instead.

The same two placeholders replace a plain title or plain summary when hiding a
person's words leaves nothing readable in it. Each field is judged alone, and a
field with any readable word stays as it is. When nothing readable is left of a
bot's original text, `wording.visible` is false and `wording.text` is the
scrubbed text: hidden markers and any punctuation around them. The `title`,
`summary` and `body` fields keep their markers.

Imports cut a title from the start of the text at a fixed length. A person's
words cut short, or a quotation with no closing mark, no longer match on their
own. So a bot's title or stored plain title that is the start of its own
`summary` or `body` also hides whatever that text hides at the same place. The
rest of the title stays, including a cut word that the full text shows. Search
does not match the hidden part.

Every presented decision also carries `plain_title_written` and
`plain_summary_written`. Each is false when no plain text is stored, or when
what is left after scrubbing is only hidden markers. The value in `plain_title`
or `plain_summary` is then a stand-in: a placeholder, a bot's original wording,
or the typist's own words. The dashboard shows "Plain summary not written yet"
in muted text instead of presenting a stand-in as a summary.

## Writing and filling plain wording

Send `plain_title` and `plain_summary` alongside the existing decision fields.
Use one line and at most 70 characters for the title and at most 320 characters
for the summary. Paraphrase the decision without copying four consecutive words
of its hand-typed wording. A supplied pair must pass validation for the write
to succeed. Older clients can omit the pair.

Registry import operators can fill missing summaries through two MCP tools.
The registry JWT issuer must sign a subject that the deployment lists under
`import_operators`. Repository-scoped tokens cannot call these tools.

| Tool | Arguments | Result |
| --- | --- | --- |
| `list_missing_plain_summaries` | Optional `after` cursor and integer `limit` from 1 to 50 (default 50) | Items in decision ID order with `id`, `wording_source`, `original_wording`, `plain_title` and `plain_summary`. Pass back `next_cursor` as `after` to continue. A null cursor ends the walk. |
| `set_decision_plain_summary` | `decision_id`, `plain_title` and `plain_summary` | Fills the pair against the current original wording. An identical retry succeeds. |

These tools cover the admitted corpus and decisions created directly in the
registry on the same deployment. Only the operator list returns the original
hand-typed wording for this backfill. The setter leaves the original fields and
their visibility unchanged.

For a one-time model-written fill of the same pair, see
[plain-wording-backfill.md](plain-wording-backfill.md).

## Who reads a person's words

The reader is identified the way each surface already identifies it:

- **Dashboard and REST API:** the signed-in account's username. With Google
  sign-in, that is the account's email.
- **MCP:**
  - A person's token: its `sub` and its `owner` claim.
  - An agent's token: only its `owner` claim, because a person's own agent
    sessions act for that person.
  - An agent token with no `owner` reads nobody's words.

Bot text and plain text are scrubbed of three kinds of passage:

- any quotation (it may wrap across lines) or `>` block of at least three
  words;
- copies of the hand-typed words linked to the record, including quotes, owner
  words and related records;
- any run of six words copied from any person's hand-typed decision, linked or
  not, including its alternatives.

The six-word runs live in one in-memory index per database, shared by every
reader. Before any text is scrubbed, a reader checks a one-row stamp of the
hand rows. It holds the row count and the newest `updated_at`. On SQLite and
MySQL it also holds the total length of the texts, typists and kinds, and on
PostgreSQL the stored row versions. When the stamp has changed, the reader
compares each hand row's signature (typist, kind, `updated_at`, and the length
of each text) and reads again only the rows whose signature changed. What this
can miss is in [decision-search.md](decision-search.md#words-a-reader-may-not-see).
The index is built at startup. After that, no timer starts a full pass: only a
read does. The pass reads every hand row again, but works out word runs only for
rows whose content differs. Building every run again kept the interpreter busy
long enough to delay each search on the server.

The age of the index, counted from its last full pass, decides what a read does:

- **Four minutes or more, but under five:** a read on the registry's shared
  connection starts the pass in the background and does not wait for it.
- **Five minutes or more:** a read on any connection does the pass itself before
  it answers, even if a background pass is still running. If another read is
  already doing one, it waits for that pass or does its own.

So no read answers from an index that was already five minutes old when it
checked. A change that alters no signature is caught, at the latest, by the
first read that finds the index five minutes old. While nothing reads, no new
full pass starts, but a background pass already running can still finish and
update the index.

The index holds each run as a number, its 64-bit hash, and not as words. Python's
full garbage collection visits every tuple, set and dict it tracks, and stops the
whole server meanwhile. With millions of runs that took about half a second. It does
not visit plain numbers. If two runs ever had the same hash, the index would hide a
little too much, never too little.

Hand-typed text includes:

- a `hand_typed` record's title, summary, body, rationale and alternatives;
- the owner words a session forwards to approve `supersede_decision`,
  `retire_decision`, `resolve_conflict`, `link_work` or `link_anchor`
  (`owner_message` source revisions);
- quotes of a person's messages kept as decision evidence;
- a judge's quoted clause of a `hand_typed` record;
- the stored source text around these: session transcripts, owner messages,
  and sources a person authored.

## Every output

- **REST API:** every route under `/api/registry` that returns JSON passes
  through `wording.present` for the signed-in account.
- **MCP:** every tool result passes through `wording.present` for the caller.
- **Search:** a person's hand-typed wording matches only for that person, so a
  search never confirms someone else's exact words. A word search is matched,
  counted and paged on the text the reader is shown. Placeholder words never
  count as a match.
- **Text that leaves the service:**
  - the review prompt's registry block;
  - the review's `search_decisions` tool;
  - the secondary review's decision reads;
  - the contradiction judge, when a requester's or an import worker's seat runs
    it;
  - review hits in `/api/reviews`, the report and the gate CLI;
  - question narratives.

  All of these carry only what anyone may read. A judge that runs inside the
  service reads the full text, and its stored clauses are hidden on the way out.

  One exception: the judge of `check_text_decisions` reads the exact words of
  every decision the verified person authored, in that person's own session. It
  also reads the exact words of the other authors' shared decisions that it
  compares (`docs/decision-challenges.md`). The
  result quotes them only to the person who typed them.

Until plain summaries exist, a judge that runs on a seat compares a
hand-typed record by its placeholder, so it can miss a contradiction with that
record. `check_text_decisions` has no such gap.

## Classifying stored records

A record is classified when it is written:

- a person's own call stores `hand_typed`;
- an agent's call stores `bot_steering`;
- imports classify each record from what they store.

The registry jobs classify older and copied rows (`wording_source = ''`) in
short committed batches after startup and hourly. The rules, first match wins:

1. **A structured answer from session history** is a `prompt_answer` only when
   its file shows the answer was an offered option. The answered event must
   carry the MCP `requestedSchema`, and every value must be one of its `enum`
   or `oneOf` options. An answer typed into a free-text or "Other" field is
   `hand_typed`, and so is any answer stored without the schema. An answer the
   relay gave is `bot_steering`.
2. **An LLM wrote the stored text** (`bot_steering`) when any of these holds:
   - an agent authored it;
   - the extractor restated it (`basis = migration`);
   - it is a `:agent-summary` record;
   - a person is its author, but its text is a model's paraphrase. This covers
     an agent's record that quotes a person, and a record a person confirmed
     as theirs.
3. **Otherwise a person typed it** (`hand_typed`). The typist is taken from the
   first of these that exists:
   - the session history's admitted subject;
   - the human author attribution;
   - an author column that holds an email.

   With none of them, nobody reads it.
