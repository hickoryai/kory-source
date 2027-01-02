# Changelog

All notable changes to Mira are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project
follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **A dry run of the scope backfill's `apply` and `undo`.** With `--dry-run` they check the
  owner's approval and each decision as the real commands do, print the same counts, and
  write nothing. See `docs/personal-scope-backfill.md`.
- **A proxy can forward an IAP assertion in `X-Kory-Source-IAP-Assertion`.** Cloud Run
  removes the standard IAP header from a proxy's request. The new header accepts only
  audiences in `AUTH_IAP_EXTRA_AUDIENCES`, with the same checks and listed-domain rule.
  Direct sign-in through IAP behaves as before. See `docs/sign-in.md`.

### Changed

- **A decision check finds more of the rules that matter to a plan.** A rare word in the plan
  also finds rules that use another form of it, where the prompt has room left: "sandboxes"
  finds a rule about a "sandbox". A word that is common in its other forms no longer counts
  as rare. The words of the ticket's request are no longer cut by their spelling or by the
  length of the plan. Two limits stay: the check reads the first 1,024 characters of each of
  the request's first eight records, and it matches a request word in its exact form only.
  Corrections from this session and from other sessions are compared newest first.
  Forms follow English spelling: "copy" and "copied" are one word, and "plan" and "plane"
  are two. When the time for the request's words runs out, the words read by then still count.
- **Long plans are checked faster.** Matching a plan's words against the owner's rules
  takes far less extra time for each different word in the plan. A short plan takes slightly
  longer than before.

- **A listed IAP audience admits only people from listed domains.** Set
  `AUTH_IAP_EXTRA_AUDIENCE_DOMAINS` to the Workspace domains of your people. A
  deployment that lists `AUTH_IAP_EXTRA_AUDIENCES` without it now refuses every
  assertion for those audiences. Service accounts are always refused for them.
  `AUTH_IAP_AUDIENCE` behaves as before. See `docs/sign-in.md`.

- **CI finishes sooner.** The test files are shared out by new timings, and each Python
  version runs in six parts and each MySQL version in eight. Every test still runs on
  every version.
- **The decision check runs at the same time as the rest of a review.** It used to start
  after the other checks ended. Every check still runs in full, and the review still posts
  only when both parts are done. File history, searches and the files one step asks for are
  also read together instead of one by one. See `docs/review-pipeline.md`.
- **The Roadmap's two levels are renamed.** "Company initiative" now reads "Initiative",
  and "Initiative" now reads "Sub initiative", on the Roadmap pages, the zoom view, the
  side panel and the roadmap tools' text. Keys, stored data and the `kory-roadmap/1` file
  format do not change.
- **The zoom view is one package another tool can mount.** `npm run pack:map` in `ui/mira`
  packs `@kory-source/map`: the engine and the Roadmap, Processes and Work views, with their own
  colors and font. The host passes the reads. Kory Source's pages behave as before.
- **The zoom view fits inside a narrow panel.** It picks its phone or desktop layout from
  its own width, not the window's. Under 480 px its path and status each keep to one row.
  Its side list opens over the zoom view only, on the part of it that is on screen.
- **A page can steer the zoom view.** It gets the view's controller, can point out a place,
  draw a ticket as New and then Filed with its key, and hold its own content under a place.
  A new read keeps the place, the pick and an open ticket. The engine writes and files nothing.
- **The zoom view's legend covers every mark it draws.** It adds the title row marks, the
  in-review hole, the color bar, "+N", small blocks, the dash, the dashed panel, the lines,
  the "!" in idle swatches, and the roadmap item, date and milestone marks.

### Fixed

- **A review whose answer could not be read is retried.** Kory Source used to give up on
  the commit until the next pull request event, which a finished pull request never gets.
  It now runs the gate review again at once with the other gate model, then after 2 and 10
  minutes and then hourly, for up to 24 hours. Between retries the check shows the
  failure as "Action required" with the next retry time. See `docs/review-pipeline.md`.
- **The ship waiter reports a failed review.** It reads the `Kory Source review` check and
  exits with `FEEDBACK review-failed`, once for each failure, where it used to keep
  waiting for a review that would not come.
- **A wide decision lookup no longer reads every import row of its sources.** It checks who
  wrote each source that its 1,000 best matches quote. A source can have thousands of
  attributions from imports, and PostgreSQL read all of them to find the author. A server now
  builds a small index of only the author rows in the background after it starts, while saves
  go on. Results, their order and what stays hidden are the same. See `docs/decision-search.md`.
- **Three gaps in the zoom engine's host hooks.** The legend explains the dashed border of
  an empty panel that has its own words on its title row. `controller.mark()` draws for a
  host that passes no `mark` prop. The loose panel's ticket count is no longer recounted on
  each frame.
- **The startup pass gives way to the search beside a save.** The pass that prepares which
  words a reader may see pauses at selected points while a `search_decisions` call runs, for
  at most two seconds in each batch. Then it goes on, also beside a search that still runs.
  A pass that is told to end now also ends within a batch, also while it keeps the answers
  it prepared. Results and what stays hidden are the same.
- **Decision searches finish sooner, most of all just after a server starts.** The startup
  pass that prepares which words a reader may see no longer rests for the time it waited for
  the database, so it finishes sooner. A search that arrives first reads the texts it needs
  beside its other reads, and hidden words rarely send it back for more matches. Results,
  their order and what stays hidden are the same. See `docs/decision-search.md`.
- **Roadmap text names the right level.** Text over lists that can hold both levels now
  says "initiative", as do an empty list and a count of zero. The permission table in
  `docs/roadmap.md` now names a sub initiative where it means the lower level.
- **The zoom view keeps its height after being hidden.** Hiding and showing a desktop zoom
  view no longer changes its canvas height and redraws it.
- **Bare `!` on a small flagged box.** The first band's placeholder marks no longer paint
  over it, and it stays inside the red strip of its own box.
- **Equal shared saves reuse the held question and its confirmed decision.** When an
  equal confirmation commits during the second save's lookup, the second call can return
  that decision. See `docs/decision-challenges.md` for the timing limit.
- **A failed look for an equal save no longer affects other saves.** Text that UTF-8 cannot
  hold in a field that is not stored no longer refuses the save, which is still asked about
  in another author's area. The database now ends a stalled look, so later saves can still
  be matched.
- **Processes zoom view with no map.** The time window control stays on screen, so keyboard
  focus moves to it when Retry succeeds, and a failed window change offers Retry there too.

### Added

- **Owners answer the preview of their older decisions on the Decisions page.**
  `python -m mira.registry.scope_backfill queue-preview` has the import worker queue sort
  older shared decisions from their public wording alone. Each owner then sees only their
  own: counts, examples, every decision that would become Personal, and the unclear ones
  that stay shared. They type an approval or keep everything shared. `apply --run` makes
  only what an owner approved, and undo works as before. Migration 056 adds the table of
  ids and digests behind it, which holds no wording and is emptied once answered and
  applied. Nothing runs on its own. See `docs/personal-scope-backfill.md`.
- **An operator command marks older decisions Personal where they are one person's
  preference.** `python -m mira.registry.scope_backfill` sorts shared decisions in a preview
  that changes none, prints a report for the operator and one for each owner with only their
  own decisions, applies exactly what an owner recorded their approval of, and can undo it
  from the history. Unclear decisions stay shared and are listed. Imported history stays
  shared. It calls no model, stores nothing but that history, and nothing runs it on its
  own. See `docs/personal-scope-backfill.md`.
- **Decisions inside the zoom views.** A group's decision list now shows each decision's
  plain title, who decided it and the date. The Decisions page links a decision with a
  ticket to its place in the Processes zoom view. The planning graph read now carries those
  three things for each decision, and which ticket a linked decision opens, under the reader's own access rules; nothing is written.
- **Retry on the Roadmap zoom view.** It offers the same Retry as the Work and Processes
  zoom views when the planning graph cannot be read.
- **Retry on the Work and Processes zoom views.** When the planning graph cannot be read,
  on first load or for a newly picked time window, Retry reads the chosen window again.
- **Plans and tickets are compared with other authors' decisions too.**
  `check_text_decisions` adds up to 8 shared decisions in areas that the person did not
  build. The finding names the author, and only the person's own answer confirms the
  change. A search that takes over 2 seconds holds nothing. See
  `docs/decision-challenges.md`.
- **The shared rules, skills and hook cover a decision's scope and another author's area.**
  The hook refuses a question that asks for a scope, and tells the agent that only the
  person's own answer confirms a change to another author's decision. A held decision
  counts as saved only once it is stored. See
  `docs/shared-tooling.md`.
- **A zoomable Roadmap view and the quiet look.** The Roadmap gains a Zoom view beside its
  other views: company initiatives, initiatives, items, epics and tickets, with the rest under
  Not on the Roadmap. It shares the time window of the other zoom views. A Roadmap or
  Processes group with no work in that time is muted, and a tap on its count opens its older
  tickets. Initiatives that finished earlier fold into one row. No job is hidden. It reads
  existing routes and writes nothing.
- **A zoomable Work view.** A Zoom switch on the Work page, kept in the address as
  `show=zoom`, shows every ticket as a box under In Progress, In Review, Not Started,
  Done and No Place Yet. The list stays the default. Zooming out past the top opens
  Processes. Work and Processes now have a time window for finished tickets (30 days,
  90 days, 1 year or all time; 90 days at first), which the browser remembers. The
  view reads `GET /api/registry/plan/graph` and writes nothing.
- **A decision check of each message to a worker.** With the decision checks on, the shared
  hooks refuse a coordinator's message in which a check of its exact text found a conflict. A
  missing or unfinished check never delays a message: it goes out, with a note to the agent and a
  log line. The exact ship and plan approval commands need none. See `docs/decision-checks-on.md`.
- **A zoomable Processes view.** The Map menu entry now reads Processes. The page
  still opens on the Map. A Zoom switch, kept in the address as `show=zoom`, opens
  one canvas that zooms from the processes to jobs, epics and single tickets, with
  Why, What, Where and How on every group. Tickets with no job are drawn apart under
  No Place Yet. The view reads `GET /api/registry/plan/graph` and writes nothing.
- **One switch for all decision checks, on by default.** The server, the shared hooks and the
  review printer hold work for each real, large conflict that nobody settled: a plan or ticket whose
  check found one, a plan report without its true `Plan check:` line, Blockers for
  contradictions and for major changes nobody asked for, and blocked pushes. A small conflict is a
  note, and a check that is down or did not finish lets the work go on. With `KORY_SOURCE_DECISION_CHECKS=off` they leave
  notes, except for rules on production data approval, access control or
  secrets, explicit prohibitions of the exact action, and checks the operator listed in
  `human_decision_checks`. See `docs/decision-checks-on.md`.
- **One yes from a person settles a decision finding.** Before the review raises one, it
  reads what people already said yes to for the pull request: words from its sessions'
  chats, picks on question cards and recorded decisions. Typed words stay hidden; the
  review reads their plain summary. A settled finding is not raised again, and an open one
  keeps its id and stays open, while the text of its lines does not change. Another
  change next to it or on the same line, a finding of another pull request and a retired decision do
  not carry. See `docs/decision-checks-on.md`.
- **One read for the planning graph.** `GET /api/registry/plan/graph` returns tickets,
  epics, map jobs, roadmap items and each ticket's decisions in one answer. A window
  (30, 90, 365 days or all; 90 by default) leaves old finished tickets out, and each
  group counts them. See `docs/plan-graph.md`.
- **The ticket dispatcher's GitHub token is set in Settings.** An administrator can set
  or replace it there, and it takes effect without a redeploy. It is stored encrypted, like
  the Jev key (migration 054), and never shown. `KORY_SOURCE_TICKET_GITHUB_TOKEN` is used
  while no token is saved. See `docs/ticket-dispatch.md`.
- **Agents can read where a ticket sits on a roadmap.** `get_roadmap_decision_contexts`
  takes a roadmap and ticket ids and returns what the route
  `GET /api/registry/roadmaps/{key}/decision-contexts` returns, under the same access
  rule.
- **Changes to another author's area are asked about first.** When an agent saves a
  repository or organization decision in an area that its person did not build,
  `put_decision` stores nothing. The agent compares the text with the area's
  decisions, and the person confirms or drops a change to them. A confirmed change
  replaces only what it reverses, and the earlier author sees a notice on the Decisions
  page and at their next session start (migration 053). A change to nobody's area, a
  Personal decision and a save whose lookup is slow go through as before. Nothing here
  blocks a push. See `docs/decision-challenges.md`.
- **Sharing a Personal decision and replacing a decision directly are asked about too.**
  Both follow the rules of a shared save in another author's area. `supersede_decision`
  replaces nothing until the person confirms. On the Decisions page, a person's own
  Personal decision stays Personal while one of their agents compares it and until they
  answer, there or through that agent. When they have no agent session, or none answers in
  5 minutes, it is shared as before. See `docs/decision-challenges.md`.
- **Registry access can follow GitHub write permission.** A gateway token may
  name the caller's GitHub account (`github_id`, `github_login`). An account that can
  write to any repository in the corpus policy reads imported history.
  `github_write_access_repository` narrows this to one of them. A caller marked
  `github_access_required` is refused on every tool and stream without write access.
  Everyone else keeps the access they have. Answers are kept for 10 minutes, and up to
  one hour while GitHub is down. When another repository takes a configured
  name, its remembered answers are forgotten. See `docs/decision-provenance.md`.
- **An archived repository gets no shared files update job.** Source reads whether
  GitHub has archived the repository. A job that waits there is closed and its ticket
  canceled. Once the repository is open again, it gets a new job. See
  `docs/ticket-dispatch.md`.
- **A read of a decision's place on the roadmap.**
  `GET /api/registry/roadmaps/{key}/decisions/{ticket}/context` names the layers above a
  ticket, from the company initiative down to the item that counts it, and the unshipped
  items that need that item. `/{key}/decision-contexts` answers several tickets in one
  request. No page shows it yet.
- **One call for roadmap context names at most 100 tickets.** `get_roadmap_decision_contexts`
  and `GET /api/registry/roadmaps/{key}/decision-contexts` refuse a longer list and name
  the limit. No ticket is dropped.
- **Decision checks fail open.** The shared hook refuses a plan or a ticket
  only while its check has a finding. A plan report still needs a true `Plan check:` line,
  and `not checked` with a reason is one. A missing, unfinished or failed check no longer holds
  anything: the agent gets a note and goes on. The shared skills tell the agent to correct a
  conflict itself, to choose and record a point no decision covers, and to ask the owner only
  when no correction works. See `docs/decision-checks-on.md`.
- **Jev gets up to two places of its own in a conflict check.** With Jev on, the
  background recheck now asks it also when the usual eight candidates are found,
  and judges at most two flagged decisions after them. The eight keep their places
  and order, and a write still never calls Jev. With Jev off nothing changes.
- **Agents can retire a person's decision for them.** The MCP tool `retire_decision`
  withdraws a decision that its person made, or that their agent recorded. It checks
  and stores the person's words as `supersede_decision` does. An admin retires other
  people's decisions on the page only.
- **People can retire their own decisions.** The Retire button and its routes now
  work for the person who made a decision, or whose agent recorded it, as well as
  for admins. Everyone else is refused by the service. Retiring a decision that
  replaced an earlier one makes the earlier one apply again, unless it was itself
  retired. See `docs/decision-history-import.md`.
- **Building and Shipped set from agent work.** Sessions, pull requests and
  tickets now move roadmap items: a session can name its item (`roadmap_item`),
  so can a `Roadmap-Item:` line in a ticket or pull request body, and release
  pipelines report production commits to `POST /api/registry/observe-deploy`
  (migration 050). A merge alone never ships. `KORY_SOURCE_ROADMAP_SIGNALS=off` turns it off. See `docs/roadmap.md`.
- **A new ticket is in Kory Source as soon as it is filed.** `put_work` accepts
  `linear_issue`, the issue as Linear returned it from the create, and stores it as the
  import would. The next import confirms or corrects it. The shared `linear` skill is now
  `work-ticket`. Its new `file_ticket.py` files a ticket in Linear and then in Kory Source,
  and a rerun files no second ticket. It gives the ticket to both CLIs on standard input, so
  it needs a `kory` CLI with `mcp-call --args -`. A rerun with another priority or due date
  changes it in both. The shared ticket check covers the script. See
  `docs/mcp-standalone.md` and `docs/decision-checks-on.md`.
- **Review rules live in Kory Source again.** Reviews no longer load whole
  `AGENTS.md` files and the documents they link to, and no longer print stale or
  unread rules. The Rules page and a repository's review context can be edited
  again, and every dashboard rule applies, also in a repository that had switched
  to Git-only rules. This removes `docs/repository-rules.md`,
  `/api/rules/repositories`, `MIRA_REPOSITORY_RULE_CHARS` and
  `MIRA_REPOSITORY_RULE_LINK_CHARS`. An existing `repository_rule_sources` table is
  left in place, unused.
- **Wide decision searches take the matching words from memory.** On Postgres, reading the
  words of the 1,000 best matches took one index lookup for each decision and query word.
  The copy of the index that counts the matches now gives them. Answers do not change.
- **A bulk edit slows wide decision searches less.** When more than 500 of the best matches
  changed since the copy was made, the search reads their words in two reads at the same
  time instead of one after the other. Answers do not change.
- **A ticket or plan check uses one prompt and one answer.** It uses investigation
  word matching across the owner’s live corpus per sentence, with length-aware ranking.
  It fits cited decisions, earlier findings, ticket lineage and ranked matches into
  one prompt of up to three parts. Additional parts are read in parallel.
  It reports the selected count separately from the corpus size. Scope, cited
  requirements and settled clashes share the same answer when their evidence fits. A missing, failed, unfinished
  or oversized check reports its status and lets filing proceed.
  A known finding stops the affected text so the agent can correct it. Accepted answers
  are kept for 14 days and findings can be read through MCP. See `docs/source-questions.md`.
- **Wide decision searches match words in memory.** On Postgres 13 or later each
  server keeps a compact copy of the word index and counts matches there, with the same
  results in the same order. Triggers record later changes, and a search counts those
  decisions from the database (migration 049). On any doubt the search counts in the
  database as before. The `Decision word search` log line shows `matcher=` and
  `reason=`. One row in the database turns it off without a release. A release before
  049 cannot start on a database that has it, as with every migration. See
  `docs/decision-search.md`.
- Dashboard and Activity share a date picker that starts with the last seven
  local calendar days. Charts count every review and issue in the selection.
  The Review Time chart compares p95 review and wait times.
  Activity searches, sorts and pages all matching PRs on the server. The queue
  and open security alerts stay live.
- Vulnerabilities, Learnings, Contributors, Packages and Map show complete
  totals. Dates and contribution days follow the viewer's time zone. PostgreSQL
  now stores contribution times with double precision to preserve day boundaries.

- **Decisions changed in bulk are counted faster in wide searches.** On Postgres, each
  search made the database compare every word of every decision changed since the copy was
  made with every query word. Now it reads those words in two reads at the same time and
  compares them itself. Answers do not change.
- **Child tickets count on their parent's Roadmap item.** A ticket filed under
  an item's ticket, at any depth, counts on that item unless it has its own link
  to an item. The work packet shows done and open counts, names the parent of
  each inherited ticket and marks those created after the link was made
  (migration 047). See `docs/roadmap.md`.
- **Agent sessions no longer publish each other's pull request text.** The shared hooks
  refuse a `gh` body file at a path that other sessions can write, such as
  `/tmp/body.md`, and name a folder that belongs to the session. The shared skills use
  that folder. See `docs/shared-tooling.md`.
- **The review worker hands assigned tickets to the relay.** With `KORY_CODE_ROOT`
  set, it asks the relay on its machine every 20 seconds to take the tickets
  assigned to that workstation. The relay claims and starts them. A slow ticket
  delays no other ticket and no review. A relay that is not set up for tickets
  starts nothing. `KORY_SOURCE_WORKER_TICKETS=0` stops it.
- **A shared machine reads review status with nobody signed in.** `get_review_status`
  also answers a recovered machine's own account, for repositories in the corpus
  policy. The account gets no corpus access and no other tool. See
  `docs/workstation-recovery.md`.
- **A ticket assigned to a shared machine starts.** Dispatch now accepts a live
  session of the verified machine that recovered the assigned workstation, for
  the same owner. Before, such a session was refused at its first prompt. See
  `docs/ticket-dispatch.md`.
- **A ticket that cannot start no longer holds up newer ones.** A workstation that
  gives a ticket back is offered the next one and waits before it gets that ticket
  again: one minute, and up to 30 after failed launches in a row (migration 045).
  See `docs/ticket-dispatch.md`.
- **Personal decisions.** A decision is Personal, Repository or Organization.
  Only its owner, their agents and dashboard admins can read a Personal one, and
  nobody else can tell that it exists, also not from a count. The Decisions page
  labels and filters by scope, and the owner or an admin can correct it. The new
  column `scope_owner` is added by migration 051, which changes no stored scope.
  See `docs/decision-scope.md`.
- **Roadmap milestones, work packets and write actions.** The Roadmap page gets
  the Milestones view and a work packet page, with prepared chat messages for
  each action. New agent tools read a roadmap and change owners, dates, work
  packets, briefs, user tests, milestone decisions and measures, each with an
  access check and an audit row (migration 043). See `docs/roadmap.md`.
- **Roadmap Calendar, Graph, and Team and fleets.** The Calendar shows two weeks,
  a month, a quarter or a year. The Graph shows which deliverables need which and
  the path that decides a date. Team and fleets shows each person's initiatives,
  boxes and live agent sessions, and gives each person their own section.
- **A started server prepares the search answers of people whose words are quoted.**
  An agent's first search on a topic can reuse the answers the server had room to prepare
  and still keeps, and works out only the others. Results and the number of kept answers
  do not change. See `docs/decision-search.md`.
- **Wide decision searches no longer join every decision to count them.** The new
  column `registry_decisions.search_indexed_at` and two indexes (migration 046) let
  a search count its scope from an index, with the same results in the same order.
  The registry jobs fill the column in the background after the upgrade. During the
  fill, and until each server has checked the decisions again, searches can be
  slower. The `Decision word search` log line shows `joined=0` or `joined=1`. MySQL
  counts as before. See `docs/decision-search.md`.
- **A database lock holder can be found.** Every server connection is named
  `kory:<process>:<job>` (`application_name` on PostgreSQL, the `program_name`
  connection attribute on MySQL), and a PostgreSQL write transaction carries the
  job that runs it. Each server write transaction logs one line when it opens
  and one when it ends, with its database session id, job, duration and result.
  The lines are on by default; `KORY_SOURCE_WRITE_LOG=off` stops them.
- **Import claims and supersede checks no longer block each other.** They shared
  one database lock key. A unique index now also keeps one import item leased at
  a time (migration 042). A release before 042 cannot start on a database that
  has it, as with every migration.
- **A shared machine's own account can own its workstation.** An owner with no
  dashboard account can recover its workstation and take dispatched tickets
  there, once the gateway has signed an agent session for the same machine and
  owner. Anyone else without an account is still refused (migration 044). See
  `docs/workstation-recovery.md`.
- **A dedicated workstation always takes tickets.** It needs no Ticket execution
  switch, and the Agents page shows it as always on. Personal workstations keep
  their owner's switch. See `docs/ticket-dispatch.md`.
- **Roadmap proof of use and measured values.** Agents and feeds send weekly use
  by brand and measured values (`record_roadmap_proof`, `record_roadmap_value`,
  and two `POST` routes). A brief sets the level a week must reach, so In use,
  Met and On target come from evidence (migration 048). See `docs/roadmap.md`.
