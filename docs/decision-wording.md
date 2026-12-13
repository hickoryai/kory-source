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
| `plain_title`, `plain_summary` | What the decision is, in plain words. The import job fills them. Callers of `put_decision` and source imports cannot set them directly. Written plain text is still scrubbed of people's words. |
| `wording_source` | `hand_typed`, `prompt_answer` or `bot_steering`. Empty means not classified yet. An empty value reads as `hand_typed` with no typist, which nobody may read. |
| `typed_by` | The typist of a `hand_typed` record, in lower case. Returned only to that person. |

Until a plain title and summary are written, the plain wording shows
`A decision recorded on <date>` (or `A recorded decision` if undated) and
`A plain summary has not been written yet.` Editing the original title, summary,
or body clears both plain fields in the same write.

## Generating plain summaries

Run `python -m mira.registry.plain_summaries run --apply` as the last step of
the registry import job, after owner corrections. In grouped source imports,
select `plain_summaries` for the import operator. It runs after the other
selected sources. Live decisions are picked up by the next import pass.

| Import job setting | Behavior |
| --- | --- |
| `REGISTRY_PLAIN_SUMMARIES` | Enables the pass. Defaults to off. |
| `REGISTRY_PLAIN_SUMMARIES_HAND_TYPED` | Includes classified hand-typed decisions, in separate batches. Defaults to off and requires the main switch. |
| `REGISTRY_PLAIN_SUMMARY_MODEL` | Selects the seat model using the router's advertised model ID. Falls back to `REGISTRY_EXTRACTION_MODEL`, then the indexing model, then the configured model. |
| `REGISTRY_PLAIN_SUMMARY_MAX_CALLS` | Limits each pass to 40 calls by default. |
| `REGISTRY_PLAIN_SUMMARY_BUDGET_SECONDS` | Limits each pass to 900 seconds by default. |

The admitted import worker answers one batch at a time. Recent edits go first,
followed by the oldest decisions without summaries. A failed item gets one
retry. After two failures for the same wording and prompt version, it waits
24 hours before it is eligible again. An incomplete pass exits with status 1.
Run `python -m mira.registry.plain_summaries report` to see the latest coverage
counts and most common error codes.

When hand-typed generation is enabled, its input is sent to the configured
import worker. Those traces carry the instructions, item ids, text hashes and
lengths, model, token usage, and outcome counts. Bot and prompt-answer traces
also carry their prompts. None of the traces record model replies. The import
job deletes the work row when it reads the reply or failure. At the start of
each pass it also removes failed and expired rows left behind by earlier runs.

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

Hand-typed text includes:

- a `hand_typed` record's title, summary, body, rationale and alternatives;
- the owner words a session forwards to approve `supersede_decision`,
  `resolve_conflict`, `link_work` or `link_anchor` (`owner_message` source
  revisions);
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
  counted and paged on the text the reader is shown.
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

Until plain summaries exist, a judge that runs on a seat compares a
hand-typed record by its placeholder, so it can miss a contradiction with that
record.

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