- **Roadmap Overview and Initiatives.** The Roadmap page shows Today, four
  answers, a timeline, the company initiative table, fleets, a filtered
  initiative list, a side panel and a page per initiative.
- **A release no longer throws away calls that a review is waiting for.** When a
  release or a restart stops a review, workers keep answering its open calls. The
  review's next run takes those calls over, and uses an answer that arrived in between.
  Only a call that no worker holds any more is asked again. The run's log line counts
  the answers reused, taken over and asked again. Adds the columns
  `auto_review_work.open_key` and `run_id` of `auto_review_requests` and
  `auto_review_history`. The release that brings this change still restarts the
  running reviews once more, because the old version stops them. See
  `docs/review-pipeline.md`.
- **A review that runs again keeps the answers it already has.** After a model
  failure or a release, the next run of the same request reuses its saved model
  answers and asks only for the rest. A new commit, a new request, an unusable
  answer and the decision check always ask the model. The new column
  `auto_review_work.replay_key` is added at startup. See
  `docs/review-pipeline.md`.
- **Roadmap data, states and read API.** Roadmaps with nested initiatives, dated
  checkpoints and deliverables, milestones and needs load from a file
  (`python -m mira.registry.roadmap_import`, with `--dry-run`). One state
  function feeds the read routes under `/api/registry/roadmaps` (migration 040).
  The Plan menu gets Roadmap first. See `docs/roadmap.md`.
- **IAP sign-in can trust more than one audience.** `AUTH_IAP_EXTRA_AUDIENCES`
  lists further IAP audiences, for a proxy that forwards the assertion its own
  IAP resource issued. Unset, sign-in works as before. Such a proxy can replay a
  person's assertion until it expires. See `docs/sign-in.md`.
- **A workstation can retry a registration whose reply was lost.**
  `register_workstation` takes an optional `registration_key` that the caller
  saves before its first call. The same key from the same person returns the same
  workstation, with its secret until it first connects or 24 hours pass, instead
  of making a second entry. Callers that send no key see no change (migration
  038). See `docs/agent-network.md`.
- **One pool for reviews and dispatched tickets.** Each goes to the workstation
  whose coding accounts have the most room above their reserve. A workstation
  takes reviews with its own association token and can hand one back. A personal
  workstation never reviews its owner's pull request, so an administrator must
  save the owner's GitHub login first. Until personal workstations report and
  poll, reviews stay on the shared-token workers. When
  `KORY_SOURCE_DEDICATED_WORKSTATIONS` is set, dispatch uses the pool too: a
  dedicated workstation takes one ticket for each free checkout, and any other
  takes one once its owner allows it. Unset, dispatch works as before (migration
  036). See `docs/worker-pool.md`.
- **An agent can judge a question's decision matches and get a cited answer.**
  With `judge: true` and a `repo`, `ask_source_question` returns up to 8 matches
  as a task. The agent judges them on its own seat and calls again with exact
  quotes. Only a person's record can give the verdict `conflict`. With `judge`, a
  question with paths gets the search too, so a ruling is found whatever paths it names.
  Matches show their repository, and `judgment_status` tells unjudged matches, no
  match and a failed search apart. Without `judge`, a question with paths is
  unchanged. See `docs/source-questions.md`.
- **A seat worker can name its workstation.** Set `KORY_CODE_ROOT` in the seat
  worker's environment to the relay's data folder. Each poll then carries the
  workstation's short-lived association token beside the shared one, so a
  dedicated workstation's reading ranks that worker. Unset, nothing changes.
- **Agents page status filter, accounts and personal reserve.** The page opens on
  online workstations; choose Inactive or All to see the rest. The gear on a
  workstation, for its owner and administrators, shows how much of each coding
  account is used and sets the owner's personal reserve (50% until changed). A
  workstation reports its accounts in its check-in (migration 035).
  `KORY_SOURCE_DEDICATED_WORKSTATIONS` names pools that have no reserve. See
  `docs/worker-pool-headroom.md`.
- **Kory Code agents cannot work in a scratch copy of a repository.** In a Kory Code
  session, the shared hooks refuse a command that copies a repository into a
  temporary folder, and edits in such a copy. The refusal says how to move the
  session to the right checkout. See `docs/shared-tooling.md`.
- **Agents can see where a review stands.** The read-only MCP tool
  `get_review_status` takes a repository and up to 100 pull requests. It
  returns each one's state, reviewer roles, start time, attempt, reason, next
  step, and Blocker and Warning counts.
- **Shared files update jobs.** When the shared hooks, skills and rules change, ticket
  dispatch gives each enabled repository that is behind one ticket and one
  assignment, and closes the ticket if no pull request was needed. It needs a
  Linear key that may create and update issues, and ticket dispatch not stopped.
  `KORY_SOURCE_SHARED_TOOLING_SOURCE=off` stops it. See `docs/ticket-dispatch.md`.
- **The review queue can be measured from the logs.** Once a minute the server
  writes one `review_queue` JSON line with the waiting and running reviews, the
  oldest review's age, and the model calls no worker has picked up. Each
  finished review writes one `review_finished` line with its role, outcome and
  times. See `docs/review-queue-metrics.md`.
- **The agent answers its own plan or ticket check.** The check needs no separate judge,
  helper or delegate: the agent that wrote the text compares it with the saved decisions, and a
  clash it reports still blocks while the decision checks are on. If a repository already has the
  shared tooling, run `scripts/install_shared_tooling.py` for it again to update its hook and
  skills. See `docs/decision-checks-on.md`.
- **Review token use is measured.** Each finished review writes one
  `review_usage` line with its tokens, model calls, bytes, resends and lookup
  sizes, and sends the same numbers to Datadog when `MIRA_DATADOG_TRACING` is on.
  See `docs/review-queue-metrics.md`.
- **Datadog alerts are defined here.** `alerts/` holds 16 alerts for token use,
  decision checks, reviews, calls, the dashboard and server errors. A workflow
  creates and updates them once the repository has Datadog keys. See
  `docs/datadog-alerts.md`.

- **GitHub shows where a review stands.** Each reviewed commit gets one check named
  `Kory Source review` that goes from queued to running to its result. It needs
  the GitHub App's Checks write permission; without it nothing is posted. The
  check is never required, and it adds no comments or labels. New table
  `auto_review_checks`. See `docs/review-pipeline.md`.

### Changed

- **A decision saved without a scope is Personal.** `put_decision` stored it for the whole
  repository before. Agents work out the scope and pass `repo` or `org` for how a product
  works. A token that names no person saves as before. See `docs/decision-scope.md`.
- **The light theme's attention color reads as amber.** One dark brown drew dots, outlines, icons
  and text. Fills are now a bright amber, thin lines and icons a middle step, and small text the
  darkest step. Dark mode is unchanged.
- **Warnings get one fix cycle for each pull request, not each round.** The shared `ship-pr`
  and `finalize-pr` skills now count one push that fixes Warnings for the whole pull request,
  draft and ready together, and record it in the summary of that push. Later Warnings are
  reported and start no push. Blockers and failed required checks are fixed as before.
- **An opinion-only review round no longer costs a wait or a push.** After the first
  reviewed version of a pull request, the shared `ship-pr` and `finalize-pr` skills tell the
  agent to fix a real opinion Blocker and to answer every other opinion finding in one line.
  Every head still gets both reviews, and the gate still decides the merge.
- **Only a major change nobody asked for is a finding in a review.** "New behavior nobody
  asked for" is now raised only for a major change far beyond the request, such as a new
  service, pipeline, scheduled job, data store or credential. A smaller addition is no
  finding and no note. An ordinary setting stays small even when it is saved in a new file, and
  a new file that serves as the authoritative store for application records, such as saved
  drafts, is a data store even if it has a backup. The review names what makes a change major,
  and a change whose size it does not name still counts. A change of any size that goes against a recorded
  decision is checked as before. The finding's title, text and id are unchanged.
- **The review gate accepts an earlier ruling for a neighbouring case.** A cited live
  decision by a person clears a finding when the same choice, or its stated reason,
  settles the case, even when it does not name that case. The exact quote stays required,
  and a ruling on another choice is still refused. A refusal now names the part that stays
  open. A finding whose only reason is that no decision exists is a Warning, not a
  Blocker. With decision checks on, a contradiction blocks if screening finds it real and
  large or if nobody screened it. A screened small contradiction remains a note.
- **With the decision checks switched off, they hold up no asked-for work.** Filing a ticket, offering
  `Create EPIC` and reporting a plan need no check. Of the shared hooks only the guard on the
  installed files refuses, as before, and the one that stops a question for a decision's scope; the
  others leave a note in `notes.jsonl`. The `Not checked` question, the `Plan check:` line and
  the refusals that could follow the owner's pick are off. With the checks on, which is the default, only
  a conflict that a check found holds a text. `check_text_decisions` is an
  optional report on at most the 24 closest decisions, and says how many it left out.
  In a review, a detail that no recorded decision covers and a major change nobody asked for are notes
  that tell the agent to record its assumption and go on, and the review model cannot mark a
  finding as needing a person's decision. With the checks on, `check_text_decisions` compares
  every relevant decision that fits its one prompt, the uncovered detail is a Warning, the major change is
  a Blocker, and the model can mark a finding that needs a person's decision.
  Repositories with an older copy of the hooks keep the old behavior until they are updated.
- **A decision conflict reaches a person only when it is real and large.** Each one is
  screened first: same subject, lasting rule, both can hold, newer word of the same person,
  size of the cost. With the checks on, a real, large one holds work and the merge until `keep` or
  `supersede`; `defer` leaves it in force. With them off, an answer to the same words settles it, also
  `defer`, and only a rule on production data approval, access control or secrets, or an explicit
  prohibition of the exact action, stops work or a merge. Migration 055.
- **A save slows the searches beside it less on PostgreSQL.** Each save ranks people's
  decisions by shared words, for the area check and for its conflict check. That ranking
  read most of the word index in three processes and compiled the statement each time. It
  now counts inside each of those decisions, in one process and without compiling. The
  same decisions are found, in the same order. More area checks finish inside their
  unchanged two-second limit. See `docs/decision-search.md`.
- **The bundled agent CLI is kept in this repository.** `kory` and its resource
  helper are one Linux x86-64 executable from a Kory App release, stored in
  `bundled/kory` with its version, source commit, sizes and checksums. The image
  no longer builds them from the archived CLI repository, and tests run the real
  program. Neither needs a credential or a release download, so pull requests
  from forks and Dependabot get the full check. The `agent_cli` override and
  `AGENT_CLI_REPO` are removed. An image with the reviewer programs can no longer
  be built for ARM.
- **A verified workstation and team members can message each other by default.**
  The workstation counts as a team member for the team messaging rule and for
  nothing else, and its owner needs no dashboard account. A member who turned
  team access off still refuses it. Grants and the organization override work as
  before. See `docs/agent-network.md`.
- **A full review queue no longer holds an import until it expires.** An import
  batch that has waited 120 seconds goes ahead of the next review call. A waiting
  review call then goes out before another batch can go ahead. See
  `docs/decision-history-import.md`.
- **A wide decision search reads its first rows from an index.** Every such search
  starts with the newest, most trusted decisions, and the database sorted most of
  the table to find them. Results and order are the same. PostgreSQL builds the
  index after startup while saves and searches go on, and a build that was cut
  short is replaced by another running server or at the next start. It first adds
  statistics on the repository name, so a search in a small repository keeps its
  former, faster plan. MySQL and SQLite would not use the index, so they are
  unchanged.
- **A ship stops relying on a declared outage that has ended.** When the Kory Code
  helper confirms that the owner declared Kory Source down, the `ship-pr` waiter
  checks the declaration again before it skips the review. If it ended, the ship keeps
  waiting. It also prints what a waiver rests on, on stderr, and the skill asks for one
  more check of a declaration right before the merge.
- **A ship no longer waits for a reviewer that is up but posts nothing.** `ship-pr`
  could skip a missing review only when Kory Source failed its health check. It
  now also counts stalled reviews as an outage: no gate or 5/5 review on any pull
  request of the repository for 60 minutes, while at least 3 open heads from the
  last 12 hours have waited 30 minutes or more. The other conditions stay: green
  required checks, ship authorization, no Blocker on the head, and a comment that
  records the skip and its reason.
- **A seat worker runs only the review calls its machine has memory for.** The
  worker that uses a relay takes one call for each 2 GiB of memory, and the
  others wait in the queue. Set `KORY_SOURCE_WORKER_REVIEW_LIMIT` to choose the
  number. Upgrade the service before its workers: an older service rejects a
  newer worker's polls. See `docs/review-pipeline.md`.
- **A release no longer uses up a review's three interruptions.** An orderly
  shutdown puts running reviews back in their place and does not count toward
  the limit. A crash still counts. An instance that a newer release has replaced
  takes no new reviews and keeps the ones it runs. The server now waits at most
  5 seconds for open connections when it stops, so an open dashboard tab cannot
  keep the review shutdown from running. The first release with this change is
  replaced as before. See `docs/review-pipeline.md`.
- **A search with Jev on ranks the word matches once.** It used to rank them
  again after Jev answered. The answer is the same, except that a decision
  written while Jev is scoring is not ranked until the next search. Each
  recorded search also keeps the time from its first read to the answer
  (migration 033). `jev_report` prints that time's p50 and p95, and how many
  searches reached the deadline.
- **Review and wait times read in whole minutes.** Activity, its detail panel
  and the Dashboard's Avg Review Time card show `54m` instead of `3268.8s`.
  Anything under one minute shows `<1m`. Activity opens sorted by Last Queued
  At, newest first.

### Fixed

- **The search beside a save no longer waits behind other work.** `get_live_decisions`
  searches, which agents and reviews send ten or more at once, took every search slot. They
  now have three slots and four side-read threads of their own, and `search_decisions`
  keeps its own. A server can hold eighteen idle read connections instead of eleven. A caller's GitHub write access is
  also asked for again in the background after 5 minutes, so an agent at work no longer
  waits for GitHub every 10 minutes. No answer is used for longer than before.
- **The Idle mark on small boxes and for screen readers.** A flagged box on the Roadmap zoom
  view with no room for header words draws the bare `!`, so the flag does not rest on color
  alone. Picking a box with the keys also says its flag.
- **The zoom views after a window switch.** A whole-graph read older than the newest
  windowed read is no longer used, the Roadmap folds nothing on milestone dates read for an
  earlier graph, and a due date is late by the viewer's local day.
- **A decision search keeps its connections.** Decision searches and other reads shared four
  idle read connections, so a search beside a save often had to connect again for its side
  reads. Searches and reads by id now keep up to seven of their own, and other reads up to
  four. A server can hold eleven idle read connections instead of four, and runs three
  searches at once instead of two, so a lookup waits less behind others. Time limits, results
  and Jev screening are unchanged. See `docs/decision-search.md`.
- **Follow-ups in the zoomable Processes view.** Pull request links open only absolute HTTP and
  HTTPS addresses. Switching between Map and Zoom keeps the Map's selections and filters. A new
  layout keeps the picked group, and Zoom In opens the panel whose chip was picked. The "+N" chip
  no longer overlaps another chip. The state tally and the blank space of an open group open
  nothing, and only the primary mouse button picks or opens. A wheel that counts in lines, a single
  notch under reduced motion and a very small pinch now move or rest as expected. Focus moves to
  the canvas when the Open button leaves.
- **The scope part of a ticket or plan check reads a long request history to the end.** It
  used to end as `not_run` with `request_truncated` when the owner's records on the ticket
  and those above it did not fit in three replies. The rest now comes in more parts of the
  same prompt. They are read in parallel and take one answer. See `docs/source-questions.md`.
- **A check whose citations were already judged can finish.** `complete_text_decision_check`
  refused every answer with `invalid or missing argument 'sentences'` when an earlier check
  of the same text had its citations on record.
- **A save's conflict check no longer holds up or silences other saves.** After a save, the
  look for conflicting decisions read on the one connection that all writes share, and so did
  the background check. Other saves and agent session renewals waited for it, and a save that
  started meanwhile skipped its area check without a log line. Both now read on pooled
  connections, and only a thread's own snapshot read stops it from writing. With a seat judge
  and Jev on, the save no longer looks at all: its answer was always `pending`, and the
  background check looks again anyway. Limits, rules, candidates and answers stay the same.
  More area checks run, so people may be asked about a change to another author's area more
  often. See `docs/decision-provenance.md`.
- **The shared command guard keeps both outcomes of a redirect that can fail.** The shell
  does not run a `break`, a `continue` or a whole `{ }`, `if` or loop block when its
  redirect fails, and the commands after it do run. The guard now reads them too. It also
  reads the `else` part again after a `continue` left the `if` in an earlier pass. More
  than 128 redirected blocks in one command now pass its analysis limit, so it asks for
  smaller commands.
- **The note on an unchecked ticket or plan is about what was sent.** It no longer depends
  on a request file that the command removes or changes, or on a check under another parent.
  A text the owner picked still goes on, and its note says that it was not checked. When
  the check itself breaks, the agent reads that in the note, not only on stderr. A finding
  that was read while the command ran is in the note too.
- **The `review-work` skill puts a later owner decision above the accepted plan**, as
  `implement-work` does.
- **A late or malformed GitHub reply no longer changes who can use the registry.** When
  GitHub finds no permission for an account, the repository reply that confirms it must
  name that repository. Otherwise it counts as a failed lookup, so the last answer holds. A
  lookup that fails after its repository was seen replaced no longer clears newer answers
  or delays the next lookup. When it reports a replacement itself, GitHub is asked
  again, and only a current answer counts.
- **The five-minute pass over GitHub review checks holds up decision searches far less.**
  For each commit of a pull request it read all of that pull request's review rounds and
  findings again, which kept the interpreter busy for seconds on a day with many pushes.
  It now reads them once per repository in each pass. The checks it posts do not change.
- **The Registry page's anchor list no longer slows other requests.** The page read every
  anchor with all its records on each visit, whichever tab was open. On a large registry
  that one read kept the server busy for most of a minute, decision searches missed their
  time limit, and the answer could be too large to send. The page now reads anchors
  only when their tab is open, 100 records at a time. `GET /api/registry/anchors` takes
  `limit` and `offset` for that and returns the record count in `X-Total-Count`. Without
  `limit` it still returns the whole list. The page's other reads do not change.
- **Next and Previous on the Registry page's anchor list keep their place.** A record saved
  or removed between two clicks moved the page edge, so a record could come twice or be
  missed. The page now finds the last record it showed and goes on from there. If it cannot
  be sure which record that is, it goes on from an earlier one, so some can come twice. If
  none of its records can be found, it still pages by position.
- **Decision reads on PostgreSQL check private wording faster.** Each search, read by id
  and large answer checks whether the index of private wording is current. The check
  unpacked every private text to count its characters, up to three times for one search.
  It now compares the stored row versions, which every write changes. Answers do not change.
- **Memory cleanup no longer stops the server for half a second.** Python's full garbage
  collection visited every six-word run of private wording, millions of them. They are now
  plain numbers, which it skips. The index also takes about a quarter of the memory. Answers
  do not change.
- **A running decision search no longer times out when a `TRUNCATE` of the word index
  begins to wait for it while it reads the details of its matches.** A side read of those
  details waited behind the `TRUNCATE`, and the search waited for that read until the
  three-second limit. The side read now gives up at once, and the search does it itself, in
  the same snapshot. A search that starts while the `TRUNCATE` waits still waits behind it.
- **A wide decision search on PostgreSQL makes independent reads at the same time.**
  It reads the matched words, and checks that kept answers about hidden words are
  current, on other pooled connections that see its own snapshot (at most four more for a
  server). A search also no longer tests every record's repository once for
  each disabled repository. Results, order, access and time limits do not change. See
  `docs/decision-search.md`.
- **On PostgreSQL, a search uses unchanged, prepared answers without reading the
  texts, for more decisions.** A server kept at most 100,000 prepared hidden-word
  answers, fewer than there can be decisions. It now keeps up to 300,000, and the
  check after a start covers as many. SQLite and MySQL still read the texts to check
  each answer. See `docs/decision-search.md`.
- **A cited decision is judged when the model provider has no key.** A citation on
  a finding that needs a person's decision went to the configured model provider.
  With no key for it, every citation was answered "could not be judged". A server
  that runs automatic reviews now uses the seats that run the gate review in that
  case. A configured provider that has its key is still used.
- **The server keeps answering while the review runner and sign-in read the
  database.** Claiming a review, running and posting it, checking a dashboard
  request's sign-in and the decision resolution sweep now read and write in
  threads. GitHub reads load the TLS certificates once instead of for each
  request. A server stopped in the middle of a claim still requeues that review,
  so it is neither lost nor run twice.
- **A plan report cannot claim a check that the hook did not see.** An older kory CLI
  gives its hooks no tool results, and the shared hook then sent any `Plan check:` line.
  It now sends only `not checked` with a reason from such a CLI. The shared skills also
  say that an unresolved contradiction prints a Blocker by default, and with the checks off
  only when it breaks a protected rule or an explicit prohibition. A decision that settles a
  finding goes in the PR summary comment. When more than one finding is kept,
  each further one gets its own PR comment, and `ship-pr` and `finalize-pr` now say so.
- **One tap on a filing card files the ticket.** The shared hook read everything
  under a `Not checked` line as the ticket's text, so a card with notes
  on the owner's decisions below it approved a text nobody would file. Such notes no
  longer matter, and a line `### End of text` lets any other lines follow. A card that
  has the ticket's title only in the `Not checked` line now counts too. A pick still
  files only text the card showed. The new line `### Not checked ticket: <title>` says that all
  the text below it is the body. A card that repeats the title under the old line is refused,
  because its pick could approve a shorter text than the one shown. See `docs/decision-checks-on.md`.
- **A false "I saved your rule" gets a note after an interrupted turn.** In Claude
  Code, a save from a turn the person interrupted no longer supports a claim in
  the next turn. A client that sends no `prompt_id` works as before. See
  `docs/shared-tooling.md`.
- **A broad decision-history question no longer stops the server.** One question
  over a file with many decisions built an answer of a hundred megabytes or more
  and copied it as JSON in one step, which held up every other request for
  seconds. A short answer now takes only the parts it shows before private words
  are hidden. A source's rows are kept once and not once for each decision, and
  the copy runs in small pieces. An answer over the reply limit is refused before
  it is made into JSON. Short and full answers have the same content as before.
  The `Source question timed out` log line now gives the time of every stage,
  with the one that did not finish, and the size of the answer.
- **The shared hooks read `chmod -R` on a folder and `env -S`.** `chmod -R` is
  refused on a folder that holds installed files, and on a folder above it. The
  command inside `env -S` or `env --split-string` is read as if it were written
  without it. See `docs/shared-tooling.md`.
- **The shared hooks read `chmod --reference` and `env -C`.** Every file after
  `chmod --reference=FILE` is now checked, not only those after the first. A
  command behind `env -C DIR` or `env --chdir DIR` is read in that folder.
- **The shared hooks read four more command forms.** They now see a copy made with
  `cp -r -f`, a `chmod` mode that starts with a dash such as `-r`, and a command
  behind `env -u NAME`. They follow `cd -`, `popd` and a `pushd` with no folder to
  the folder the command came from. Where that is not certain, the end of the path
  is compared with this repository.
- **A decision search reads each cited source once.** To learn that a kept answer
  still holds, a search on PostgreSQL looked up a cited source again for every
  decision that quotes it. An import leaves an attribution on its source for each
  decision it finds there, so one large import made that step take seconds, and
  the background check of older decisions took hours. Each source is now looked up
  once, and only the attributions that say whose words it holds count. What a
  reader may see, the results and their order do not change. The search's log line
  now also says how long each part of its `candidates` step took and how many
  answers were kept or read again, as numbers only.
- **A verified machine is listed once on the Agents page.** Sessions a gateway
  signs for a machine now appear under the registered workstation that machine
  recovered, not in a second group with the machine's name. The signed machine
  and owner must both match. A workstation that never completed recovery has no
  verified link and is listed as before. See `docs/agent-network.md`.
- **A roadmap reload no longer undoes changes made in place.** A cleared
  `proposed` mark stays cleared until the file's own flag changes, and a stored
  decision result no longer settles a changed question (migration 041). User
  tests of one day are read in one order.
- **A lost Linear connection no longer reads as a failed save.** When the
  connection drops after a ticket edit was sent, the answer now says the edit may
  have been saved and to check the ticket in Linear. A connection that was never
  made says nothing was saved.
- **Decision searches no longer read every match's texts again.** Since words
  hidden from a reader stopped counting in the ranking, each wide search read the
  texts of about 1,000 decisions, and every text linked to them, only to learn
  that the answers it had kept still held. On PostgreSQL one statement now tells
  that from the versions of the stored rows, and only decisions that changed are
  read. Results, order and counts are the same. MySQL and SQLite work as before.
  `scripts/bench_decision_search.py` times such searches at production size.
- **The review worker asks for work again soon after a lost answer.** Each
  request for work now has its own 90-second limit instead of the 31-minute limit
  of a model call. Calls already running continue. After two unanswered requests
  in a row the next one waits up to 31 minutes, so a long database stall cannot
  use up the threads the service shares between requests.
- **A writer that keeps working no longer keeps its locks without limit.** On
  PostgreSQL and MySQL a registry write transaction that stays open for five
  minutes is rolled back, and the log says so. PostgreSQL 17 and later end it
  from the server; other servers end it at its next statement or commit, and an
  older PostgreSQL also cancels a statement still running at the limit.
  Schema migrations have no limit. An import that needs longer than this for one
  batch now fails and stores nothing from that batch. A session import commits a
  long transcript in slices of about a minute, so a cut run goes on from the last
  slice; until it finishes, only part of that transcript's decisions are stored.
  One decision that alone passes the limit fails, and the log names the
  transcript and the decision's number. At startup a server waits
  at most 30 seconds for another's schema lock, then opens the registry on a
  later use.
- **An abandoned database session no longer keeps its locks.** PostgreSQL now
  ends a session of this app that sits idle inside a transaction for 60 seconds,
  and the app opens a new connection in its place. The GitHub and repository
  history imports read GitHub and Git before they open a transaction. A Linear
  ticket edit holds its transaction while it talks to Linear, so its read now
  ends after 30 seconds and its write after 20. When a save times out on
  PostgreSQL, one log line names the blocking session's process id,
  transaction age and state. MySQL has neither.
- **Decision searches no longer stall every few minutes.** The server keeps an
  index of people's private wording and built all of it again every four to five
  minutes. That kept it busy for most of a second, so a search beside a save
  could miss its two-second limit. The pass still reads every row, so it finds
  the same changes, but it works out only the rows that changed. See
  `docs/decision-wording.md`.
- **A push still gets its reviews when its GitHub webhook was refused.** GitHub
  does not send a refused delivery again, so the commit stayed unreviewed until
  someone asked. Every 5 minutes one instance now looks at the open pull requests
  that changed in the last day and queues the newest commit if it is at least 10
  minutes old and has no request on record. Paused reviews and disabled
  repositories are left alone. See `docs/review-pipeline.md`.
- **A long import no longer silences open streams or other saves.** An import of
  one long transcript kept a lock for many minutes. The first save that needed
  this lock waited on the connection that all other work of the process shares,
  so check-ins, stream messages and reads waited too. Now a save waits half a
  second for a lock (one second on MySQL), lets the others go first and tries
  again. A save that cannot finish in time answers "busy" and changes nothing;
  a GitHub event or background job tries until it is saved. Imports and saves no
  longer exclude each other on PostgreSQL, streams have a database connection of
  their own, and a log line tells when stream polls wait too long. Switching a
  repository on or off waits for running saves without holding up new ones. See
  `docs/agent-network.md`.
- **One stream that finds the database busy no longer delays the others.** Some
  statements of a workstation poll, and the lease check between two agent
  messages, tried a refused lock again for up to 15 seconds while other open
  streams waited. They now give up at once and are repeated a second later.
- **Long transcripts import faster.** Each passage read the whole transcript
  back from the database twice to check its quote. The check now uses the text
  the import has just stored.
- **A decision search no longer reacts to words the reader may not see.** A
  person's words that a bot's record quotes or copies could move another
  reader's results, add one, or make a page claim there were more. Results,
  order, counts and paging now depend only on what that reader may read, in the
  MCP searches and on the Decisions page. Searches take somewhat longer for
  about a minute after a restart, while the server prepares what each decision
  shows. A review's own searches keep their matches and order. See `docs/decision-search.md`.
- **Questions about decision history read in batches.** `ask_source_question` and
  `explain_pr_decisions` read each linked decision, its links, its quotes and its
  attributions with queries of their own, so a question about 40 decisions made
  about 800 reads. They now read each level of links, and all the evidence, in
  one batch, and the number of reads no longer grows with the number of
  decisions. The answers, their order, the access checks and the limits are
  unchanged.
- **A decision search on a long topic answers sooner on Postgres.** A topic of 15 to 25 words
  matches most decisions, and the search looked up every match before it kept the
  best. It now counts matches from the word index and looks up only the best ones.
  Results and their order are the same. Search connections may use
  16 MB for each sort (`work_mem`). See `docs/decision-search.md`.
- **Open streams and waiting reviews no longer slow every other request.** Each
  open agent or workstation stream, and each review call waiting for a seat, polls
  the database. The polls queued for one connection on the threads that all
  requests share, so ticket reads and checks waited for a thread. Each kind of
  poll now has two threads of its own. Poll rates, message order and answers are
  unchanged. An MCP call that takes over 3 seconds, or is refused as busy, writes
  one `mcp_call` JSON line with the time of each step;
  `KORY_SOURCE_DECISION_SAVE_LOG=off` stops it too. See
  `docs/decision-save-limits.md`.
- **The shared checks count only what they can prove.** The saved-rule check counts a
  `put_decision` save only on a server named `kory`, `kory-source` or `kory_source`; any
  server's tool of that name used to count. A clean plan or ticket check counts only for
  its kind and its ticket. The edit guard reads where a patch says it applies, so it judges
  the lines that change, judges a move by the file it writes, and bytes that are not UTF-8 no longer switch it off for a settings
  file or `AGENTS.md`. A damaged entry in `installed.json` is reported at session start.
  See `docs/shared-tooling.md`.
- **The pull request waiter no longer misses Blockers or trusts a draft's checks.**
  Blockers of a `Role: incomplete` review of the head now count and wake it. So do inline
  Blockers when the review list cannot be read. A pull request
  that becomes ready during a poll needs a new poll. Only the Kory Source app counts for
  the gate (`KORY_SOURCE_APP_LOGIN` names a deployment's own app, there and in the
  filter that drops Kory Source comments from other reviewers' comments), and only an owner, member or collaborator can
  answer an opinion finding.
- **A review of the changes since a reviewed head compares the two commits.** After a
  rebase it left out files that only the reviewed head had. `diff.mjs --pr` with no number
  now fails instead of reviewing the branch, and a merged decision note keeps the name of
  the model that made the choice.
- **Review jobs and automatic reviews share one SQLite lock.** On SQLite the two
  stores wrote to the same connection under separate locks, so startup could fail
  with `cannot start a transaction within a transaction`. PostgreSQL and MySQL
  were not affected.
- **An unfinished decision check never holds a review back.** The review posts
  with its own score and findings, says `Decisions were not checked.` and counts
  as the gate review. The check tries up to three times inside 10 minutes
  (`KORY_SOURCE_DECISION_CHECK_SECONDS`). Blockers in the code, and conflicts the
  check had already proved, still block.
- **The decision check sends far less text.** `get_context` gives pages of 20
  short rows, with people's records first, in place of every full record. The
  check is complete only after every person's record was listed. All text it
  sends has a limit (`KORY_SOURCE_DECISION_CHECK_EXTRA_BYTES`), and a refused
  answer no longer resends the whole session. See `docs/review-pipeline.md`.
- **The shared pull request waiter notices a push between two polls and a closed
  pull request.** `wait-for-pr-feedback.sh` now ends with `sha-changed` when the
  head differs from the last poll, and with `closed` when the pull request was
  closed without a merge. Before, a closed one could print `complete`. The
  author self-review recorder refuses a text with two markers, even when only
  one section is finished. The waiter examples no longer pass `--ship`.
- **Renewing an agent session no longer waits behind other registry writes.** On
  PostgreSQL and MySQL a renewal uses its own database connection and threads,
  and takes no shared lock unless it changes the repository, workstation link or
  start request. Expired sessions are now cleaned up by a job every 10 seconds,
  not by each renewal. Allow one more database connection for each server
  process that handles renewals. See `docs/agent-network.md`.
- **The shared skills say how to request a review.** Use the `request_review`
  tool or a comment that says only `@kory-source re-review`. They used to rely
  on a push for that. A push only to get a review is now ruled out.
- **A cut-off title no longer shows part of a person's hidden words.** A bot's
  title that is the start of its own text now hides whatever that text hides at
  the same place: half a word, a few whole words, or the start of a quotation.
  A stored plain title follows the same rule. Search does not match them. See `docs/decision-wording.md`.
- **A decision whose words are all hidden shows neutral text.** Its plain title
  and plain summary were only the hidden marker, and its wording was reported as
  visible. They now show the usual placeholders, also for a title that is just
  the cut-off start of a hidden text, and `wording.visible` is false. A search
  never matches placeholder words. See `docs/decision-wording.md`.
- **Decision search no longer matches the words of the hidden-words notice**, so
  a search cannot confirm a word in another person's hidden text through that
  notice.
- **A new tab opens the current dashboard after a release.** The page shell now
  carries `Cache-Control: no-cache`, so a browser asks the server before it
  reuses a saved copy. A tab that is already open still needs a reload.
- **A decision save answers in time, or stores nothing.** A save could wait
  without limit, so a caller that stopped waiting was told it failed although it
  was stored later. `put_decision`, and `put_work` for a new work item, now
  answer within about 24 seconds. A save that answers "timed out" is never
  stored. A stored save always answers with its id, even when its check or reply
  is slow or fails. When the database does not confirm a commit, the answer says
  so and names the id to read first. Each `put_decision` also writes one
  `decision_save` JSON line with the time of every step;
  `KORY_SOURCE_DECISION_SAVE_LOG=off` stops the line. See
  `docs/decision-save-limits.md`.
- **Decision reads no longer load source text they do not use.** To decide whose
  words it may show, a decision search or read by id loaded the full stored text
  of every source it cites, which can be megabytes. It now loads that text only
  for a person's approving message. Answers and privacy rules are unchanged.
- **The judge of a ticket or plan check reads exact wording and can always
  rule.** `check_text_decisions` used to hide some decisions from its judge,
  give it 60 seconds between answers, and end on one malformed answer or a large
  request. Its prompts now carry every decision's exact stored words, and the
  result still quotes them only to the person who typed them. No clock runs
  while the judge works. A faulty answer comes back with its fault, up to three
  times, and its valid parts are kept. A good answer replaces a reported failure
  while the check is running. Each reply holds one
  task of at most 16,000 bytes, so no coding tool cuts it. Identical decisions
  are judged once. A new `reasons` list names everything that left a check
  incomplete. `wording_unavailable`, `request_too_large`, `no_judge` and the
  `timeout_seconds` field are gone.
- **The background conflict check keeps what it already judged.** One timeout used
  to end a decision's check and drop every "no conflict" verdict, so the next try
  asked all of them again. Each verdict is now saved as it lands, the check goes on
  past a timeout, and a retry asks only the candidates still open (migration 039).
  Retry times and the one-at-a-time limit are in the database, so they survive a
  restart and hold across servers. It starts no call once 300 ran in the last hour.
  The log line now counts finished, over-the-cap and waiting decisions apart, and
  says why a pass stopped. See `docs/decision-provenance.md`.
- **Decision searches with common words answer sooner.** When a query's words
  matched most of the decisions, the search read every match's row, and
  hid people's words in up to 200 records to return five. It now counts
  matches in the word index alone and starts with a small batch. The
  results, their order and paging are unchanged. On PostgreSQL 16 with 76,169
  synthetic decisions that all match, 13- and 16-word searches reached the
  three-second statement limit before. With Jev off and 7% of the decisions'
  wording hidden from the reader, they now take under 1.5 seconds on a machine
  that is not overloaded. With about half hidden they can still pass two
  seconds. With Jev on, a search also waits for Jev and reads a second time.
- **A review that loses its kept model session twice now finishes.** When more
  reviews were live than the relay keeps sessions for, a review could lose its
  session, reopen it once, and lose it again. It then failed, and its decision
  check ended as `model_failure`. The first loss still reopens one kept session
  with the whole transcript. After a second loss, the review sends its whole
  transcript with each remaining step and opens no more kept sessions. The
  reply from a lost session is still discarded. Call logs mark those steps
  `unkept_after_loss`. A long pause between steps no longer resets that count.
- **A waiting automatic review no longer starts on a commit that is already
  final.** When every posted review of the commit is 5/5, the waiting review is
  skipped with `final_review_posted`, and Activity shows the pull request as
  Completed. A review someone asked for still runs, and so does one that has
  finished and only waits to post. With `MIRA_GITHUB_COMMIT_STATUS=1`, the
  gate review still runs, because only it sets the commit status.
- **Jev settings survive restarts and releases.** The registry database stores
  the key as authenticated ciphertext. Only a service with the configured
  webhook secret can decrypt it. Replicas pick up changes every 15 seconds.
  If the wrapping secret changes or the stored key fails authentication, Jev
  turns off and Settings prompts the admin to enter the key again. Startup
  can import an existing local key file. Deployments that used ephemeral
  storage need an admin to enter their key once after the upgrade.
- **One oversized model call no longer blocks the review queue.** A call over
  8 MiB, the relay's request limit, fails at once with `prompt_too_large` and
  the next call is handed out. A decision check lookup over
  `MIRA_MCP_MAX_RESPONSE_BYTES` (default 1,000,000 bytes) now returns an error
  that asks for a narrower query, and does not count as evidence. The log names
  each lookup's tool and size. A timed-out model call reports how long it
  waited, not the configured limit.
- **Many large lookups no longer end a decision check.** Each lookup answer had
  a size limit, but one request could carry more of them than the 8 MiB request
  limit, so the check ended with `prompt_too_large` and the review was queued
  again. Kory Source now sends the answers that fit and tells the seat to ask
  for the others again. An answer that was not sent does not count as evidence,
  and no answer is cut short.
- **The decision check asks again when a seat replies with no usable answer.**
  One reply of plain narration, or one lookup with a wrong argument, used to
  end the whole check, and a gate review then could not post. Kory Source now
  asks again on the same session, at most twice per check, and the check still
  fails if no answer comes. The request also states the tools and the answer
  format before the diff, and sends the diff and registry results as many short
  lines, so a seat that shows a long request in parts can read all of it.
  Nothing is left out, and a gate review still requires the check.
- **A gate review asks for its answer again when the reply is not usable.**
  Since the change that let a gate move to another model, a gate reply with no
  valid JSON was never sent back to the seat. When only one model was
  available, the review ended without posting. Each model is now told why its
  reply was rejected and asked once to resubmit before the gate moves on.
- **The map import command prints a short report.** A large map made one report
  line too long for a log service to keep whole. The line now gives counts
  without the placed and skipped ticket lists, and lists kept jobs by id and
  ticket count, up to 20 KB. `kept_jobs_omitted` counts the jobs that list
  leaves out. The admin route's response is unchanged. See
  `docs/process-map-import.md`.

### Added

- **The ticket and plan check reports work the owner did not ask for.**
  `check_text_decisions` returns such an addition with relation `unrequested`,
  quoting the added text and the closest owner record. The new `ticket` argument
  names the request: the owner's records on that ticket and every ticket above
  it. A new `scope` field says whether that comparison ran and why not. Without a
  ticket, or when a parent ticket is not known, the check answers `not_run`. It
  now compares every live record of the owner that the caller may read, from any
  session, so it works in a new session. With no owner record it answers
  `not_run` instead of `ran`. No migration. See `docs/source-questions.md`.
- **Ticket and plan checks say how many decisions they compared.**
  `check_text_decisions` adds `total` and `complete` next to `checked`.
  `complete` is true only when `status` is `ran`: every decision was compared and
  the scope comparison ran. New `agent_requirements` lists agent-authored records
  the text cites as requirements. The submitting agent judges each sentence that
  names one, and a missing or invalid answer makes the check `not_run`. See `docs/source-questions.md`.
- **One script installs shared agent hooks and rules in a repository.**
  `python3 scripts/install_shared_tooling.py --target <repository>` adds hooks
  for Claude Code, Codex, Grok, Antigravity (`agy`) and the kory CLI, and one
  marked section in `AGENTS.md`. A turn is held once when an agent saved a
  memory file with no decision record, or says a rule is saved when no
  `put_decision` call succeeded. A guard stops edits to the installed files and
  reports missing or old ones when a session starts. A repository's own
  settings and rules are kept, and a second run changes nothing. See
  `docs/shared-tooling.md`.
- **The same script installs the core agent skills.** `create-plan`,
  `select-plan`, `implement-work`, `review-work`, `integrate-plan`, `ship-pr`,
  `finalize-pr`, `review-pr`, `investigate` and `linear` reach every repository
  that runs it, and work on a stock macOS. `ship-pr` takes its gate helpers from
  the merge base, so a pull request cannot change the gate that judges it. A
  repository's own skill of the same name is never replaced.
- **The same script connects agent clients to Kory Source.** It adds a `kory`
  MCP server to the project settings of each client, and the guard protects it.
  An existing `kory` server, or one at the same address, stays as it is.
- **Every Jev call is recorded, with what it changed.** Kory Source keeps each
  call's outcome, latency and counts, the word-match ids, the ids only Jev
  added, and how each judged conflict candidate was found. A search that Jev
  added to returns the ids in `jev_promoted`. Records hold ids, counts, scores
  and timings only, and are written in the background.
  `python -m mira.registry.jev_report` joins them to later reads and conflict
  answers. Migration 031 adds three tables. With Jev off or unreachable, every
  answer is unchanged. See `docs/decision-search.md`.
- **MCP clients get decision and work guidance from the server.** `initialize`
  and the tool descriptions explain the workflow, so a client needs no
  repository file or hook. A repository-scoped `get_context` answer adds
  `guidance`: usable operations, ticket integration and review coverage, each
  `unknown` when it cannot be checked. Existing fields are unchanged.
  `get_context` by ticket now finds work held only in Kory Source. `put_work`
  marks a repeated create with `existing: true`, returns the stored work when
  two creates race, and refuses an `id` and `ticket` that name different work.
  `link_work` no longer names a parent the caller may not see. See
  `docs/mcp-standalone.md`.
- **Decision searches accept an `intent` sentence.** `search_decisions` and
  `get_live_decisions` take an optional `intent` (up to 2,000 characters). When
  Jev screening is on, Jev scores decisions against it instead of the query.
  Word matches, filters and cursors never read it, and with Jev off it is
  ignored.
- **The Decisions page shows which job each decision serves.** Where a map is
  imported, the page gains a Job column, "On a job" and "Not on a job yet"
  tiles, a Job filter, and a "Where it sits on the map" block on the panel
  with the job and its Accountable role. A decision follows the job its
  ticket is placed on; there is no second placement. `GET /api/registry/objects`
  takes `job` (a map node id) and `on_job` (true or false); without them the
  response is unchanged. New `GET /api/registry/decision-jobs?ids=` reads the
  jobs for a page of decisions, and `decision-counts` adds `on_job` and
  `off_job` only when a map exists. With no map imported the page is as before.
- **A command loads map files from a shell.** `python -m mira.registry.process_map_import FILE... [--dry-run]`
  validates every file first, then loads each through the same import as the
  admin route. `--dry-run` writes nothing. See `docs/process-map-import.md`.
- **Work by map job.** With a map imported, the Work page gains a To place list
  (open tickets with no job, with any suggested job and a Confirm button),
  a Job filter, Group by Job (process, then job, then tickets) and a Job field
  on the ticket page. `GET /api/registry/work` accepts `map`, `job`, `placed`
  (`yes`, `no`, `none`) and `group=job`; `/work-counts` adds `to_place`. Without
  a map the page is unchanged. Fixed colors on the page now read from tokens.
- **Optional base path.** Set `BASE_PATH` (for example `/source`) to serve the
  dashboard, API, MCP and webhooks under a URL prefix behind a path-based
  proxy. The prefix is removed before routing, the page shell and stylesheets
  point at it, and the session cookie is limited to it. `/health` stays
  unprefixed and requests outside the prefix get 404. One image serves any
  prefix. With it unset, nothing changes. See `docs/sign-in.md`.
- **A role can hold more than one RACI letter on a job.** A map file line may
  give `"letters": ["A", "R"]`; the single `"letter"` form still works, and a
  line with both must agree (`letter` is the strongest, in the order A, R, C,
  I). Migration 030 adds `map_raci.letters`; `letter` keeps the strongest
  letter, and existing rows read as their one letter with no backfill. Every
  read line keeps `letter` and gains `letters`. Gap rules count roles, so one
  role that is Accountable and Responsible satisfies both rules, while two
  roles holding A still flag `many_accountable`. The agent brief lists a role
  under each group it belongs to.
- **One default look.** The dashboard uses the round 24 look: sage chrome and
  paper content in light mode, green as the action color, flat full-width
  menu rows with a 2px edge, 6px cards, 5px controls, one outlined group for
  tabs, and solid overlays. Filled buttons are green in both themes. The
  sidebar shows the Kory leaf and the product name. Set `MIRA_PRODUCT_MENU_URL`
  at run time to an `http(s)` address to turn it into a menu that links to the
  other product; unset, it is a plain mark. `scripts/check_ui_contrast.py`
  checks text (4.5:1) and input border (3:1) contrast in both themes.
- **Opt-in Datadog tracing.** `MIRA_DATADOG_TRACING=1` at run time sends traces
  to Datadog APM for HTTP requests, PostgreSQL statements (psycopg 3), outbound
  HTTP calls, MCP tools, review queue wait and execution, seat work, the hourly
  registry jobs and the import and indexing commands. Time spent waiting for a
  database lock or a shared connection has its own span. Statements carry
  Datadog's `full` Database Monitoring comment, so a query sample links to its
  trace. The `route_timing` line gains `dd.trace_id` and `dd.span_id`, and timed
  responses carry `X-Trace-Id`. Exported data is limited by an allow-list:
  route templates, statement text without literals, hosts and exception types.
  Off by default, with no Datadog setting in the image; the `serve` extra now
  installs `ddtrace`. With tracing on, statements are not prepared on the
  server. See `docs/datadog-tracing.md`.
- **A session is listed even when its caller has no free session address.**
  A caller holding the maximum number of addresses used to be refused, so its
  running sessions never appeared on the Agents page. Such a session now
  registers without a mailbox, under a `s-listed-` address: it is listed,
  renews, streams and is grouped by workstation, but nobody can message it.
  Viewers allowed to message it see `messaging: "unavailable"` with a reason,
  and their sends are refused with that reason; anyone else sees
  `not_permitted` and the usual access refusal, so the owner's account state
  is not revealed. The Agents page shows "Can't receive messages" and turns
  the composer off. Reserved addresses are kept, not reused, and keep their
  reconnect rights; listed-only addresses do not count toward the limit, are
  bounded per caller and are deleted a week after they end. Once a slot is
  free, the next registration moves the session to a real address; retrying
  the old address lands on that same address, so a lost answer never
  allocates a second mailbox or lists the session twice. Migration `024` adds
  two columns. See `docs/agent-network.md`.
- **The Agents page groups agents by workstation, and an owner can start a
  session on theirs.** A machine registers itself as a workstation and checks
  in every 20 seconds, so it is listed even with no agent running: Idle when
  online, Inactive with its last contact time after three missed check-ins.
  Each workstation is an expandable bar with its name, owner, status, agent
  count and a `+`. Your own groups start open, and the groups you open or
  close and your filters are kept in the browser. `+` opens a dialog with the
  target, a repository the workstation offers and a required first message.
  Only the workstation's owner and administrators can use it, on a connected
  workstation, and the right is checked again when the workstation takes the
  request. A request is sent once: a repeated Send or a lost confirmation
  reconciles the same request. Clicking an agent, or opening its link, now
  shows its message panel in a dialog. Sessions from clients that send no
  workstation association stay listed under the name they report, or under
  "Unknown workstation", and cannot be started on. New MCP tool
  `register_workstation`, WebSocket `/mcp/workstation-stream`, and optional
  `workstation_association` and `launch_request` on session registration.
  Start requests are audited without their message. Migration `023` adds
  three tables and two columns. See `docs/agent-network.md`.

- **A finding that needs a person's decision blocks the merge.** The reviewer
  marks such a finding `decision_required`, and a change that contradicts an
  earlier decision with no approval becomes one too. Each is a Blocker, never
  an information note, posted on a diff line a merge gate reads, with a
  disposition per head (`open`, `needs_owner`, `resolved_by_decision`). A reply
  on the finding that cites a live decision a person made, judged by the
  review-mode rules from the pull request's base, resolves it for that head and
  refreshes the gate status. Review API findings carry `decision_required` and
  `disposition`, and jobs list `required_decisions`. Table
  `auto_review_dispositions`. See FORK.md.

- **The dashboard can sign in through Google Identity-Aware Proxy.** With
  `AUTH_PROVIDER=iap` and `AUTH_IAP_AUDIENCE`, Kory Source verifies IAP's
  signed assertion on every dashboard API request (ES256, Google's rotating
  IAP keys, the exact audience) and shows no sign-in page of its own. Only
  Google accounts are accepted, and an account that already signed in with
  Google keeps its dashboard user. `AUTH_ADMIN_EMAILS` still grants admin.
  Session cookies and IAP's unsigned identity headers are never accepted in
  place of the assertion. When IAP's session expires the page reloads once
  through IAP; a failed write is not sent again. Writes that another site
  makes the browser send are refused. A Google account keeps every address it
  has signed in with. Deleting the dashboard user releases its addresses.
  Sign out ends only this site's IAP session. Password stays the default, and
  health checks, MCP, webhooks and API tokens are unchanged. See
  "Identity-Aware Proxy" in `docs/sign-in.md`.

- **Every request writes a route timing line.** The server prints one JSON
  line to stdout per HTTP request (`event` `route_timing`, with `route` as the
  route template, `method`, `status_class`, `outcome` and `duration_ms`), so a
  log-based metric can time each dashboard API route and alert on slow ones.
  Static assets and `/health` are not logged. No setting, endpoint or token is
  needed, and the line never changes a response. See "Route timing log" in the
  README.
- **The session record relabel report says why it left each record alone.**
  `reattribute` now lists the records it checked and kept a person's
  (`kept_human`, with the rule and quote that kept them), the records it
  skipped because someone acted on them (`reviewed_skip`), and the person's
  records whose stored session has no transcript in the bundle, so they were
  never checked (`not_in_bundle`). Which records it relabels is unchanged.
- **Skipped decision conflict checks run again.** Every 5 minutes, a background
  pass judges again the decisions whose write-time check was skipped for
  capacity, timed out, or failed on the model. It runs only when judging is
  already turned on, never uses a decision write's judge capacity, and stops as
  soon as a write or a decision search is running. The reason a check did not
  finish is now stored with the record (migration 018). A check turned off with
  `disabled`, or one that hit the candidate limit, is not retried.
- **Edit a Work ticket as raw markdown.** A ticket's page has an Edit button
  for its title and description. Work filed in Kory Source saves here. A ticket
  copied from Linear saves to Linear first and is stored here only once Linear
  accepts it; if Linear refuses or does not answer, nothing is saved and the
  text stays in the editor. If the text changed since the editor opened, both
  versions are shown. Each edit's history names who made it. Linear edits use
  the existing `LINEAR_SYNC_API_KEY`, which must be allowed to update issues.
- **Work tickets render markdown.** Descriptions and comments show headings,
  lists, tables, task lists, links and code, sanitized; ```` ```mermaid ````
  blocks are drawn as diagrams.
- **Relations look like the Work list.** Each related ticket is the list's own
  row, with its status icon, grouped under Parent, Children, Blocks, Blocked by
  and Related.
- **Decisions follow their ticket's pull request.** A decision on a ticket
  (its `ticket` field, or a `records` link from the ticket's work) reads
  `submitted` while the ticket's PR is open, and `merged` with the PR once it
  merged if the decision was recorded before the merge, from the PR events
  and reported merges Kory Source already stores. Only a ticket with exactly
  one PR is followed; an epic or any ticket with several PRs, and a decision
  recorded after the merge or with no stored merge time, stay as they are.
  It never moves backward and a conflict still reads `merged_with_conflict`.
  `python -m mira.registry.realization follow-tickets [--ticket KEY] [--apply]`
  repairs older decisions and lists the skipped decisions and the
  `tickets_with_several_prs`; without `--apply` it only reports. See
  `docs/merge-reporting.md`.
- **A release can ask for its deployment at once.** After the image and the
  GitHub release are published, the Release workflow's `trigger-deploy` job
  signs in with workload identity (no key or secret) and starts a deployment
  trigger job without overrides. It is skipped until the repository variables
  `DEPLOY_TRIGGER_WORKLOAD_IDENTITY_PROVIDER`, `DEPLOY_TRIGGER_SERVICE_ACCOUNT`
  and `DEPLOY_TRIGGER_RUN_URL` are set, and it runs in the
  `prod-deploy-trigger` environment. A failed trigger fails the run but never
  changes the published image or release.
- **Bounded MCP replies and heavy reads.** Every tool answer has a
  size limit (`MIRA_MCP_MAX_RESPONSE_BYTES`, default 1,000,000 bytes); an
  answer over it is an error that says to narrow or page, and ungrouped decision search
  pages shrink to fit under it. Heavy read calls share 4 slots per process
  (`MIRA_MCP_MAX_HEAVY_CALLS`); a call that finds them full is refused at once
  with a busy error instead of queueing. Writes and server reviews are never
  refused.
- **Each MCP tool call logs its memory.** One line per call gives the tool,
  its duration, response bytes, resident memory before and after, and the
  process peak. A call that raises the peak by 16 MiB or more logs a warning
  naming the tools in flight with it to help diagnose memory spikes.
- **One-time plain wording backfill through Vertex AI.** An explicit,
  dormant import command, `python -m mira.registry.plain_backfill`.
  - **Subcommands:** `plan` (counts only, no model), `preflight` and
    `apply --max-records N`.
  - **Writing:** `apply` fills missing plain titles and summaries through the
    guarded operator setter.
  - **Model call:** one private Claude `rawPredict` call per decision, as the
    import identity. Nothing is queued or stored, and traces carry metadata
    only.
  - **Non-retention checks:** each run first reads back an explicit
    `enabled: false` request-response logging config for the model (a 404 is
    not proof) and checks that project Data Access audit logs are off.
  - **Attestations:** the evidence the identity cannot read (inherited audit
    configs, CVP enrollment) comes from fresh `--evidence` attestations bound
    to the project, location, model and import identity.
  - **Refusal:** if any check fails, the command refuses before calling the
    model.
  - **One row at a time:** `apply` rechecks the operator's access right before
    every model call.
  - **Resuming:** a private keyset checkpoint in the existing import cursor
    table lets a rerun continue with the next row (`--from-start` walks again
    from the first row). Output stays counts-only.
  - See `docs/plain-wording-backfill.md`.

- **Receive-only agent-stream tokens.** A registry JWT whose `aud` is
  `kory-source:agent-stream` opens `/mcp/agent-stream` for its own session,
  and can acknowledge what that stream delivers. `/mcp` and every other route
  that takes a registry JWT refuse it with HTTP 403. Caller, owner, pinned
  session and lease checks are unchanged, and the token acknowledges only
  messages its own connection delivered. `mint_token(..., receive_only=True)`
  signs one; it refuses to combine it with `repos`. See
  `docs/agent-network.md`.

- **A decision's hand-typed wording reaches only the person who typed it.**
  - **Page:** every decision shows a plain title and "What it says", then
    exactly one of "Exact wording (visible only to you)", "Prompt answer" or
    "Bot steering".
  - **Schema:** migration 017 adds `plain_title`, `plain_summary`,
    `wording_source` and `typed_by` to `registry_decisions`.
  - **Classification:** the registry jobs classify existing records in short
    batches. An unclassified record reads as nobody's to see.
  - **Every output is redacted:** the REST API, the MCP tools, search, review
    prompts, judge prompts that leave the service, review hits and question
    narratives. This covers a hand-typed record's wording, owner approval
    words and a person's quoted evidence.
  - **Who reads it:** the typist, signed in to the dashboard or through an
    agent token whose `owner` claim names them. Everyone else sees the plain
    text, or a neutral placeholder until it is written.
  - **Bot text:** quoted passages, and copies of a person's words, are hidden.
  - **Prompt answers:** only an answer that picked an offered option is a
    prompt answer. Typed answers are hand-typed.

  See `docs/decision-wording.md`.
- **The GitHub history import can read only pull requests changed since its last run.** `python -m mira.registry.github_history import --incremental` takes its watermark from the newest completed `github` run for the same repository in `registry_import_runs`: that run's start time, less ten minutes for clock skew. It lists pull requests sorted by `updated` newest first and stops at the first one older than the watermark, so a scheduled run no longer walks every pull request in the repository. An older pull request that was edited, commented on or reviewed since then is read again. The watermark moves only when a run completes. A run stopped by a rate limit, an error or `--max-pulls` finishes `incomplete` and the next run resumes the same window, reading the list again from the top and skipping only the pull request versions it already stored. A listed pull request without a usable `updated_at` stops the run `incomplete` instead of ending the window. With no completed run, `--incremental` is the full walk. Without the flag the import works as before.
- **A corpus policy can let every signed-in dashboard account read imported history.** The corpus access policy accepts `readers_all_dashboard_accounts`, default `false`. When it is `true`, any account with a valid dashboard session reads the corpus, so the Work and Decisions pages list imported Linear tickets and decisions for everyone who can sign in. Without it, an account sees imported history only when `readers` lists it with namespace `dashboard-account`, so a policy that lists only `registry-jwt` readers shows no imported work on the Work page. Listed `dashboard-account` readers keep working either way. The setting does not change `registry-jwt` readers, import operators or the PR reviewer, and an admin flag still grants nothing by itself. A value that is not `true` or `false` makes the policy invalid, which denies every protected read. See `docs/decision-provenance.md`.
- **People and agents can find a running agent session and message it.** The dashboard has an Agents page between Users and Settings: one live list of the organization's agent sessions with owner and workstation filters. Each row shows the task, repository, owner, workstation, ticket and pull request. A row opens the agent's details and a composer that sends as the signed-in person, as a queued message or an interrupt of an active turn, and shows each message's delivery status. Settings → Agent Settings → Communication Preferences, open to every member, holds a person's explicit grants, which start empty, and an "Allow all team members to talk to my agents" setting, which starts on for a member with a dashboard account until they turn it off. An administrator's "Allow all agents to communicate" overrides them without changing anyone's saved choices. One permission covers queueing and interrupting, and dashboard and MCP sends follow the same rule. New MCP tools register, renew, close and find sessions, and send, receive and acknowledge messages. A session's owner comes from the token: its `owner` claim, else a person's `sub`, resolved to the dashboard account with that username, or to the one account it equals ignoring case. A token that names no person registers as "Unknown owner". Re-registering an address keeps one row and fences older connections with a new lease. A session not renewed for 90 seconds leaves the list. A CLI keeps an authenticated WebSocket open at `/mcp/agent-stream` to receive messages while idle. A message stays queued until the recipient's router acknowledges it, is delivered again under the same id after a reconnect, and expires after 24 hours or when its session ends. Migration `013` adds five tables. See `docs/agent-network.md`.
- **The dashboard has a Work page, and every write records whose agent made it.** A Work item after Activity, before Decisions, opens `/work`: work imported from a tracker or written by agents, grouped by status (in progress, in review, todo, backlog, done, canceled) with status and priority icons, 50 to a page with a total. Views are All, Active, Backlog and My work, with a search and filters for team, status, priority, owner, has decisions and repository. Each row shows priority, ticket, status, title, its decisions in effect and proposed, whether unfinished work blocks it, the owner and the due date. On a phone a row shows status, title and due date, and the panel stacks below the list. A row opens a panel with a breadcrumb to its parent, status, priority, owner, who wrote it, due date, delivery state, repository and a link to its source, then its goal, decisions, requirements with their latest verification, relations (parent, children, blocks, blocked by, relates), pull requests and an activity feed of comments and evidence. Each decision and requirement opens on the Decisions page at `/decisions/<id>`; `/work/<id>` opens the page with that item selected. A work item's decisions are those it links with `records` plus decisions, rules and constraints that name its ticket. An agent shows the 🤖 with whose agent it was, never an avatar. The Registry page no longer has a Work tab. `GET /api/registry/work` now pages (`limit`, `offset`, `X-Total-Count`) and filters (`q`, `view`, `team`, `status`, `priority`, `owner`, `has_decisions`, `repo`); each item carries `status_group`, `status_label`, `team`, `decision_counts`, `blocked` and `agent_attribution`. `GET /api/registry/work-counts` returns the group counts and filter choices. `GET /api/registry/work/{id}` carries `agent_attribution` on the work, its linked records and its comments. `put_decision`, `put_work` and `put_evidence` now store a `registry_write` revision with a `decision_author` row (the caller, its model, client and session) and, for an agent, an `invoking_actor` row naming the person whose agent it is. That person comes only from a registry JWT's new optional `owner` claim or a trusted session chain; the optional `client` and `session` claims name where it ran and its session. `mira registry mint-token` gains `--owner` and `--client`, and agent API key entries may set `owner` and `client`. The Linear import records the person whose own account posted agent-written text as that agent's owner. Without a recorded owner the dashboard says "unknown owner".
- **A Kory Code session can supersede, resolve a conflict, or link work or code on the owner's own words.** `supersede_decision`, `resolve_conflict`, `link_work` and `link_anchor` now read the same gateway evidence as `put_decision`. When the gateway's person token for the owner binds the owner's matched message by hash (`decision_evidence_sha256` and `_meta["<prefix>/decisionEvidence"]`), Kory Source checks the binding, checks that the forwarded subject is the token's person and that the message has at least three words, then makes the change. A supersede on the owner's words takes effect at once: the link is active and the old record is superseded (or retired, if it was a proposal never realized) even while the new record is still proposed, and the new record keeps its own status. Without the owner's words an approved record is still superseded only once its replacement is approved. The message is stored word for word as an `owner_message` source revision, with the owner as its `approver`, and listed first in the changed record's `approval_evidence`. Words that ask for a code link, or for a replacement that can no longer apply, are not listed there, so they never become that record's approval. Relationship receipts cite it as their approving evidence. Work and other non-claim records get the stored message and the approver row. A token that carries the evidence claim but whose evidence does not verify is refused, and nothing changes. A token without the claim, such as a Kory chat confirmation, works as before.
- **The dashboard has a Decisions page.** A new Decisions item, right after Activity, opens `/decisions`: one searchable list of every decision, rule, constraint and requirement. Tiles count records in effect, proposed, superseded and with an open conflict. Filters cover kind, status (in effect by default), who (people, agents, unknown author) and repository. Each row shows the title with its id, repository and concept, the kind, who decided it, the date in Eastern time and the status, 50 to a page with a total. A row opens a panel with what the record says, who and when with its source, its history oldest first, its code anchors and the pull request that cites it. Admins can approve or reject a proposed record and retire one in effect. `/decisions/<id>` opens the page with that record selected. A record counts as a person's only when a human author wrote it at the `explicit_human` tier. An agent author or a `bot_proposal` tier shows a 🤖 with whose agent it was, which agent and where it ran, for example "Jordan Patel's Claude agent in Example Code", read only from stored attribution rows and the record's model. With no recorded owner it says "unknown owner". Anything else shows as an unknown author. `GET /api/registry/objects` gains `offset`, a repeatable `kind`, and `who` (`person`, `agent` or `unknown`). It returns the full match count in `X-Total-Count`, and each item lists its concepts. List, detail and chain items carry `agent_attribution` (`owner`, `agent`, `where`, each `null` when unrecorded). The body is still a plain list. `GET /api/registry/decision-counts` returns the tile counts and the repository choices.
- **.NET repositories get symbols, history comments and dependency scans.** Before this change, C# files returned no symbols. They now yield namespaces (block or file-scoped), classes, records, structs, interfaces, enums, and their methods, constructors and properties. Each member has a qualified name such as `Acme.Billing.Invoice.TotalAsync`. As a result, C# code gets symbol anchors, blast-radius indexing and symbol-scoped context. Repository history import reads `.razor` files: Razor `@* *@` comments, HTML comments, and C# comments inside `@code` and `@functions` blocks. The dependency indexer parses `*.csproj` `PackageReference` entries, `Directory.Packages.props` central versions and `packages.lock.json` resolved versions. It stores them as `nuget` packages, which OSV.dev scans in the `NuGet` ecosystem. A package that `packages.lock.json` resolves to different versions for several target frameworks is stored once, at its lowest version. NuGet version ranges such as `[1.2.3, 2.0)` are queried at their lower bound.
- **A later owner correction supersedes the earlier record with no click.** The corpus policy accepts `owner_corrections: {mode, identities}`. `mode` is `off` (the default), `preview` or `apply`. `identities` lists the owner's verified ids per source: `session` emails, `linear` user ids and `github` node ids. A display name never maps to the owner. A new pass, `python -m mira.registry.owner_corrections run --apply` (also the `owner_corrections` source importer), runs in the import job after the Linear, GitHub and session imports. It pages the corpus's imported records by id and judges each live owner record against every earlier live record that shares an anchor, ticket or concept, with no cap, reading candidates 200 ids per query. A record is the owner's only when every statement in it comes from an owner identity, and "earlier" is when the source said the text, never when a person approved it. An imported record with no source time is never ordered, so its pairs are not judged and are counted as `pairs_undated`. It uses the existing contradiction judge on a worker-answered seat, under the existing import admission. When the judge finds a reversal with confidence of at least 0.8, the owner's own earlier record and any agent record are superseded. A teammate's record gets a proposed `conflicts_with` link for a person to review. Agent-marked text, and text from an unknown or unverified account, never supersedes anything. `preview` records what the pass would do and changes no record. `report` prints the outcome counts, and the count of each relation (narrows and widens apart) at and below the 0.8 threshold. Every judged pair is kept in `registry_owner_corrections` (migration `014`), and a rerun skips pairs already judged at the same revisions. Both a supersede and a conflict link lock and re-read both records first: a pair whose record stopped holding is not acted on, and one whose record changed revision or author while it was judged is judged again. A policy change of mode or owner ids during a run stops it before the judged batch is written, and a run resumes only under the same manifest, operator and judge model. A failed judge call or a changed pair is retried by the next run even if a later page fails, and an incomplete run exits nonzero.

### Changed

- **Ticket dispatch is on by default, with a kill switch.** Once the
  organization, repositories and workstations are configured, dispatch runs
  unless `KORY_SOURCE_TICKET_DISABLED=1` is set. A deployment that set
  `KORY_SOURCE_TICKET_ENABLED` to anything other than `1` stays stopped, and an
  administrator pause still stops dispatch. **A configured deployment that left
  `KORY_SOURCE_TICKET_ENABLED` unset starts dispatching on upgrade.** To keep it
  stopped, set both `KORY_SOURCE_TICKET_DISABLED=1` and
  `KORY_SOURCE_TICKET_ENABLED=0` before upgrading, or pause it as an
  administrator. Earlier versions read only the second setting, so keep both
  while a rollback is possible. See `docs/ticket-dispatch.md`.

- **Glass look and grouped menu.** New light and dark color tokens, a ground
  behind the dashboard, and a frosted sidebar. The top bar is gone: pages keep
  their own headings, detail pages show a breadcrumb row above the heading, the
  sidebar collapse control moved into the sidebar header, and phones keep one
  slim row with the menu button. The menu is grouped into Plan, Build, Code and
  Admin, with Dashboard alone above them. Card, button, field, sheet and dialog
  surfaces read the new tokens, and text pairs were checked for contrast in
  both themes.

- **Dashboard rules are read-only.** Creating, editing, toggling or deleting
  global rules, repository rules or repository review context returns `410
  Gone`. Active ones keep applying until the repository's Git rules contain a
  whole-repository equivalent of every one; then it switches to Git-only rules
  for good. The Rules page lists each dashboard rule as in Git, only in a
  folder, past the rule budget, partly in Git or not in Git. Learned rules and
  their approvals are unchanged.

- **Every pull request review is finished and posted through one route.**
  The automatic gate posted "Confidence: 5/5, Safe to merge" over Blockers
  because only `review_pr` lowered the score once findings were in.
  - **Finishing:** `mira.core.review_finish.finish_review` now holds the score
    at 2 or below with any Blocker and at 3 or below with three or more
    Warnings, on every route, after decision Blockers are attached.
  - **Publishing:** `mira.review_publish.publish_review` is the only caller of
    a provider's `post_review`. The GitHub, GitLab and Forgejo providers
    only transport the rendered review.
  - **Gate:** the stored `posted_confidence` is the clamped walkthrough score
    of the posted review, so a head with a Blocker is never a final 5/5.
    Confidence text in a summary is ignored. An adopted review records the
    lower of its own score and the local clamped score (0 when its score
    cannot be verified). With no local score, a verified adopted 1/5 or 2/5
    is kept and a higher score records 0. A 1/5 or 2/5 adopted review fails
    the gate commit status.
  - **Rejected inline batches:** GitHub and Forgejo post one body-only review
    on the reviewed commit with every finding, instead of comment by comment.
    GitLab uses all three SHAs of the reviewed diff version, posts the review
    note before any discussion, and raises on a failed note, versions list or
    inline finding that cannot be posted even as a note. A retry skips only
    the bot's own notes and discussions an earlier attempt posted, matched by
    exact body; another user's note never stands in for one.
  - **`review_pr` (CLI and webhook handlers):** posts one review on the
    commit it reviewed, with the walkthrough in its body. The "Reviewing
    this PR…" placeholder and separate walkthrough comment are gone, and
    findings outside the diff move into the body instead of being dropped.
  - **Model footer:** GitLab and Forgejo reviews now carry it too.
  - See `docs/review-pipeline.md`.
- **The Work page loads faster.** A ticket's page reads its relations in a
  fixed number of queries (an epic with 60 relations: 178 queries before, 20
  now), the list sorts without working out each status six times, and a
  ticket's page no longer loads the list behind it.
- **MCP decision reads are short and ranked by relevance.**
  `search_decisions` and `get_live_decisions` return short rows by default:
  id, title, summary, who (person or agent), date, status, ticket and the
  decision's page link (`url`, built from `MIRA_DASHBOARD_URL`). Whole records
  come with `detail: "full"` or a read by `ids`. The default page is now 5
  (it was 20). Word searches ignore common words, match word starts, weigh
  rare and title words more, need more than one common word, and rank a
  person's record first at an equal match. New `tickets` and `session`
  filters. `get_context` for a ticket returns short rows and the newest 20
  comments, and `ask_source_question` returns a short cited answer with the
  graph only on request; a free-text question also gets its best matches.
  The text copy of every answer has no spaces between tokens. On a synthetic
  corpus, a 10-result search goes from about 5,500 to about 850 tokens. See
  `docs/decision-search.md`.
- **Registry JWTs with an empty `aud` are refused.** A token whose `aud` is
  `""` or `[]` used to verify as an ordinary token; now any present `aud`
  other than the stream audience is refused. Issuers omit `aud` on ordinary
  tokens.

- **MCP decision searches return ranked pages.** `search_decisions` and filtered `get_live_decisions` return 20 decisions by default, up to 200 per page. When `has_more` is true, use `next_cursor` with the same filters to continue, even when a page is underfilled. If ranked candidates change between calls, restart the search. Production searches timed out at about 1,800 decisions and 3.8 million characters, keeping decision checks from finding the owner's instructions. Work searches still return every match, and explicit ID reads still return every visible record requested. Both tools reject retired search kinds on searches.
- **Each kind of registry record has its own table, and work is keyed by its ticket.** Migration `016` moves every record out of `registry_objects` into `registry_decisions` (`dec_` ids), `registry_work`, `registry_concepts` (`cpt_`), `registry_evidence` (`evd_`) and `registry_documents` (`doc_`). Each table keeps only the columns its kind uses. A work item's id is its ticket in lower case (`abc-123`). Everything that names a record moves with it: relationships and their evidence, anchors and anchor evidence, conflict answers and prompts, decision evidence and versions, attributions, owner corrections, pair comparisons, agent and learned rule state, and comments, which now point at their work through a new `registry_comments.parent_id`. Lifecycle events keep the id they were written under. Rules, constraints and requirements are now decisions, and kind is no longer part of the API, the MCP tools or the dashboard. `put_decision` takes no kind, `search_decisions` and `get_live_decisions` take `work: true` instead of `kind: "work"`, and `put_evidence` takes `decision_ids`. Evidence can verify any decision, and the Work page's Verification section lists the decisions with evidence. The org-wide entries in a review's context are the org-scoped decisions recorded directly (not imported). The work link `addresses` is now `records`.
- **Every old id keeps working.** `registry_id_aliases` maps each `reg_` id to the id the record has now, and the API, the MCP tools, the dashboard and stored citations all resolve it. An old `/decisions/reg_…` link opens the record at its new address, and an old link to work opens `/work/<ticket>`. The legacy names are still accepted: a `kind` of `rule`, `constraint` or `requirement`, a search with `kind: "work"`, `requirement_ids` and the `addresses` link.
- **One ticket, one work item.** `put_work` now needs a ticket, and writing work for a ticket that already has it returns the existing item. The migration merges two work items for one ticket into one. A Linear import's copy wins, and the links and comments of both are kept. Work with no ticket stays in `registry_objects`, and the migration logs it, with its link counts, for a person to decide on. When a Linear issue moves to another team, its work takes the new key, and the old key keeps resolving.
- **Startup does not wait on the split.** Migration `016` only creates the tables. The registry jobs then copy the records and rewrite every reference in short committed batches, after the service is up and outside the migration lock: 100 records at a time together with their links in indexed tables, then the remaining references 1,000 rows at a time. One instance copies at a time; another skips its turn rather than wait. Each batch is safe to repeat, so a copy that stops anywhere resumes from where it stopped. Until a record is copied, reading or writing it by id (a `reg_` id, its new id, or its ticket) moves it at once, with its links, so a write always lands in its table. A read-only connection reads it from `registry_objects`. Lists and searches show the records copied so far. An import of a source item still waiting is applied to that record rather than creating a second one. For two days after the first complete copy, the hourly job also copies records an instance still running the older release writes to `registry_objects`. `registry_objects` itself is left in place, unchanged, and is no longer written. `scripts/bench_registry_split.py` times the copy on a synthetic production-sized database.

- **A Work ticket opens on its own page at `/work/<ticket>`, and its decisions slide in beside it.** Clicking a row on the Work page opens the ticket's full page, addressed by its ticket key in lower case, for example `/work/eng-123`, instead of a panel beside the list. Work with no ticket keeps its id in the address. An old `/work/<id>` link, or a ticket key in another case, loads the ticket and replaces the address with the canonical one. The list opens on My work. Clicking a decision on a ticket slides in the Decisions page's own panel from the right, with the same text, history, actions and Copy link; closing it shows the ticket again. `GET /api/registry/work/{work_id}` accepts a ticket key in any case as well as an id; when several work items name the ticket, the imported one wins, then live over retired, then the oldest.

- **The Decisions list shows Bot and Author columns and no kinds.** The Who column is replaced by two columns. Bot says Yes with a bot icon for an agent's record, No with a person icon for a person's, and Unknown with a question mark when nobody recorded the author. Author gives the person's name, or whose agent it was, for example "Jordan Patel's Claude agent in Example Code". A phone or tablet row shows both under the title. The Who filter is now the Bot filter, with Anyone, Yes (bots), No (people) and Unknown, and filters as before. The page no longer names kinds: the kind filter, the Kind column, the kind on phone rows and in the detail panel, and "rule, constraint and requirement" in the subtitle are removed. The list still asks the API for all four kinds. The detail panel stays beside the list from 1280 px. The table shows from 1024 px, and long titles and names wrap so no column is cut off. The API is unchanged.

- **A work search returns every match with short fields.** A `search_decisions` or `get_live_decisions` search with `kind=work` returned whole work items. A search with about 16,000 tickets was larger than Cloud Run's 32 MB response limit and failed. It now returns every match with only `id`, `ticket`, `title`, `status`, `status_name`, `team`, `updated_at` and `source_url`, and `has_more` stays false. There is still no limit on the number of matches. `get_live_decisions` returns these matches as `items`, not grouped. To read the full work items, pass their ids to `get_live_decisions`. Decision, rule, constraint and requirement searches, and the review's own decision tools, return what they did before. A test searches 16,000 work items, gets all 16,000 back, and checks the response stays under 32 MB. That response is about 7.8 MB.
- **Every merge to main that passes CI is released.** A new Auto release workflow runs when CI succeeds on a push to `main`. It tags the newest `main` commit whose CI push run succeeded with the next patch version, the highest `vX.Y.Z` tag plus one, and starts the Release workflow for the tag. CI for an older merge that finishes late therefore still releases the newest green merge. If Release cannot be started after four tries, the tag is deleted again so a rerun can cut it. Release then runs its tests and every image audit as before, and pushes the image to ghcr.io and publishes the GitHub release only when they pass. A commit that already has a `v*` tag, or that a newer release already contains, is skipped. Runs are serialized, so two merges never take the same version. `scripts/next_release_tag.py --commit <sha> --dry-run` prints the decision without changing anything. AGENTS.md records this as the approval for these patch releases only.
- **Decisions are records of what happened, never proposals.** Every decision, rule, constraint and requirement is recorded as what happened, with its provenance: who said it (`author_kind` and `authority_tier`) and the source quote. Statuses are now `recorded`, `superseded` and `retired`; `proposed`, `approved` and `rejected` are gone. `put_decision`, every importer and the learned-rule and AGENTS.md mirrors write `recorded`. The tier `bot_proposal` is now `agent_authored`. For one release the old status and tier names are still accepted on input (search filters, import items, batch actions) and mean the new ones; output uses only the new names. Confidence now weighs who said it instead of approval: a person's live record scores at least 0.85 and an agent's at most 0.67, with no age penalty. Approve, reject, restore and the 14-day expiry are removed. A person can **confirm** an agent's record, which makes it theirs (`author_kind` human, tier `explicit_human`, a `confirmed` lifecycle version) and changes nothing else, or **retire** any live record. `POST /api/registry/objects/{id}/confirm` replaces approve and reject, `retire` takes an optional `reason`, `batch-decision` takes `confirm` or `retire`, and `GET /api/registry/expired` and `POST .../restore` are removed. The old `POST .../approve` and `POST .../reject` routes stay for one release and change nothing. Links have no pending state either. A supersede or correct link is active when it is written. An agent's record never replaces a person's record: unless the owner's own words ask for it, an open `conflicts_with` finding is recorded instead for a person to answer with `resolve_conflict`. Conflict findings are `active` until answered. `keep` retires the new record (reason `conflicts_with_existing`), and `supersede` replaces the existing record without changing who wrote the new one. A merge with an open conflict is `merged_with_conflict` for any live record. Reviews read people's records first, then agents'. A person's record is a human author at the `explicit_human` tier, the dashboard's who rule; reviews label and order records by it, and only such a record gets the person weight in confidence. A human author at another tier, or an agent author at `explicit_human`, scores and reads as not a person's. A startup `refresh_confidence` step, safe to repeat, rescores rows that an earlier formula stored, without changing `updated_at`. `explain_pr_decisions` treats a supersede or correct link that is not active as history. An active link from an agent's record over a person's record, with no person's action or words behind it, is `insufficient_evidence`, never `agent_supersession`. `context_for_paths` takes `include_agent_records` instead of `include_proposals`. The `explain_pr_decisions` verdict `proposed_supersession` is now `agent_supersession`. Import counts `approved` and `proposed` are now `by_person` and `by_agent`. The review hit key `proposal_id` is now `conflicting_id`. The dashboard Decisions page shows Live by default and counts every live record, with tiles Live, Said by an agent, Superseded and Open conflicts, and admin actions Confirm as mine and Retire. The Registry page's Proposals tab is now Open conflicts, and its Expired tab is gone. Work rows show a person's decisions and agents' records apart. Migration `015` maps existing rows: proposed and approved become `recorded` and keep their `author_kind` and `authority_tier`, apart from the `bot_proposal` rename. An approved row does not by itself mean a person stood behind it: the old code also set `approved` for merged-PR auto-approval, review-learning rules, non-claim imports and source restores. So a startup and periodic `settle_approved_tiers` job, safe to repeat, gives `explicit_human` only to approved decisions, rules, constraints and requirements that a person approved through the registry's approve or conflict-supersede route (an `approved` or `approved_supersede` lifecycle event with a human actor). It records one `tier_from_person_approval` lifecycle version for each upgraded row, and logs the counts. `decided_by` alone is not evidence. Other approved rows keep their tier; rows a person rejected become `retired` with their reason kept (`conflicts_with_approved` becomes `conflicts_with_existing`); `bot_proposal` becomes `agent_authored`; proposed conflict findings become `active`. Proposed supersede and correct links are parked, and the registry's periodic `settle_waiting_links` job then applies each one when the older record is an agent's, or records an open conflict when it is a person's.
- **Decisions the 14-day expiry rejected are recovered.** The expiry rejected agent-imported history that no person had rejected. The registry's periodic job (`recover_expired`, first run about a minute after startup) gives each such row the state it would have had without the expiry: a live `recorded` record, or `superseded` when an active `supersedes` or `corrects` link points at it or a later live record of the same source passage replaced it. Authorship is unchanged. A recorded conflict with a person's decision stays open in the conflict system. Each row gets one `recovered_from_expiry` lifecycle version. The job is safe to repeat and logs counts by source before and after. `GET /api/registry/expiry-recovery` (admin) returns the rows still expired and the rows recovered, by source and state.
- **Every connected repository indexes on its own.** Before this change, a repository registered by a GitHub App installation or an added repository waited as pending until someone clicked Index. Relationships, Vulnerabilities and blast radius stayed empty until then. Now each newly registered repository starts a full first index right away. On server start, after crashed `indexing` rows are healed, every repository still pending gets one first index. Repositories that are already ready or indexing are never indexed a second time, and a repository set to `index_mode='none'` in setup stays opted out. The Index button works as before. GitHub repositories now use their own installation's token for the first index, so repositories from several installations all index.
- **Retired, superseded, expired and rejected records never count as decisions that hold.** `search_decisions` without a `status` now returns only proposed and approved records. `get_live_decisions` puts rejected and expired records in history, not in groups. The review's Decisions check no longer reports an anchored or ticket-linked record that stopped holding, unless an edge ties it to a decision the pull request states. Chains, decision history and an explicit `status` filter still read every status. No record, evidence, revision or relationship is deleted.
- **Kory names replace the router-acp names.** Kory Source now uses the kory CLI's names. The old names still work, so an upgrade breaks nothing. Each old name logs one deprecation warning per process, and when both names are set the new one wins. The `llm.provider` value `router-acp` (or `router_acp`) is now `kory`. The `llm.router_acp_*` settings are now `llm.kory_*`: `kory_url`, `kory_token`, `kory_session`, `kory_timeout_seconds`, `kory_max_retries`, `kory_priority`, `kory_conversations` and `kory_conversation_idle_seconds`. The environment variables `MIRA_ROUTER_ACP_URL`, `_TOKEN`, `_SESSION` and `_ALLOW_UNTRACED` are now `MIRA_KORY_URL`, `MIRA_KORY_TOKEN`, `MIRA_KORY_SESSION` and `MIRA_KORY_ALLOW_UNTRACED`. The unpinned model `router-acp-default` is now `kory-default`. The `router_acp_*` error codes are now `kory_*`, and stored `router_acp_*` values are still read. `python -m mira.registry.session_history export-router-acp` is now `export-kory`. Its `--state-dir` default follows the kory CLI: `~/.local/state/router-acp` when that folder exists, otherwise `~/.local/state/kory`. The modules `mira.llm.router_acp` and `mira.registry.router_acp_export` are now `mira.llm.kory` (`KoryProvider`) and `mira.registry.kory_export` (`export_kory`). The old import paths and names are aliases. Trace and context names change as well: the span `kory_source.router_acp.complete` is now `kory_source.kory.complete` and its `provider` attribute is `kory`, and the `mira_router_acp_*` context variables are now `mira_kory_*`. The settings API reports the model-catalog backend as `kory`, not `router-acp`. The image's agent CLI configuration names the `kory` provider, and the reviewer image smoke test mounts only `/root/.config/kory`. The router is passed the kory CLI's `KORY_HELPER_EXE`, `KORY_MCP_CATALOGS`, `KORY_MCP_DIR` and `KORY_OPERATOR_TOOL_WAIT_MS` beside their older `ROUTER_ACP_*` names.
- **The bundled session router comes from the agent CLI.** The image no longer checks out or builds the archived standalone router. `kory` and `router-resource-run` are both built from the agent CLI tree, and the in-service reviewer starts `kory router serve`. The `router_acp` manifest entry, its override, the `ROUTER_ACP_REPO` setting, the `ROUTER_ACP_REVISION` build argument and the `io.kory-source.dep.router-acp` label are removed; the `agent_cli` entry covers the router. Mount the router configuration at `/root/.config/kory`; `/root/.config/router-acp` is still read when the new path does not exist. The image sets `KORY_CREDENTIAL_REFRESH=off`. `KORY_BIN` names the binary, and `ROUTER_ACP_BIN` still works as an older name. Router notices that start with `kory · ` are removed from review text like the older `router-acp · ` ones. The seat provider's own names moved to kory names; see the next entry.
- **A finding that wants a human decision never blocks.** A `HUMAN ATTENTION` finding is posted as an information note that starts `ℹ️ For information, does not block:`. It is never a Blocker and never a Key Issue, and it carries no suggested change. A finding that asks a person to add, choose, set or introduce a cap or a limit is not posted; a finding that only mentions one, such as a `db_max_connections` setting, stays a note. No review text tells a person to reply to the bot: the reject line under each comment, the reject paragraph in the help reply, the help footer and the `review-rest` hint are removed. The `reject` command itself still works. The review instructions say never to ask a person for a cap or a limit.
- **Decision flags are short plain-language notes.** The Decisions section prints one note per behavior change. A change that departs from an earlier decision prints a decision note: what the pull request changes in plain words, who made the earlier decision, when, where, a short quote and its link, and who chose the pull request's version. A change nobody asked for prints a new-behavior note with who chose it and the closest thing a person asked for. Each note says it does not block. Notes show no registry ids, no verdict names and no approval wording, and they never ask anyone to reply or act. A change a person asked for, in a ticket, a session, the pull request or a question pick, prints nothing. A row with no plain-words description still prints its note, saying the review did not describe the change, and never shows pasted rule or code text. The review fills the earlier decision's person, date, source and link from its registry record. The review instructions also stop asking a person about how the reviewer sorts or prints decisions.
- **An extracted record no longer stays live after its source stops saying it.** A record is keyed by its passage, so an edit that changed or removed a passage left the old record live with nothing to update it. After each stored revision, Linear, GitHub and Slack retire records whose quotes are missing from the latest text. They use `source_retired` and restore the previous status if the quote returns. A record a person rejected, retired or superseded keeps its state. A git file's record is retired when its quote is not in the file at the imported commit, and a removed file retires all of its records. Evidence is never removed. Migration `010` adds two indexes for the lookups: `registry_decision_evidence (evidence_id)` and `registry_source_revisions (source_system, parent_source_id)`.
- **Deleted and withdrawn text retires its records.** A deleted Slack message, a GitHub comment the complete listing no longer returns, and a Linear comment that Linear answers does not exist each get a deletion record, and their records are retired. Linear gains a third sweep, `comment_reconcile`, for this, under the same mass-absence limit as the document sweep. An archived, canceled, duplicate or trashed Linear ticket, and a pull request closed without merging, withdraw their text until restored. Late Slack events no longer bring back replaced or deleted text.
- **Imported proposals never expire.** An agent proposal imported from history (Linear, GitHub, git, Slack or a session transcript) stays proposed until a person approves or rejects it; the 14-day expiry from #86 no longer reaches it. Only an agent proposal made in the registry itself (`put_decision`) still expires 14 days after its creation or latest restore.
- **Agent-written text posted through a person's account is no longer stored as that person's.** Text that opens with `🤖 Bot note:` or the Kory Code relay stamp now states an agent author for Linear, GitHub and Slack imports. Decisions extracted from it are `bot_proposal`, not `explicit_human`. A person quoting such a line inside their own text keeps their authorship.
- **Imported Linear tickets and documents carry their own author.** They were all written as an approved human record by a fixed importer identity. Each one now takes its author from its text markers, then its creator's account. A person's ticket stays approved and names that person. A ticket an agent wrote, or one with no person's account behind it, is `proposed` with reason `agent_authored`. It stays readable through `work_by_ticket` and `get_context`. A later version that gains or loses the marker changes the label, and a status a person set through the registry is kept. Mirrored comments store the same answer in a new `author_kind` column (migration `009`), and the work context returns it. Rows imported earlier keep their old label until they are re-read or repaired.
- **History imports can run inside the service.** The in-container worker claims history-import batches and answers them through the bundled router, so a standalone deploy needs no outside relay. Decision classification honors `MIRA_KORY_ALLOW_UNTRACED=1`. Without that opt-out, a missing collector still fails closed with `kory_tracing_unavailable`. Hickory deploys keep their collector configured and the opt-out unset.
- **A failed session-history import says where it stopped.** The catch-all failure line now names the exception class and, during the per-transcript loop, the transcript's position and stage, for example `at transcript 3 of 808 during classify (RegistryError)`. It still prints no exception message, path, source text or address, and the command still exits 1.
- **The bundled Codex CLI follows the newest release.** It was pinned at 0.145.0. The optional `codex-cli` backend now runs whatever version the image was built with. The runtime Node.js moves from 20 to 22, which the Claude ACP adapter requires. The UI is still built with Node.js 20.
- **The image audit allows the bundled programs their reviewed strings.** At the exact paths of the router, the agent CLI, the Node runtime, the Codex binaries and the Grok binary, the audit accepts that file's listed strings: the name of an unrelated DNS library and its crates, the address the agent CLI's updater downloads from, a run of environment-variable names after a token prefix, and three runs of base64 in Node. The Codex binary's hash pin is removed, because Codex now follows its newest release. Any other match in those files, and the same strings in any other file, still fail.
- **A running automatic review is not cancelled by a newer push.** The review finishes and posts on the head it started. At most one newer head of that pull request stays queued, and a later push replaces the queued head. A second head of a pull request does not start while one is running.
- **Automatic reviews survive a process restart and prefer a fresh head.** A running head that has not started posting is queued again when its lease lapses or the process shuts down. A replacement process waits 60 seconds before taking a lease that just lapsed. The service claims the newest queued head first and leaves older heads queued. The default service concurrency is 8 reviews, and the default seat-worker call concurrency is 16, both still inside their existing caps.
- **A pull request event retries a skipped head only when a retry can help.** A head skipped without posting is queued again only for a skip that can clear by itself. These are `post_transient_failed`, `post_retry_exhausted`, `github_unavailable`, `provider_error`, `deadline_exceeded` and `paused`, listed in `RETRYABLE_SKIP_CODES`. Every other code stays skipped until a push brings a new head, for example `write_blocked`, `diff_unavailable`, `post_failed`, `review_failed`, `internal_error` or `interrupted_retry_cap`. A GitHub write that kept failing transiently through the two-hour posting window is now marked `post_transient_failed`, not `post_failed`, and `post_failed` now means GitHub refused the write. A review stopped by a provider seat exhaustion, workstation outage or timed-out completion is marked `provider_error`, not `review_failed`. A catch-all router failure, such as a rejected token, stays `review_failed`. A force-push back to an older skipped head is retried. When a `synchronize` event's `before` is the newest head on record and the pull request's `updated_at` is after that head was recorded, the older head is current. It is queued again even though a newer head's row exists. A late or redelivered event for an older head still does not take over from a newer head, and an event without `updated_at` never does. The first provider error in the exception chain decides. A deterministic provider error raised while an outage was being handled stays `review_failed`, and so does any error raised with `from None`.
- **An automatic-review head stops after three interruptions.** The third lapsed lease or shutdown marks that head skipped with `interrupted_retry_cap` instead of queueing it again. A newer head, and a head that already started posting, are unchanged.

### Added

- **CI can report merges without a webhook.** `POST /api/registry/observe-merge` takes `{repo, target_branch, base_sha, head_sha, merge_sha, pr_number?, commit_shas?, session_ids?}` and applies the webhook's merge transition: a matching claim becomes `merged` with `merge_commit` set, or `merged_with_conflict` when its conflict is unresolved. A merge never resolves a conflict and never approves. A work object in a matched session gets `merge_commit` set; its `delivery_state` is unchanged. Claims and work match by session, given directly or through verification evidence recorded at `head_sha` or one of `commit_shas`. A replay changes nothing. The route needs a registry JWT whose new `repos` claim, copied from the agent API key's `repos` list, includes `repo`; a token without the claim is refused. `/mcp` still does not enforce `repos`. `mira registry observe-merge` exchanges the key in `KORY_SOURCE_AGENT_KEY` and posts the report. See `docs/merge-reporting.md`.
- **Opt-in GitHub commit status for gate reviews.** With `MIRA_GITHUB_COMMIT_STATUS=1`, an automatic gate review also sets the `kory-source/gate` status on its head: `failure` with a Blocker, `success` otherwise. It is off by default, opinion reviews never set one, reviews stay `COMMENT`, and no required check is added. The GitHub App needs **Commit statuses: write**.
- **The review API can run a review inside the service.** `POST /api/reviews` takes an optional `execution_mode`: `requester` (the default, unchanged) or `server`, accepted when `MIRA_REVIEW_API_SERVER_EXECUTION=1`, otherwise `503 server_execution_unavailable`. A server job runs every model call in Kory Source: on the service's own router seat when `llm.provider` is `kory`, each call still recorded as a work row, or on the configured standard provider otherwise. It never has `pending_work` and never writes to GitHub. Standard-provider calls are recorded in `model_calls`, and a failed call fails the job. An instance with the flag off never claims server jobs. A server-mode local snapshot needs no GitHub App, and the executor now starts without one. Server jobs have no queue or running limit; `MIRA_REVIEW_API_MAX_QUEUED` and `MIRA_REVIEW_API_MAX_RUNNING` count requester jobs only. The job view gains `execution_mode` and `decision_check` (`status` and the contradicted approved decisions as notes, never findings). The `review_api_jobs` table gains an `execution_mode` column, added in place on an existing database.
- **`mira review-gate`.** Submits a diff from stdin as a server-mode review, waits for it, prints findings, decision notes and the report URL, and exits 0 (no Blocker), 1 (a Blocker finding) or 2 (no verdict: bad input, an HTTP error, a response that is not a review job, a failed or interrupted job, a timeout, a deduplicated job on another base or role, or any unexpected client error). Contradictions never block. `--json` prints the verdict and the job.
- **`REGISTRY_EXTRACTION_TRANSPORT=llm`.** Decision classification can run on the configured standard provider. `router` stays the default.
- **A startup warning for untraced router calls.** When `kory` is the provider, `LLM_OTLP_ENDPOINT` is unset and `MIRA_KORY_ALLOW_UNTRACED` is not `1`, the server logs one warning at startup. Each call still fails closed.
- **`/mcp` works without a gateway.** `POST /api/registry/token` exchanges an agent API key for a 15-minute registry JWT `{kind: "agent", sub, model, exp}`, signed HS256 with `REGISTRY_JWT_SECRET`. Keys are SHA-256 digests in the JSON file named by `REGISTRY_AGENT_API_KEYS_FILE`, re-read on each request. Every entry must be an agent, so the route never mints a person's token, and a dashboard session cannot mint. The route answers 404 while the file is unset. An agent API key opens no other route. `mira registry mint-token` prints a token signed with an HS256 secret from an environment variable or an RS256 private key file. `docs/mcp-standalone.md` covers key setup and the Claude Code, Codex and kory CLI router configuration.

- **Kory CLI session history can be exported per working folder.** `python -m mira.registry.session_history export-kory` reads the kory CLI's `sessions.db` and `shards/sessions-<hash>.db` read-only and writes canonical `kory_code_session` transcripts and an importable bundle. `--cwd-prefix` is required and matches by whole path segment on both the written and the resolved folder, so one workstation's other organizations' sessions are never exported. Only prompts and final replies are kept. A cursor in the output folder makes later runs skip unchanged sessions. See `docs/decision-history-import.md`.

- **Admins approve or reject many proposals at once.** The dashboard's Proposals tab has a checkbox per row, select all, and Approve selected / Reject selected, shown to admins only. `POST /api/registry/objects/batch-decision` takes `{ids, action: "approve" | "reject", reason}`, needs an admin session, and accepts any number of ids. Each record is decided on its own: it gets its own lifecycle version and approver or reviewer attribution, and the response lists each id's outcome, so one failure does not stop the rest. A record the caller cannot see reports `not found`, the same as a missing one. The single-record approve and reject routes still change nothing.

- **README: building the image for another registry.** The registry is part of the tag passed to `scripts/build_reviewer_image.sh`, which builds locally and never pushes; push the tag with `docker push`.

- **A gate review prints the Decisions section.** The automatic review reads the investigate skill's review mode and the review-pr decisions reference from the pull request's base commit, prints that check, and files each unapproved contradiction or extrapolation as an inline blocker. When the check cannot run, the review says `Decisions were not checked.` The review still posts. The capped registry judge stays off.

- **AGENTS.md hard rules are mirrored into the registry.** A bullet in any `AGENTS.md` of a configured repository that names an existing hook file becomes one proposed `rule` anchored to that file; every other bullet is listed in the run report as an exception. The hourly registry job checks each repository's head commit and does nothing when it has not moved; a default-branch push runs the same sync once the GitHub App is subscribed to `push` events. Edits keep the rule and its status and save the old text as a version, renamed or moved hooks are re-anchored, a removed bullet or hook retires the rule with `source_removed`, and a reappearing bullet restores it. A partial GitHub read writes nothing. It is off unless `REGISTRY_AGENT_RULES_REPOS` and `REGISTRY_AGENT_RULES_HOOK_DIR` are set, and `REGISTRY_AGENT_RULES_MODE` defaults to `dry-run`, which stores only the report. Admins can run it with `POST /api/registry/agent-rules/sync` and read the newest report with `GET /api/registry/agent-rules/report`.
- **Imported Linear tickets keep their priority, due date and exact status.** Each Linear issue's work record stores the priority number and label, the due date, and the workflow status name, such as `In Review`, beside the existing `delivery_state`. `work_by_ticket` and `get_context` return them. They mirror Linear and are read-only in the registry: `update_work` refuses to change them on a Linear ticket, and no caller field sets them. Migration `008` adds the four columns. Importer version 6 stores them on every issue it reads. Work imported earlier gets them from a one-time fill that an operator starts with `python -m mira.registry.linear import --apply --fill-work-fields`. The fill reads only those fields, writes them only where the stored record is at the same Linear version, resumes from its saved page after an interruption, never repeats a completed pass, and makes no AI calls. It never runs on its own.
- **Linear documents import as linked records, and every ticket relation imports.** Each Linear document becomes a `document` record with its content, timestamps and parents (issue, project id and name, initiative, team, parent document), linked to its issue; the ticket's work context lists it. An issue's relations past the first 50 are paged before the issue is written, and a failed page writes no truncated set. Two reconciliation sweeps run inside the existing `import` command every 6 hours, resume across runs, and stay within 500 writes and 5 minutes per run: one stores documents the walk missed and retires a document only after Linear confirms by id that it is gone, the other mirrors relation changes Linear made without updating the issue. A mass absence retires nothing. The sync stays read-only toward Linear. Migration `007` adds source timestamp and reference columns and a sweep bookkeeping table. Upgrading does not re-walk the streams; the first sweep pass is the backfill. The freshness report lists each sweep's age and marks one stale 24 hours after its last completed pass.
- **The automatic review reads the author's self-review.** When the pull request description has an `Author self-review` section whose recorded head is the commit under review, that section is included in the review prompt under a heading that marks it as not authoritative. A later commit uses a matching description section, or the newest already-present comment by the pull request author. Issue comments are read oldest first, through every page, and the last match is that comment. The review does not wait for the section, and it still runs when none is present. A fenced sample does not end the section. Only a body that is nothing but that section is skipped as a review; a review that quotes one still counts. An author self-review does not count as a prior Kory Source review.
- **Kory Source reports how far behind each source input is.** `python -m mira.registry.freshness report` reads the stored cursors and the newest import run per stream and prints JSON. It calls no source API, writes nothing and approves nothing. Only an approved import operator can run it. Linear issues, comments and documents are stale 45 minutes after their cursor last moved. A policy repository is stale with no completed cursor, or when a newer run has not completed after 30 minutes. An admitted session subject is stale with no cutover cursor or with an import run newer than its cutover. Slack and GitHub reviews never mark an answer stale. The same command prints dogfood gate items 1 to 6 and exits 0 when ready, 2 when an item fails, and 3 when nothing failed but the gate is not settled. `--expect-repo owner/name` lists a repository the policy omits under `not_in_corpus`.
- **`get_context` says when its sources are behind.** Every answer, by path or by work, adds `stale` and `stale_sources`. Each row names the source, stream, lag, threshold and reason, and never carries source text or a session subject's address. A failed freshness read still returns the context, with `stale` true and reason `freshness_unavailable`. A new index on `registry_import_runs (source_system, stream, started_at)` keeps that read bounded.
- **The service can review inside its own container.** The release image bundles the ACP session router, the agent CLI, the Claude and Codex ACP adapters, the Codex CLI and the Grok CLI. When a router configuration with at least one account is mounted at `/root/.config/router-acp` and `KORY_SOURCE_AUTO_REVIEW=1`, the service answers seat calls itself with `router-acp`, beside any outside seat worker. Without the mount nothing starts. It takes review calls and one history-import batch at a time, sends the same prompt and requested model a relay would, and returns the same result fields and failure states. `KORY_SOURCE_ROUTER_OVERLAY` replaces the built-in routing overlay. The image sets `ROUTER_ACP_CREDENTIAL_REFRESH=off` and `IS_SANDBOX=1`. The router and its agents get an allowlisted environment, never the service's secrets. Review passes, prompts and model selection are unchanged.
- **The first worker to claim a seat call runs it.** Workers name themselves in the `X-Kory-Source-Worker` header. A claimed call is offered to no other worker, and an answer from a worker that does not hold the claim gets `409 work_not_pending`. A claim lasts 30 seconds and each poll renews it. Later calls of a head stay with the worker that claimed its first call while that worker keeps polling. A failed call releases its head. A worker that sends no header shares the identity `legacy`. `{"claim": false}` in the poll body renews claims and takes no call. Deploy the service before a worker that sends the header.
- **Every release bundles the newest reviewer programs.** The release resolves the newest `main` commit of the router and the agent CLI, the newest published version of each agent package, and the current digest of each base image. No version of these is written in the repository. The values are image labels under `io.kory-source.dep.`, are printed by `python -m mira.auto_review.reviewer_info`, and are listed in the release notes. A release stops before the push if a bundled command does not answer `--version` or the reviewer smoke test fails, and it refuses to rebuild a version that is already published. A manual release run can pin entries with `overrides`.
- **One command refreshes the fork.** `scripts/update_dependencies.sh` merges upstream `main` with a merge commit, upgrades the Python and UI lockfiles, records the new upstream baseline, runs lint, the full suite, the UI build and the audits, and opens a draft pull request. It never rebases, force-pushes, tags or publishes.
- **A refresh instruction approves its own version.** `AGENTS.md` now says that a maintainer with publishing authority who asks for a dependency refresh and a new version has approved the one tag that refresh produces, and only if every audit passes for that exact image.
- **MySQL support.** Set `DATABASE_URL=mysql://user:password@host:3306/dbname` to keep the app database, index store, review queues and decision registry in MySQL 8.0.23 or newer (8.0 and 8.4 LTS are tested in CI). Tables use `utf8mb4_0900_bin`, so comparisons stay case-sensitive as on Postgres and SQLite, and keys over text columns are hash-backed, so no new length limit applies. The published image includes the driver; a source install uses the `mysql` extra. Postgres and SQLite behavior is unchanged. MariaDB is not supported, and the one-off review-feedback repair tool stays Postgres-only.
- **Review bodies name the model that produced them.** A GitHub review ends with the family and version reported by the seat, such as `Sol 6.1` or `Grok 4.7`. Several models are listed once each. An id that does not state a family and version is shown unchanged, and a review with no reported model has no footer. The requested model is not used.
- **Secondary reviewer, off by default.** When `KORY_SOURCE_AUTO_REVIEW=1`, every pull request delivered for a repository the GitHub App is installed on is reviewed once as a `COMMENT` on that frozen commit. The review body and each comment are labeled `Kory Source (secondary reviewer)` plus the head sha. The path never requests changes, never adds a required check, and never edits branch protection. While the flag is on, the unlabeled reviewer does not run. A pause skips that delivery. Pause and rollback are an admin setting and a process stop. The seat worker is started only at enablement, on the workstation that holds the logged-in router account pool. Name that host at runtime with `KORY_SOURCE_WORKER_HOST`; leave it unset for generic wording. With the flag unset, webhook reviews stay on today's path. The review request is unpinned (`auto`). The router selects the seat.
- **Release images omit build attestations.** The Release workflow builds with provenance and SBOM disabled. It still audits every candidate layer before pushing that image.

### Fixed

- **A conflict judgment that waited in the seat queue still gets its full
  turn.** A standalone seat call, such as a conflict judgment, must still be
  claimed within its timeout of being queued. The claiming worker now has its
  full timeout from the claim to answer. Before, time spent queued counted
  against the answer, so a worker answering about 65 s after the call was
  queued was refused with 409. A takeover after the first window keeps the
  deadline it has, so no call outlives twice its timeout. Answers that are
  late, come from a replaced or different worker, or repeat an answer are
  still refused.
- **The conflict recheck finishes a record before it yields.** The background
  recheck checks for decision writes and searches only before it starts each
  record. A record it started is judged against all its candidates and saved.
  Before, it stopped between candidates and threw away the verdicts it already
  had for that record.
- **Source questions leave the HTTP event loop available.** `ask_source_question`
  moves database work off the HTTP event loop. Question work runs on a pool of
  two threads with dedicated read-only connections. Excess questions return
  `insufficient_evidence` when the workers are busy. A 25 s response deadline
  also applies during a blocked query. At most 200 prior decisions are judged per
  question. Incomplete coverage is named in `limits` and keeps the overall
  verdict at `insufficient_evidence`. Import coverage is read only for
  the asked repository. Each question logs its time per stage. The remaining
  synchronous MCP writes (supersede, links, conflict resolution, work and
  evidence updates) also left the event loop.
- **A retried `put_decision` returns the stored record.** The key includes the
  authenticated writer, decision content, destination, attachments, and source
  evidence. Distinct decisions can cite the same quote. A readable retry returns
  `existing: true` and the stored check status (migration 021).
- **A blocked event loop is logged.** A probe warns with the delay and the MCP
  tools in flight whenever the loop answers more than 1 s late.
- **Decision search can find current text while postings catch up.** Ranked
  search ignores older postings and reads current text for scoped decisions
  whose index entry is stale or missing.

- **A request refused at sign-in keeps its route name in the timing line
  (HAI-15684).** Newer FastAPI wraps each included router in a route with no
  path of its own, so a request answered before routing, such as a 401 from
  sign-in, logged `route` as `unmatched`. The timing middleware now looks
  inside such a route for the real one. A path no route matches is still
  `unmatched`. The lockfile moves to FastAPI 0.168.1 and Starlette 1.10.0, the
  versions the image already installs, so the tests run what production runs.

- **A decision write never waits on the conflict judge (HAI-15659).** Worker
  judgments take 11 s at the median and up to 25 s, but a write cut each one off
  at 8 s, so only about 7% reached a verdict and writes took up to 20 s. A write
  now returns within 2 s. It does not call a seat judge at all: it saves
  `conflict_check: pending` with reason `queued` and wakes the background
  recheck, which judges the record within seconds and records any conflict on
  the decision. An in-process judge gets 1.5 s, and what it cannot finish is
  queued the same way. The recheck takes queued records first and waits up to
  45 s per judgment. A worker answer that arrives after the recheck stopped
  waiting is kept instead of refused with `409`, and the next pass reuses it.
  Read the decision again, or check the new `pending_checks` list in
  `session_conflicts`, to see the verdict. Its new `unfinished_checks` list
  names records whose judging gave up, so an empty conflict list is never
  mistaken for a clean check. A write is queued only when the recheck can reach
  a model, and the recheck also takes a write whose own save failed.

- **Decision searches and reads by id answer within their budget (HAI-15663).**
  A word search now reads a word index (`registry_search_words`, migration 020)
  instead of scanning every decision's text. On a 40,000-decision synthetic
  corpus a 14-word search went from 5.0 seconds (timed out) to 0.7. Reads by
  id (`get_live_decisions` with `ids`) and searches now use their own pooled
  read connections and threads. They no longer wait behind writes, imports,
  split passes or agent-network calls on the shared registry connection, and
  they no longer take the heavy-call slots that questions use. Reads by id
  have a three-second budget. The registry jobs backfill the index in short
  batches after deploy; until it first completes, searches scan as before.
  Results and their order are unchanged.

- **The writer of a record still cannot answer its conflict (HAI-15674).** An
  agent's record stores no author, so `resolve_conflict` now also refuses the
  token subject that wrote the record, read from its `registry_write`
  revision. The import-named session owner may still answer. An agent's
  author and decider are cleared after its caller fields are copied.
- **A conflict check that left out a person's matching records says so
  (HAI-15674).** Live explicit_human records past the candidate cap that
  share words with the new decision now count as left out, so the check is
  saved `partial` with reason `candidate_limit`, not `done`.
- **The conflict check no longer reads every person's record text
  (HAI-15674).** Word overlap is ranked from the decision word index that
  searches read (`registry_search_words`, migration 020), which returns ids and
  counts only. Full rows are read for the winners alone, all in one read
  snapshot, and the check never writes. A person's record the caller may read
  that the index has not reached at its current version (copied by the table
  split or written by an older release) never ranks on its old words and counts
  once as left out, so the check is saved `partial` until the registry jobs
  index it. Ranking is one statement however long the decision is. An
  identifier such as `get_acl` is looked up by all of its parts. A run of more
  than 48 letters and digits with no underscore, such as a digest, is not in
  the index and cannot match. On a synthetic Postgres database with 250,000
  records, 50,000 of them people's, the lookup takes about 0.35 s at p50 and
  0.39 s at p95, down from 1.7 s and 1.9 s.
- **Decisions follow only their own repository's pull request, dated by the
  merge.** A merge in one repository no longer moves a decision on the same
  ticket in another repository, so a CI key scoped to one repository cannot
  change decisions elsewhere. The merge time used to tell which decisions a
  merge built is now the source's (GitHub's `merged_at`, or the new optional
  `merged_at` on `POST /api/registry/observe-merge` and `--merged-at` on
  `mira registry observe-merge`), not when the event arrived: a decision
  recorded between a merge and its late webhook stays as it is. A report
  without `merged_at`, or a merge recorded before this, still moves its own
  matched claims but not the ticket's other decisions (`no_merge_time`). A PR
  a decision got by following one ticket no longer counts as a second PR on
  another ticket that records it, and another ticket's merge never retargets a
  decision already tied to a different PR (`other_pull_request`). The repair
  report lists tickets without a PR and with several PRs per `repo`.

- **Decision authors read as a name, never a session id (HAI-15623).** A
  person's record from a session-history import now names the session's
  owner (the admitted subject), and an agent's own write stores no name: every
  reader shows the agent's label from its attribution rows, the same text the
  Decisions list already showed, now also in MCP `who.name`, the registry page
  and the review queue. A person record that stores no name, or only a session
  id, reads "A person (name not recorded)". The session's owner can still answer
  a conflict on their own session record from the dashboard.
  `python -m mira.registry.session_history author-names [--apply]` repairs
  stored records after `reattribute`: it changes only `author` and
  `decided_by`, only where the value is that record's own session id, and
  lists records whose owner it cannot find (`unresolved`) and values it cannot
  place (`other`) without changing them. Without `--apply` it only reports. See
  `docs/decision-history-import.md`.
- **The plain wording backfill runs one at a time and ignores proxies.** Two
  overlapping `apply` runs, with or without `--from-start`, could send the same
  rows to the model. Each `apply` run now claims a private run lock beside its
  checkpoint, through the same compare-and-set, before its first model call; a
  second run stops with `concurrent_run` and calls no model. The lock is
  renewed before each call, released when the run ends, and expires after
  15 minutes or 3× `--timeout` if a run crashes. The command's HTTP client no
  longer reads proxy, `SSL_CERT_FILE` or `.netrc` settings from the
  environment, so the access token and model calls never go through a proxy.
- **Session reattribution finds records from any export folder.** A
  transcript's source id names the folder its bundle was exported from, so
  `session_history reattribute` matched nothing when a later bundle came from
  another folder (such as a staging copy). It now finds the session's stored
  revisions under any folder of the same user, and the bundle's text must still
  reproduce them exactly. A person's record that cites one of the bundle's
  sessions but cannot be verified is listed in the new `unverified` report field
  with its reason and is left unchanged. The new `revisions_unreproduced` count
  is the number of stored revisions the bundle's text does not reproduce.

- **A gate review always lands on its head.** When GitHub rejects a
  current-head review because it cannot place an inline comment (HTTP 422),
  the reviewer posts once more on the same commit with every finding in the
  review body: path, lines, severity and full text. Comments outside the pull
  request diff move into the body before the first post. A Blocker in the body
  still counts. The head is checked before each post, and comments are never
  posted one by one. If the second post also fails, the head is skipped as
  `post_unanchored_failed`, which the next pull request event retries.

- Standalone `put_decision` conflict checks can use the automatic review seat
  workers. The worker receives public wording and the check reports why it
  stopped when a seat is unavailable, saturated, or fails to judge a candidate.

- **A closed dashboard database connection reconnects (HAI-15524).** Once
  psycopg marked the app database connection closed, opening a cursor raised
  before the statement-level retry could run, so every later request,
  including review-worker work polls, failed with HTTP 500 until a restart.
  The next request now opens a fresh connection. The read, write and
  contributor helpers that used the raw connection also reconnect now.
- **Session import no longer stores Kory Code's own prompts as the owner's words (HAI-15672).**
  A user event that opens with `[kory-code]`, after any `[router: ...]`
  headers, is agent text even when the transcript logged it `origin: human`:
  a coordinator re-brief, a plan approval or a change request. In a change
  request the owner's own words stay theirs, and `reattribute` lists them in
  `kept_human` with rule `owner_relayed`. A `[Kory Code]` restart message with a
  person's card answers, and a `[kory-code]` tag later in a person's text, stay
  the person's. `reattribute` relabels records an older import stored from
  these prompts.
- **Session import no longer stores relay prompts as a person's words (HAI-15520).**
  A prompt that opens with `[planner-handoff]`, after any `[router: ...]`
  headers, is agent text even when the transcript logged it `origin: human`,
  like a spawned session's opening brief. A new
  `python -m mira.registry.session_history reattribute --bundle DIR [--apply]`
  relabels records an older import stored as a person's from either kind of
  text. It dry-runs by default, changes only records it can verify against the
  stored transcript text and that no person has acted on, and lists every
  change with its previous values. See `docs/decision-history-import.md`.
- **Opening a decision no longer stalls on a large registry (HAI-15470).**
  Each new hand-typed record used to make the next reader rebuild the
  corpus-wide index of people's words, and every scrub copied that index. Now
  the index updates only the rows that changed, is built once at startup, and
  is rebuilt in the background. With 110,000 synthetic decisions on SQLite,
  opening a decision right after a write dropped from 6.4s to 0.26s, and a
  warm open from 0.29s to 0.10s. Updates add new counts before removing old
  ones, so a reader scrubbing mid-update still hides every private run. A
  clicked row's plain title and summary show while the full record loads. They
  are passed in by the page for the signed-in account only, carry no original
  wording, and are never reused after a different account signs in.
- **A missing plain summary is marked, not shown as one.** Decisions carry
  `plain_title_written` and `plain_summary_written`. The dashboard shows
  "Plain summary not written yet" instead of a dated placeholder, a bot's
  original wording or redaction markers. The panel's link button is now
  "Share Link". Only the typist sees an exact-wording section.

- **Agent addresses named in stored messages stay available for reconnect.** Periodic cleanup preserves ended server-issued addresses that a stored message names as either sender or recipient.
- **A failed session-history import records why.** A run that stopped on an error used to keep only "session history import interrupted". `registry_import_runs.errors` now holds the exception class and message, each wrapped cause, the transcript number, stage (load, classify or record) and source id it stopped on, with credentials redacted as on the CLI.
- **The dashboard shows the version the image was released as.** The label next to the logo, `GET /api/version`, the dashboard API's OpenAPI version and `mira --version` read `v0.10.0` on every release because they used a source literal. They now report the release tag's version: the release workflows pass it to the image build as the `KORY_SOURCE_VERSION` build argument (`scripts/build_reviewer_image.sh` forwards the variable of the same name), and the image sets it in its environment. A build without it reports the installed package's version, and a checkout without an installed package reports `0.0.0+dev`. The `version` in `pyproject.toml` no longer sets the version a release reports.
- **A catch-all router failure raised from an outage counts as an outage.** An automatic review that fails with the catch-all `kory_failed` or `router_failed` error now follows the error it was explicitly raised from (`raise ... from cause`). When that cause is a busy seat, a workstation outage or a timeout, the head is skipped as `provider_error` and a later pull request event retries it, instead of skipping it as `review_failed`. A catch-all raised `from None`, with no explicit cause, or from a deterministic error such as a model mismatch stays `review_failed`. Heads skipped before this change are not reclassified.
- **PR review progress completes when a later push drops a file.** Reviewed and skipped paths accumulated across review passes while the total was the latest diff, so a file reviewed earlier and then removed from the pull request kept the progress incomplete with nothing left to review. Automatic reviews and the legacy reviewer now keep only reviewed and skipped paths that are in the latest diff, so the progress is complete once every path in it was reviewed or skipped. Progress stored before this fix reads the same way, without a migration.
- **Automatic reviews show on the Activity and PR review pages.** Those pages read review events that only the legacy webhook reviewer wrote, so with `KORY_SOURCE_AUTO_REVIEW=1` they stayed empty. When an automatic opinion or gate review is posted, or one already on GitHub is adopted, the request that records the post now also records one review event: PR title and URL, author, comment counts by severity, categories, tokens, lines changed and duration. It also stores the posted comments and merges the reviewed and skipped paths into the PR's `review-rest` progress. A skipped or failed request records nothing. The event is written to the repository's index store, which is created if the repository was never indexed. The Activity feed and the PR detail page also list repositories that have a posted automatic review but are not registered.

- **A GitHub outage no longer leaves a pull request head without its automatic review.** When posting a secondary or gate review fails with a GitHub 5xx, 429, secondary rate limit, connection error or timeout, the head is queued again with its finished review and retried with backoff (30 seconds, doubling to 10 minutes) for two hours before it is marked `post_failed`. Before every post, Kory Source lists the pull request's reviews. A bot review that already carries this head's and role's preamble is adopted instead of being posted again, because GitHub can create a review and still answer 500. Any other 4xx is still final. A pull request event (`opened`, `synchronize`, `reopened`, `ready_for_review`) now queues a fresh request for a head whose review was skipped without posting; queued, running and posted heads stay deduplicated. The automatic review's `create_review` POST is sent once per attempt: the GitHub client used for it retries reads but never resends a POST, and the provider's own retry covers only the reads before it, so a 500 that created the review is adopted, not duplicated. An unchanged head whose posted review shows `Confidence: 5/5`, in any role, is final: `ready_for_review`, `reopened` and any other event that is not a push queue nothing for it, not even a gate review. A push to a new head is reviewed as usual, and a head with no posted 5/5 review still gets a fresh request. The request table gains `post_attempts`, `post_retry_since`, `retry_at`, `retry_result_json` and `posted_confidence`, added in place on existing databases. Reviews posted before this change have no recorded confidence and are not treated as final.

- **A MySQL connection the server closed while idle no longer fails the next query.** When MySQL ends an idle session (`wait_timeout`), the next statement outside a transaction reconnects once, applies the session settings again (`sql_mode` with `PIPES_AS_CONCAT`, UTC time zone, `READ COMMITTED`, `utf8mb4_0900_bin`, and a read-only session where one was set), and runs again. This covers the application database's direct reads and writes, which had no reconnect before. Inside a transaction, or while a lock from `pg_try_advisory_lock` is held, the error is still raised and no outer layer reconnects either; after a lost session lock the next statement may reconnect. Deadlocks and lock-wait timeouts are never retried, and no query is preceded by a liveness probe.
- **`/health` no longer opens a database connection per probe.** The probe keeps one connection of its own and reuses it, reconnecting once after an idle drop. It still answers 503 when the database is down. It does not share the application database's connection, so a long query there cannot hold up the probe.
- **Relationship overrides and custom edges are stored in the database.** With a PostgreSQL or MySQL `DATABASE_URL`, they live in the application database's new `relationship_overrides` and `custom_edges` tables, so every replica sees the same ones and `<index dir>/_relationships.db` is no longer created. On first use with the server, rows in an existing `_relationships.db` are copied in once, while both tables are empty; the copy is recorded in `settings`, so rows deleted later do not come back. The file is read only and left in place. Without a server `DATABASE_URL`, the local file is used as before.
- **A follow-up review does not treat its delta as the whole pull request.** When a review sees only the changes since the last reviewed version, the prompt says so and says that files not shown are already on the pull request and must not be judged as missing work. A sentence that says the description's work is missing from that delta is removed before it is posted. A review of the whole diff is unchanged.
- **A follow-up review also drops a wrapped completeness claim.** A claim that wraps onto a second line is now removed as one sentence when the next line goes on in lowercase or the line stops at a comma, semicolon or open parenthesis. Any other single newline, a blank line, a list item, a heading, a table row or fenced code still ends a sentence, so an unpunctuated line before a claim is kept. A claim that names "the PR says" or "the PR body" is removed too when it also says the work is not in the diff. A sentence that only names the PR is kept, and a review of the whole diff is unchanged.
- **A history import ends at its time budget instead of failing its last groups.** When 30 seconds or less remain and the call cannot switch models, classification raises the time-budget error before queueing. The import seat pads its lease by 30 seconds and would otherwise give that call a 1 second prompt. A call that may switch models still tries that attempt. A seat timeout whose prompt was already shortened below the configured timeout raises the same time-budget error. A timeout at the full configured length still fails that group, and three of those in a row still stop the batch.
- **A session record names its checkout's repository, never a word pair from its text.** The session export copies the sidecar's `repo` (an `owner/name`) into the bundle, and the importer stores it on the record and its path anchors. A session with no `repo` gets an empty repo and `org` scope. Before this, the importer took the first `word/word` in the message, such as `ALARMS/MONITORS` or `application/json`. Memory files get an empty repo.
- **A spawned session's opening brief is never a person's decision.** The export marks a session whose sidecar has `spawnedBy`. In such a session the first user event imports as automation: author kind `agent`, tier `bot_proposal`, status `proposed`. A relay-origin event already imported that way. A person's own prompt still imports as an approved human statement. A bundle with the new `repo` or `spawned` keys needs this importer; an older importer refuses it as an invalid file entry, so deploy the importer before the exporter. Records imported earlier keep their stored values until an operator repairs them.
- **A rejected model pin is retried.** A repository history group whose error contains `Pinned model was not used` stays off `checkpoint.failed`. The next batch tries those files again, including entries an older batch already stored there. Three consecutive failures of this kind still stop the batch. A content failure stays permanent.
- **A synchronous classification failure no longer reports a missing event loop.** The importer checks for a running loop, then starts the classifier. A router or worker error stays the reported cause.
- **The freshness report no longer waits on registry startup.** `python -m mira.registry.freshness report` opens the registry read-only. It takes no schema lock, runs no schema or migrations, and loads no conflict judge. It prints the same JSON. Before this, a report run could hang before it printed anything.

## [0.12.18] — 2026-11-19

### Changed

- **Automatic reviews have no concurrency cap.** The service starts every claimable queued head at once instead of at most 8, and the seat worker forwards every seat call at once instead of at most 16. `KORY_SOURCE_AUTO_REVIEW_CONCURRENCY` and `KORY_SOURCE_AUTO_REVIEW_CALL_CONCURRENCY` are no longer read. One review per pull request and role still runs at a time. Review passes, prompts and models are unchanged.
- **The seat worker polls with a JSON body.** `POST /api/auto-review/work` takes `{"exclude": [...], "import_capacity": 0|1}`, so the in-flight list has no length limit. The query form, which rejected more than 20 exclusions, now accepts any number and stays for older workers. Deploy the service before the worker.

## [0.12.17] — 2026-11-19

### Fixed

- **Import failures keep the worker's detail.** An import error answer stores the worker's detail with the error code. The run record includes the relay status and message. Review answers, classification, and retry policy stay the same.

## [0.12.16] — 2026-11-19

### Fixed

- **Transport failures no longer skip import files.** A repository history group that fails because of a router, worker, deadline or database connection error is recorded on the run and retried by the next batch. Only content failures enter `checkpoint.failed`. Resume retries transport entries an older batch recorded there, and the run keeps their error text. A batch stops after 3 consecutive transport failures.

## [0.12.15] — 2026-11-19

### Fixed

- **A dead registry socket reconnects once before a transaction starts.** Entering a Postgres transaction reconnects once when the socket is already closed, then enters again. A failure after the body starts still raises. Nested transactions stay the same. There is no connection pre-ping.

## [0.12.14] — 2026-11-19

### Fixed

- **Import work is claimed while reviews are in flight.** A poll offers an import when this worker has import capacity and no review it can take. In-flight reviews stay pending and leave the import seat open. A classification group that fails for a reason other than the time budget is recorded on the run, and later batches skip that group. A time-budget stop stays retryable. The run stays incomplete while a recorded failure remains.

## [0.12.13] — 2026-11-19

### Changed

- **Automatic reviews stay unpinned.** The review request is `auto`. A pause still skips a delivery. Each job has a role, `opinion` by default. The posted body includes `Role: opinion` or `Role: gate` under the commit. Model calls start with a stripped router skill line. The review API also accepts a local snapshot (`repo`, `base_sha`, `head_sha`, `diff`) that does not read GitHub and does not post.
- **Every head gets a gate and an opinion.** The first head gets a full opinion and a full gate. A later head reviews the delta since the previous posted head. When a posted head already exists, the extra opinion is Grok-only.
- **The second role on one head reviews the previous delta.** A posted role of the head under review is not an earlier head. The other role reviews the delta from the previous posted head. That delta stays inside the pull request's changed paths.

## [0.10.0] — 2026-10-26

### Security

- **Breaking: comment commands require repository write access by default.** GitHub, GitLab, and Forgejo now check permissions before running `review`, `review-rest`, `help`, `pause`, `resume`, `reject`, or free-form questions. Permission lookup failures deny access. To retain access for read-only users, add them to `commands.allowed_users` or a per-command `commands.<name>.allowed_users` list; `commands.blocked_users` always wins.
- **Free-form disagreements respect the reject policy.** A reply classified as disagreement resolves the thread and records rejected feedback only when its author can run `reject`; answering the reply also requires `ask` permission.
- **Malformed outbound webhook URLs are contained.** Invalid URLs are rejected during validation and cannot escape delivery error handling. HTTP redirects and other non-success delivery statuses are reported as failures.

### Added

- **Broader source and configuration file support.** Review and indexing recognize more languages, templates, build files, and configuration formats, while documentation remains excluded from indexing.
- **Configurable indexing concurrency.** `index.llm_concurrency` controls concurrent LLM summarization batches for full and incremental indexing. The default is 8, with a supported range of 1–32, so deployments can respect provider concurrency limits.

### Fixed

- **Nested GitLab namespaces work throughout the dashboard.** Repository details, setup, rules, learnings, and vulnerability routes accept nested groups, validate repository keys, and render useful breadcrumbs.
- **GitHub Enterprise uses the configured API URL.** Review and PR-description helpers now build clients against the deployment's configured GitHub endpoint.
- **Indexing fetches files omitted from tarball caches.** Conventions and package manifests fall back to individual source fetches when the cached archive does not contain them.
- **Failed initial indexing updates repository status.** Setup failures mark affected repositories as failed instead of leaving them pending indefinitely.
- **PostgreSQL contributor quality matches SQLite.** Per-author review and feedback quality is available when using the PostgreSQL index store.
- **Walkthrough parsing accepts capitalized keys.** Capitalized file and change-group keys from model output no longer cause valid walkthrough content to be lost.
- **Self-critique handles missing verdict indexes.** Positional matching is used only for a complete list of unindexed verdicts, preventing partial results from being assigned to the wrong findings.
- **JSON output instructions survive provider routing.** Chat Completions and Responses requests keep the required JSON instruction in user input, including when a proxy moves system content into separate instructions.
- **DeepSeek respects disabled reasoning.** Requests explicitly disable DeepSeek thinking when reasoning is set to `off`.
- **Codex CLI loads review schemas correctly.** Review schema imports use the shared tool-schema module.
- **Dependency polling retains distinct npm resolutions.** Multiple installed versions of the same package are preserved during vulnerability polling.
- **Weekly review metrics use ISO week years.** Reviews around New Year are grouped into the correct ISO week.
- **React and React DOM stay aligned at 19.3.0.** Matching runtime and type packages prevent the version mismatch that could leave the dashboard blank.

### Changed

- **Clearer review diagnostics.** GitHub webhook filter decisions are logged at INFO level, and LLM failures include transport timing or response-shape details without logging reasoning text.
- **Dashboard dependencies refreshed.** UI libraries and development tools have been updated, including Vite, ESLint, TypeScript tooling, and formatting utilities.

## [0.9.1] — 2026-09-23

### Added

- **Layered security review.** A dedicated security-model tier combines a focused LLM pass, optional agentic `read_file`/`grep_repo` verification, a deterministic regex-and-entropy secrets scan, and review-time OSV checks for dependencies added or upgraded by a PR.
- **OpenAI Responses API support.** OpenAI-compatible providers can set `llm.api_style: responses` to use the `/responses` protocol instead of Chat Completions, including JSON output, tool calling, reasoning, fallback models, and usage accounting.
- **Broader indexing support.** A shared file-type registry keeps review and indexing language detection consistent and adds Lua to the indexed languages.
- **Agentic tools on indexed repositories.** The main reviewer can use `read_file` and `grep_repo` even when an index already exists, allowing it to verify callers and dispatch paths beyond pre-fetched context.

### Fixed

- **Very large GitHub PRs remain reviewable.** When GitHub rejects the complete diff with HTTP 406, Mira reconstructs a unified diff from per-file patches, including valid added, removed, and renamed-file headers.
- **Walkthrough parsing tolerates malformed model output**, including leaked tool-call XML, malformed optional fields, and incomplete JSON structures.
- **Review failures update the in-progress placeholder comment** instead of leaving a PR appearing permanently stuck.
- **Repository indexes remain platform-isolated** when the same owner/repository name exists on more than one provider.
- **Incremental indexing reports the stored repository total** rather than only the number of files processed in the latest update.
- **Large repository tarballs avoid out-of-memory extraction** by discarding non-indexable and oversized files before loading their contents.
- **Contributor backfill uses PyGithub's current rate-limit API.**
- **Responses JSON mode includes the required object-output hint**, preventing compatible endpoints from rejecting walkthrough and review requests.

## [0.8.0] — 2026-07-27

### Added

- **Opt out of per-commit reviews.** `review.review_on_synchronize` (default `true`) controls whether every push to an open PR triggers a fresh review. Turn it off and Mira only reviews when a PR is opened or reopened — later commits are ignored until someone comments `@bot review`. Useful when you batch commits locally before pushing and only want the final diff reviewed, saving tokens and cutting mid-work noise. Honoured on GitHub, GitLab, and Forgejo, and toggleable from the Settings page.
- **Duplicate-dependency warnings.** A new dependency-review pass flags when a PR adds a package that overlaps in function with one the repo already has (e.g. `react-table` is present and the PR adds `@tanstack/react-table`). It runs on the indexing tier and only when the PR touches a manifest (`package.json`, `pyproject.toml`, `go.mod`, …), so most PRs make no extra LLM call; it compares the added deps against the repo's existing package names from the index (falling back to the manifest diff on an unindexed repo), tags findings `category=dependency`, and merges them into the normal review so they go through the same noise filter and self-critique. Lockfiles are excluded (transitive churn is noise). Gated by `review.dependency_overlap` (default on), admin-toggleable in Settings.
- **Configurable LLM retry and timeout.** Four new `llm` keys — `max_retries` (3), `request_timeout` (120s), `retry_min_wait` (2s), `retry_max_wait` (30s) — read at runtime instead of being baked in at import time. Raise them for flex-tier models or proxied endpoints that stall under load. Documented in `.mira.yaml.example`.
- **Concurrent-review de-duplication.** An in-memory review tracker records which PRs are mid-review, so a burst of webhook events (a rapid push + comment, a redelivery) no longer starts overlapping reviews of the same PR — the second attempt is skipped atomically. Review status (`reviewing` / `completed` / `failed`) is wired through the GitHub, GitLab, and Forgejo dispatchers so the dashboard reflects in-flight work.

### Changed

- **LLM retries only fire on transient failures.** The retry predicate is narrowed to timeouts, network errors, and 5xx/429 responses; a 4xx client error now raises `NonRetriableLLMError` and returns immediately instead of burning the full retry budget on a request that can't succeed.

### Security

- **Webhook SSRF via DNS names is closed.** Outbound webhook URLs were only screened for raw private/loopback/metadata *IP literals* — a hostname resolving into one of those ranges slipped through. Delivery now resolves the host and rejects it if any resolved address is private, loopback, link-local, reserved, multicast, or unspecified. Named internal services no longer pass implicitly; allow specific ones with `MIRA_WEBHOOK_ALLOWED_HOSTS` (comma-separated). Unresolvable hosts are treated as unsafe. Still best-effort — a narrow DNS-rebinding window remains for an admin who also controls a fast-flipping record.
- **No default admin password.** The dashboard no longer ships an `admin` / `admin` account. With `ADMIN_PASSWORD` unset, first start generates a random password and writes it to `<MIRA_INDEX_DIR>/initial_admin_password` (mode `0600`) rather than to logs; if an admin already exists with a well-known default (`admin` / `changeme`), Mira logs a warning to change it. Password storage moves from static-salt SHA-256 to PBKDF2-HMAC-SHA256 (600k iterations, per-user salt, constant-time compare); existing hashes are upgraded on the next successful login.
- **Several dashboard endpoints were missing auth.** The GitLab/Forgejo sync and repo-register endpoints, model-settings update, uninstall keep/delete, and setup-complete all accepted unauthenticated requests; they now require an admin session.
- **Public-path auth bypass narrowed.** The auth middleware treated the entire `/api/repos/` prefix and *any* path ending in `.svg` as public (for GitHub badge embedding), exposing more than intended. It now matches only the blast-radius badge (`/api/repos/{owner}/{repo}/blast-radius.svg`) exactly.
- **Session cookie is marked `Secure` over HTTPS.** The login cookie now sets `Secure` when the request is served over HTTPS (directly or via a trusted `X-Forwarded-Proto`), so it isn't sent over plaintext.
- **SPA fallback path traversal is closed.** The catch-all static handler resolved `../` sequences before checking the file, so a crafted path could escape the UI dist directory and serve arbitrary files. Resolved paths are now confined to the dist root.

## [0.7.0] — 2026-07-24

### Added

- **Forgejo support — a third first-class git host.** Mira now auto-reviews pull requests on Forgejo (including Codeberg, the default endpoint) with the same pipeline as GitHub and GitLab: inline review comments, walkthroughs, `@mention` commands (`review`, `pause`/`resume`, inline `reject`, free-form questions), push-triggered incremental indexing, and automatic repo discovery at startup. Authentication is an access token — set `MIRA_FORGEJO_TOKEN` + `MIRA_FORGEJO_WEBHOOK_SECRET` and point a webhook at `/forgejo/webhook`; self-hosted instances set `MIRA_FORGEJO_API_URL`. GitHub and GitLab credentials are optional when Forgejo is configured — set any platform, or any combination. See the [Forgejo setup guide](https://docs.miracode.ai/forgejo).
- **Cross-PR overlap detection.** While reviewing a PR, Mira compares it against the repo's other open PRs and flags the ones stepping on it in the walkthrough — same files (**merge-conflict risk**) or same goal (**duplicate effort**). A cheap deterministic pre-filter (shared files/symbols + title similarity, backed by a per-repo fingerprint cache) runs first, so only genuinely-overlapping candidates cost a single batched LLM call; stacked branches and drafts are excluded, and any failure degrades to "no findings" without blocking the review. Tune or disable under `review.overlap` (`enabled`, `max_candidates`, `confidence_floor`, `title_similarity_threshold`).
- **PR author allow / deny lists.** `filter.allowed_authors` restricts auto-review to the named authors (empty = review all, the default) and `filter.blocked_authors` always wins over it — handy for muting bots. Matching strips a trailing `[bot]`, so `dependabot` matches `dependabot[bot]`. The dispatcher applies the lists to PR events, `@mention` commands, and push-triggered indexing; an explicit `@miracodeai review` still works on a filtered author's PR.
- **Review dashboard** — a new admin-only **Review** page focused on keeping a human in the loop on PR reviews: **stale / waiting PRs** (how long open, how long idle, who they're waiting on), a **reviewer-responsiveness leaderboard** that surfaces the bottleneck (pending review queue + median time to respond once requested), **throughput trends** (median time-to-first-review and time-to-merge, this week vs last), an **approved-&-merged** count, **rubber-stamp detection** (approvals with no substantive review — empty/"LGTM" body and no real inline comments — surfaced org-wide and per reviewer), and an **open-PR status board** (approved / changes-requested / awaiting). Review timing is captured live from webhooks (`pull_request_review`, review-requested) and seeded by a light GitHub backfill of open PRs + existing reviews on repo add / admin **Refresh** / the `mira backfill-contributors` CLI.
- **Contribution analytics (secondary)** — each contributor's detail page also shows authoring stats (commits, PRs opened/merged, lines), a GitHub-style year-long contribution heatmap, and Mira's differentiated **review-quality** signal (blockers/warnings their PRs triggered + the accept rate of Mira's feedback). Contributors are keyed provider-agnostically `(provider, login)` so non-GitHub providers can be added later.
- **Threaded PR activity timeline.** Mira now stores each review's comments and the human replies to them, and the dashboard's Activity detail renders the exchange as threaded conversations grouped under each review pass — replies nested under the exact Mira comment they answer, severity dots aligned to file lines, newest first.
- A reusable **DataTable** component (column defs, header sorting, standalone pagination, loading/empty states) plus an inline 5-bar **gauge**, both used across the review pages.

### Fixed

- **Review comments always anchor to the PR's own diff.** Two related round-2 bugs: a merge commit's incremental diff dragged in everything the base branch had merged (so Mira reviewed — and spent tokens on — code that wasn't the PR's), and findings on such mainline code produced inline comments GitHub rejects (422: line not in the PR diff), leaving orphaned 🔴 rows in the review's Key Issues table with no inline comment attached. Incremental diffs are now restricted to the PR's own files, unanchorable comments are dropped before posting, and the Key Issues table is re-synced to what actually posts.
- **Postgres writes for review comments and PR replies survive stale connections** — two write paths missed by 0.6.0's reconnecting-cursor fix now route through it instead of crashing on an idle-dropped connection.
- **Long learned-rule text truncates with an ellipsis** in the dashboard's pending-learnings card instead of overflowing the table.

## [0.6.0] — 2026-07-10

### Added

- **GitLab support — full parity with GitHub.** Mira now auto-reviews merge requests via webhooks, posts inline review comments anchored to diff positions (with a plain-note fallback when GitLab rejects a position), and answers `@mention` commands on MRs: `review`, `review-rest`, `pause`/`resume`, inline `reject`, free-form questions, and merge-time learning. Round 2+ incremental re-review, thread auto-resolution once a finding is fixed, JIT cross-file context, file-history context, codebase indexing, incremental push indexing, and vulnerability/package search all work the same as on GitHub. Authentication is a group or project access token — set `MIRA_GITLAB_TOKEN` + `MIRA_GITLAB_WEBHOOK_SECRET` and point a project webhook at `/gitlab/webhook`; self-managed instances set `MIRA_GITLAB_API_URL`. GitHub App credentials are now optional when GitLab is configured (set either, or both). See the [GitLab setup guide](https://docs.miracode.ai/gitlab).
- **Dynamic platform layer.** Adding a git host is now data, not code: a `platforms.json` registry (mirroring `providers.json` for LLMs) carries each platform's API URL, webhook route, signature scheme, and terminology, overridable at runtime via `MIRA_PLATFORMS_JSON_PATH`. The repo data model extends to `(platform, owner, repo)`, so same-named repos coexist across hosts; existing GitHub rows migrate automatically with `platform = github`.
- **Mira answers to both its handles.** On either platform, a mention of the configured `MIRA_BOT_NAME` *or* the bot's real account username (GitHub App slug / GitLab token user) triggers a command — whichever a teammate types.

### Changed

- **Review comment headers use one severity marker instead of two emojis.** The category line is now plain bold text (`**Security issue**`) above the severity badge, rather than a second leading emoji. Cleaner, still scannable, and it renders correctly on both GitHub and GitLab (GitLab needed a Markdown hard break where GitHub tolerated a bare newline).

### Fixed

- **Malformed LLM JSON is recovered instead of dropped.** Responses that leak Anthropic tool-call XML (`</parameter></invoke>`) or arrive with an unbalanced brace are now repaired before parsing, so a chunk's comments are no longer lost when a model's output strays from clean JSON. Affects both the main and security passes.
- **Stale PostgreSQL connections after idle** — `AppDatabase` and `pg_store` keep
  long-lived psycopg handles that can go dead behind poolers or `idle_session_timeout`.
  A new `mira.db.postgres` module adds `ReconnectingCursor`, which retries once on
  `OperationalError` for `execute` and `executemany` (covering dashboard API routes,
  indexing, and the vulnerability poller) without adding per-query liveness probes.
- **`/health` reflects Postgres availability** — when `DATABASE_URL` is Postgres,
  the endpoint runs a one-shot `SELECT 1` on a dedicated connection that is always
  closed afterward, and returns HTTP 503 if the database is unreachable.
- **Creating or editing a learning requires authentication** — the learned-rule
  create and update endpoints now return 401 for unauthenticated requests instead
  of proceeding with an anonymous author.
- **Dashboard setup and repo sync respect a repo's platform** — completing setup
  writes index mode and status to the correct `(platform, owner, repo)` row (GitLab
  repos could previously not be opted out of initial indexing), and the GitHub repo
  sync no longer targets GitLab rows when pruning stale repos.

## [0.5.1] — 2026-07-09

### Fixed

- **One malformed walkthrough entry no longer drops the whole walkthrough** — when the LLM omits a required `path` or `label` on a single `change_groups` entry (plausible on large diffs), that entry is now skipped with a warning instead of failing the entire response, so the walkthrough comment still posts. Closes #162.
- **The walkthrough placeholder is always finalized** — when a review produces no walkthrough (all files matched exclusion rules, empty diff, size limits, or walkthrough generation failed), the "Reviewing this PR…" placeholder comment is now updated with the reason instead of staying stuck forever. Part of #162.

## [0.5.0] — 2026-07-07

### Added

- **Learnings approval queue** — auto-synthesized learnings now land as *pending* and must be approved by an admin before they influence reviews. Approve or reject from a queue-clearing side panel or straight from the dashboard's pending-learnings widget.
- **Anyone can propose a learning** — non-admin submissions are created as pending; creators can edit or delete their own pending learnings while admins manage everything. Learnings track their author and show an avatar + username.
- **Learnings page overhaul** — dedicated add/edit page (replacing the modal), sortable and paginated table (recently-updated first), repo/status/enabled filters with search, URL-driven tabs so browser Back works, and GitHub links per repo.
- **Newest frontier models in the registry** — Claude Sonnet 5, Claude Opus 4.8, Claude Fable 5, GPT-5.2, Gemini 3.1 Pro Preview, DeepSeek V4 Flash/Pro, and MiniMax M3, with pricing and ids verified against the live OpenRouter catalog.

### Changed

- **Superseded registry entries removed** — GPT-4o and GPT-4o mini, GPT-4.1 Mini, Gemini 2.5 Flash/Pro, MiniMax M2.7, and the OpenRouter Claude Opus 4.6 id (the Bedrock profile remains). Deployments still configured with these keep working — the dashboard accepts any id the configured backend serves; they just lose curated pricing metadata.
- **Recommended defaults unchanged** — Claude Sonnet 4.6 for reviews and Claude Haiku 4.5 for indexing were benchmarked on the review-quality baseline and keep the badge until a newer model measurably beats them.

### Fixed

- **Dark mode dropdown contrast** — popovers and select menus use an elevated surface color instead of blending invisibly into the card behind them.
- **Pending learnings are private** — the learned-rule detail endpoint requires authentication and returns 403 when a non-admin reads someone else's pending/rejected learning.
- The learnings panel advances to the next pending item only after the approve/reject call resolves.
- Database inserts that fail to produce a row id now raise instead of silently returning id 0 (learned rules, feedback events).
- The learned-rules API client URL-encodes the status query parameter.

## [0.4.1] — 2026-07-06

### Added

- **Activity page** — an org-wide feed of PR reviews with a filterable table and a per-PR detail timeline. (#145, #146, #147 — already in the 0.4.1 betas.)
- **Backend-aware, searchable model pickers** — the dashboard's model dropdowns are now search bars that list the configured backend's live catalog (OpenRouter's tool-capable models, your Bedrock account's inference profiles, or a generic endpoint's `/models`), cached for an hour with the bundled registry as fallback. Any free-form model id can be typed directly, matching `mira.yaml`'s flexibility, and an **Inherit from deployment config** choice clears the dashboard override so `mira.yaml` is authoritative again. The effective model and its source (`dashboard setting` vs `mira.yaml`) are logged on every review, so an override is never silent. Closes #124.
- **Current-generation models in the registry** — GPT-5 Nano/Mini, GPT-5.1 Codex/Codex Mini, GPT-4.1 Mini, Gemini 3 Flash (Preview), and Gemini 3.1 Flash Lite, with pricing verified against the live OpenRouter catalog. Closes #125.

### Changed

- **`llm.base_url` is validated at config load** — non-http(s) schemes are rejected, and plain `http://` is allowed only for local endpoints (localhost, private IPs, dotless hostnames like docker-compose services); public hosts must use `https://`. A failed API-key lookup during a model-catalog fetch is now logged instead of silently sending an unauthenticated request.

### Fixed

- **Discord webhooks work via the Slack-compatible endpoint** — a `discord.com/api/webhooks/{id}/{token}/slack` URL is now detected as Slack format instead of falling through to generic JSON (which Discord rejects). Bare Discord URLs stay generic on purpose, so the test button surfaces the mismatch instead of silently guessing. Closes #158.
- **Dependency-bump pushes refresh the vulnerability inventory** — push-triggered incremental indexing skipped manifests/lockfiles entirely (they're excluded from code indexing), so merging a lockfile-only PR left `package_manifests` stale and the Vulnerabilities page kept flagging already-fixed advisories until a full re-index. `index_diff` now routes changed/removed manifests through the same parse-and-store pass the full indexer uses and fires an immediate OSV poll. Closes #157.
- **Global rules now reach reviews on Postgres deployments** — the review engine read global rules from a throwaway SQLite `AppDatabase()` instead of the configured `DATABASE_URL` backend, so dashboard-stored rules were silently ignored, a stray `_app.db` (with a default-password admin) was created in the index dir, and a DB connection leaked on every review. It now reuses the server's configured instance. Closes #123.

## [0.4.0] — 2026-06-14

### Added

- **Provider profiles — adding an LLM provider is now data, not code.** The OpenAI-compatible client's per-provider quirks (attribution headers, whether the model id keeps its `vendor/` prefix, reasoning-effort remapping, default key env var) moved out of hardcoded `if openrouter` branches into a declarative `providers.json`, matched to the configured `base_url`. OpenRouter's quirks are now a single profile entry rather than code branches; any endpoint with no matching profile gets the portable default (bare model name, no extra headers), so most OpenAI-compatible providers work with nothing but `base_url` + `api_key_env`. Extend or override the bundled list at runtime by pointing `MIRA_PROVIDERS_JSON_PATH` at your own file — same idiom as `MIRA_MODELS_JSON_PATH` for models. No behaviour change for existing configs.
- **`exclude_files` apply to indexing** — `filter.exclude_patterns` now governs the index as well as review, so committed vendor dirs, generated SDKs, and test data can be kept out of indexing without burning tokens on them. The same globs that exclude a file from review exclude it from indexing; the dashboard's per-repo file count reflects the exclusions too. Closes #97.
- **Indexing file-size limit** — new `index.max_file_size` (bytes, default 1 MB) skips any file above the limit before it reaches the summarizer. Lower it to keep indexing cheap on large codebases with big fixtures or generated files; `0` disables the limit. Replaces the previous hard-coded 1 MB tarball cap and now also covers the per-file fetch path. Closes #98.

### Fixed

- **Indexing no longer drops a whole batch on one malformed file** — summarization responses with unescaped backslashes (e.g. DeepSeek emitting PHP namespaces like `\App\Models` or Windows paths inside JSON strings) are repaired before parsing, so a single bad string no longer fails `json.loads` and discards every file in the batch. Parsing is also lenient about raw control characters. Closes #96.
- **Indexing no longer crashes on a null symbol field** — a model emitting an explicit `"signature": null` (or null `kind` / `description`) was inserting `NULL` into a `NOT NULL` column and aborting the file. Those fields are now coerced to their defaults, and symbols with no name are skipped. Part of #96.

## [0.3.1] — 2026-06-11

### Added

- **Review thinking mode** — an extended-reasoning budget for reviews (`off` / `low` / `medium` / `high` / `max`), so a model spends more effort before commenting. Set it in `mira.yaml` (`llm.review_reasoning_effort`) or via the Review Model section on the Settings page; it applies to reviews only and defaults to off. Works on OpenRouter (DeepSeek, Claude, and OpenAI reasoning models) and on Bedrock for Claude; on a model or endpoint that doesn't support a reasoning effort it's dropped automatically so the review still runs. (`max` is DeepSeek's top level — sent as `xhigh` on OpenRouter.)
- **Runtime-adjustable model registry** — point `MIRA_MODELS_JSON_PATH` at your own `models.json` to add custom models (a cost-effective DeepSeek/MiniMax entry, a local endpoint, …) or override bundled ones, without reinstalling. Entries overlay the bundled list by id; a missing or invalid file is ignored with a warning, and a partial entry falls back to default pricing rather than crashing. Closes #83.

### Changed

- The eval suite is now hermetic for reliable release gating — the eval engine pins its filter config so ambient dashboard/DB overrides can't change what the tests see, the planted-issue catch tests retry to absorb model variance, and the noisy comment-count metric moved to the nightly benchmark.

## [0.3.0] — 2026-06-11

### Added

- **Outbound webhooks** — POST to Slack, Microsoft Teams, or a generic JSON endpoint when a review finishes, a review fails, a high-severity finding lands, or a repo finishes indexing. Configured on the admin Settings page (dedicated list + add/edit pages). Delivery is best-effort and SSRF-guarded (private/internal addresses are refused), so a slow or misconfigured endpoint can't delay or break a review.
- **User management** — self-service password change and admin password reset (as proper pages, not modals), a sidebar user dropdown with account switching, DiceBear avatars, and last-sign-in tracking shown in the users table.
- **Per-page browser tab titles** — each dashboard page now sets its own `document.title` instead of a single static title.

### Fixed

- **Thinking-mode models no longer fail reviews** — models that reject a forced `tool_choice` (e.g. deepseek thinking mode, which returns a 400) are detected and retried with `tool_choice: "auto"`, and the model is remembered so later calls skip the doomed attempt. Fixes #82.

### Changed

- **Evals gate the release build** — the LLM eval suite now runs on a release tag and the container is only built/pushed if it passes. The noisy threshold-based scorecard moved to a separate nightly `benchmark` job (and a `benchmark` pytest marker) so it's tracked without gating releases.
- The dashboard API client was split into per-domain modules (internal refactor, no behaviour change).

## [0.2.3] — 2026-06-08

### Added

- **MiniMax M2.7 support with think-block stripping** — `<think>…</think>` reasoning blocks (as emitted by MiniMax and some other models) are stripped before JSON parsing, so models that "think out loud" work for indexing and review. New `minimax/MiniMax-M2.7` registry entry.
- **Dynamic bot @mention in the dashboard** — the UI now shows the App's real handle (auto-detected from its GitHub slug, default `@miracodeai`) instead of a hardcoded `@mira-bot`. Exposed via `/api/version`.

### Fixed

- **Blast Radius no longer leaks private repos** — a public repo's review never names a dependent repo that isn't known to be public. Repo visibility is tracked in the registry, backfilled automatically on startup/sync, and unknown visibility is treated as private (safe by default).
- **No more duplicate review comments on re-review** — findings that already have an open bot thread are skipped, so each push stops re-posting the same suggestion.
- **Indexing is resilient to bad files** — a duplicate symbol name no longer crashes the whole index (`symbols` upsert is conflict-safe on both Postgres and SQLite), and a single failed file/batch is skipped instead of aborting the repo (which also stops runaway token spend after a failure).
- **Thread-resolution failures are now logged** — the real GraphQL error surfaces instead of being silently swallowed.
- **Think-block regex** now strips the full `<think>…</think>` block (it previously matched only the opening tag).
- **Sidebar navigation active state** — the active nav item is driven off `aria-current` (single source of truth), with a cleaner fill + bold treatment and a fixed header divider.

### Changed

- Dependency bumps (vite 8, tailwindcss 4.3, react-dom, eslint 10, lucide-react, @vitejs/plugin-react, @types/node, etc.).

## [0.2.2] — 2026-06-03

### Added

- **Blast Radius toggle** — new `review.blast_radius` setting (default on) with a Review-settings switch in the dashboard. Turns the walkthrough's cross-repo "Blast Radius" section on or off; when off, the relationship-store lookup is skipped entirely.
- **Loading skeletons** on the Dashboard, Repositories, and Vulnerabilities pages, so a slow data fetch no longer looks identical to an empty result.
- **Light-mode logo** — the dashboard logo now swaps with the theme across the sidebar, login, setup, and setup modal.

### Fixed

- **Learned rules now survive self-critique** — the self-critique pass was discarding review comments that enforced a team's own learned/custom rules (e.g. "we always want tests") as style nits. The critic now sees the active rules and keeps comments that enforce them.
- **Dashboard version indicator** — the version under the sidebar logo queried `/api/version` against the dev server without credentials and never rendered; now fixed.

### Changed

- Internal code-hygiene pass: trimmed redundant comments and split the review passes out of `engine.py` into `core/passes.py` and `core/threads.py`. No behaviour change.

## [0.2.1] — 2026-06-02

### Added

- **AWS Bedrock provider** — set `llm.provider: "bedrock"` to run reviews against Claude (or other models) on Amazon Bedrock via the Converse API, instead of an OpenAI-compatible endpoint. Auth uses the standard AWS credential chain (env vars, instance profile, ECS task role, SSO), with an optional `aws_profile`. Configurable `region` and `fallback_model`. See [Choosing a model](https://docs.miracode.ai/configuration/models#aws-bedrock).

### Changed

- Dependency bumps (recharts, lucide-react, prettier, typescript-eslint, eslint-plugin-react-hooks, shadcn, docker/metadata-action) and README updates.

## [0.2.0] — 2026-05-14

### Added

- **Custom LLM endpoints** — `llm.base_url` and `llm.api_key_env` in `.mira.yaml` let you point Mira at any OpenAI-compatible chat-completions API. Out-of-the-box examples for **vLLM**, **Ollama**, **LiteLLM proxy**, **LocalAI**, **llama.cpp server**, **Together**, **Fireworks**, **Groq**, and **Cerebras**. Defaults still target OpenRouter — existing configs keep working unchanged. Set `api_key_env: ""` for local endpoints that need no auth. OpenRouter-specific ranking headers (`HTTP-Referer`, `X-Title`) are only sent when targeting OpenRouter.
- **`@miracodeai help` command** — posts an inline command list on the PR. Aliases: `?`, `commands`. New [Commands docs page](https://docs.miracode.ai/commands) documents every verb (`review`, `review-rest`, `pause`, `resume`, `help`, free-form Q&A on PRs; `reject`/`dismiss`/`resolve`/`ignore` on review threads; `ignore` in PR body).
- **Benchmark section in README** — Mira's speed/quality position on the [public Code Review Bench](https://codereview.withmartian.com/?mode=offline), with a Pareto-frontier scatter plot and per-language F1 bars. Chart generator at `scripts/render_benchmark_charts.py` (one-off `uv run --with matplotlib`; no new runtime dependency).
- **`docs.miracode.ai` badge** in the README, next to the Discord badge.

## [0.1.1] — 2026-05-11

### Added

- **Layered config: `mira serve --config /path/to/mira.yaml`** — deployment-wide YAML defaults loaded once at startup. Per-repo `.mira.yaml` deep-merges over it; admin UI overrides layer between the two. Replaces the env-var grab-bag for non-secret settings; secrets stay in env. (`MIRA_CONFIG` env var also accepted.)
- **Admin Settings → Review behaviour overrides** — DB-backed runtime overrides for `filter` and `review` knobs (confidence threshold, max comments, walkthrough, self-critique, security pass, max concurrent chunks). Editable from the dashboard with field-level validation, inline error messages, bounded inputs, and "Overrides `mira.yaml`" badges.
- **`/api/admin/settings`** GET/PUT (admin-only) and **`/api/version`** endpoints.
- **Version chip under the dashboard logo** — shows the running Mira version at a glance.
- **Auto-detected bot `@mention`** — `mira serve` reads the GitHub App's slug from `GET /app` at startup; `MIRA_BOT_NAME` is now optional and only needed for overrides or when the lookup fails.
- **LiteLLM-style Docker invocation** — `ENTRYPOINT ["mira", "serve"]` so `docker run … image --config /app/mira.yaml` passes through cleanly.
- **TLS termination examples** in the docs — Caddy, nginx + Let's Encrypt, Cloudflare Tunnel.
- **Vulnerabilities page collapses repeats by package** — multiple advisories against the same `(repo, package, version)` collapse to one row with the highest required upgrade target in a new "Upgrade to" column and an advisory-count chip. Click to expand for the individual GHSAs.
- **Changelog button next to the docs logo** — History-icon chip linking to the changelog page.

### Changed

- **`@miracodeai` is the canonical bot mention** — docs/README updated everywhere from the old `@mira-bot` placeholder.
- **Walkthrough nudge no longer fires on indexed repos** — split `_index_was_empty` (whole-repo signal) from `_jit_needed` (per-PR signal). PRs that touch only files the indexer skips (e.g. `README.md`) no longer falsely tell users "this repo isn't indexed."
- **Inline review comments stopped failing with 422** — reverted forced `side: RIGHT` / `start_side: RIGHT` on review-comment payloads; let GitHub auto-infer side from the diff.
- **Mermaid sequence diagrams render cleanly** — removed the duplicate sanitizer in `models.to_markdown` that was re-introducing the nested-quote bug `_sanitize_mermaid` had just fixed.
- **`agentic_tools._grep_repo` capped at 15 files** (was 60) to bound the per-grep network spend.
- **Postgres `set_last_reviewed_sha`** got an explicit `commit()` mirroring the SQLite branch (defense in depth — the connection is autocommit, but explicit is safer).
- **Sidebar item count + version chip** in the dashboard reads `/api/version` so admins can confirm what's deployed.
- **`.mira.yml` → `.mira.yaml`** everywhere in docs and code paths; legacy `.mira.yml` is still read for backward-compat.
- **Dashboard "Repositories" card** subtitle reads "N repository relationships" (was "N cross-repo edges") — clearer wording, same underlying count.
- **Repo detail page stat cards** — "Symbols" replaced with "Lines of code" (sums per-file `loc`); "External Refs" renamed "External references" (the metric covers npm/pip/go packages, Docker images, Terraform modules, and outbound API endpoints, not just package calls).
- **Breadcrumb owner segment** on `/repos/{owner}/{repo}` now links to `/repos?owner={owner}`; the repos page seeds its filter from that query param.

### Fixed

- Validation errors from `/api/admin/settings` now surface as humanized, field-keyed messages (`Confidence threshold must be ≤ 1.0`) instead of raw Pydantic stacks.
- Number inputs on the Settings page handle decimal entry, backspace, and arrow-key stepping correctly.
- **Setup modal stops re-appearing after "Skip for now"** — the popup trigger now also checks `index_mode !== "none"`, so an explicit skip persists across reloads instead of nagging on every refresh.
- **`_run_initial_indexing` no longer re-indexes already-ready repos** when a later install lands — filters by `status in ("pending", "indexing")` rather than blindly walking every repo with a non-`none` index mode.

## [0.1.0] — 2026-04-29

Initial public release.

### Changed

- **Mira is fully open source.** All features — including org-wide package
  search, vulnerability scanning, global rules, and learned rules — are
  available to every self-hosted user with no purchase required.
  See [`FEATURES.md`](FEATURES.md).

### Added

- **Decision archaeology** — review prompt now includes recent commit history
  for files touched by the PR, so the LLM can explain *why* code exists
  before suggesting deletion.
- **Learned rules dashboard** at `/learned-rules` — surfaces what Mira has
  synthesized from feedback signals across the org.
- **Vulnerability scanning** via OSV.dev with hourly polling and per-repo CVE
  badges.
- **Org-wide package search** at `/packages` — answer "which repos use
  lodash@4.17.20?" for incident response.
- **Manifest parsing** for `package.json`, `requirements.txt`, `pyproject.toml`,
  `go.mod`, and `Dockerfile` — extracts declared dependency versions
  deterministically (no LLM cost).
- **Streaming walkthrough comments** — placeholder posts within ~1s, narrative
  walkthrough at ~10s, final review with stats once chunk review completes.
- **Confidence clamping** — walkthrough confidence is auto-tightened by review
  findings (a blocker forces "Do not merge" regardless of LLM's initial read).
- **Merge-time learning** — when a PR merges, Mira analyzes accept/reject
  signals and human review comments; LLM synthesizes recurring reviewer
  patterns into rules that inject into future reviews.
- **Cancel indexing** button on the repo detail page.
- **Last-indexed timestamp** in the repo header.

### Fixed

- Bot self-loops where Mira's own walkthrough mentioned the bot name and
  triggered a reply.
- `sync_repos` no longer wipes the entire DB if `list_installations()` fails
  or returns empty.
- `handle_push_index` now updates `updated_at` after incremental re-indexing
  so the "Indexed X ago" timestamp tracks reality.

[0.10.0]: https://github.com/miracodeai/mira/releases/tag/v0.10.0
[0.9.1]: https://github.com/miracodeai/mira/releases/tag/v0.9.1
[0.6.0]: https://github.com/miracodeai/mira/releases/tag/v0.6.0
[0.5.1]: https://github.com/miracodeai/mira/releases/tag/v0.5.1
[0.5.0]: https://github.com/miracodeai/mira/releases/tag/v0.5.0
[0.4.1]: https://github.com/miracodeai/mira/releases/tag/v0.4.1
[0.4.0]: https://github.com/miracodeai/mira/releases/tag/v0.4.0
[0.3.1]: https://github.com/miracodeai/mira/releases/tag/v0.3.1
[0.3.0]: https://github.com/miracodeai/mira/releases/tag/v0.3.0
[0.2.3]: https://github.com/miracodeai/mira/releases/tag/v0.2.3
[0.2.2]: https://github.com/miracodeai/mira/releases/tag/v0.2.2
[0.2.1]: https://github.com/miracodeai/mira/releases/tag/v0.2.1
[0.2.0]: https://github.com/miracodeai/mira/releases/tag/v0.2.0
[0.1.1]: https://github.com/miracodeai/mira/releases/tag/v0.1.1
[0.1.0]: https://github.com/miracodeai/mira/releases/tag/v0.1.0
