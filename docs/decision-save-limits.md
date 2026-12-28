# Decision saves: time limits and the timing line

A caller stops waiting for a save after a while; a gateway in front of Kory
Source commonly does after 30 seconds. A save therefore answers within about 24
seconds, and a save that answers "timed out" is never stored later.

`put_decision` and `put_work` (for a new work item) share these limits. They are
constants in `src/mira/registry/save_budget.py` and `service.py`, not settings.

| Part | Limit |
|---|---|
| Queue, connection, database locks and writes, up to the COMMIT | 15 s |
| A COMMIT, from the moment it is sent | 5 s |
| The conflict check, or reading a new work item back | 2 s |
| Building the reply | 2 s |

The limits are a safety net, not a speed target. A save that takes more than a
few seconds has a cause to find; the timing line below shows in which step.

## Answers

| Answer | Meaning |
|---|---|
| A record | It is stored. If the check failed or was slow, the background recheck finishes it. If the reply was slow, failed or over the size limit, it holds only the id and the check status. |
| `The save timed out. Nothing was saved. Retry.` | It is not stored and never will be. |
| `Could not confirm this save. Read <id> first. …` | COMMIT was sent and the database did not confirm it. Read the id before sending the decision again. A repeat with a `quote` returns the first record only if the writer, evidence, record fields and attachments are the same too. A repeat that changes one of them, or has no `quote`, can store a second. |

Just before COMMIT the worker and the waiting request compete for one switch.
Only one gets it, so a save cannot both time out and commit.

On Postgres the limits are `SET LOCAL` and end with the transaction. On MySQL and
SQLite they are set while the save holds the shared connection, and the earlier
values are put back before it lets go. A server connection whose COMMIT stalled or
failed, or whose limits cannot be taken back, is closed, and the next statement
opens a new one. This also happens when the caller has disconnected. A save that
must reconnect opens the connection, login included, within its own time limit.

## Finding what holds a lock

Each server connection is named `kory:<process>:<job>`: `application_name` on
PostgreSQL, the `program_name` connection attribute on MySQL
(`performance_schema.session_connect_attrs`). Each server write transaction also
logs one line when it opens and one when it ends, with its database session id,
job, duration and result. The lines are on by default. Set
`KORY_SOURCE_WRITE_LOG` to `off`, `0`, `false` or `no` and restart the server to
stop them. Connection names stay.

## `decision_save`: one line per `put_decision`

Each call writes one JSON object on stdout. A separate thread writes it, so a
blocked stdout never delays a reply. While 1,000 lines wait, new ones are dropped.
The line is on by default. Set `KORY_SOURCE_DECISION_SAVE_LOG` to `off`, `0`,
`false` or `no` and restart the server to stop it. The time limits stay.

```json
{"event":"decision_save","trace_id":"77","outcome":"saved","total_seconds":0.231,"queue_seconds":0.0,"connection_seconds":0.0,"db_lock_seconds":0.0,"writes_seconds":0.003,"commit_seconds":0.008,"check_seconds":0.017,"reply_seconds":0.004}
```

| Field | Meaning |
|---|---|
| `event` | Always `decision_save`. Filter on it. |
| `trace_id` | The Datadog trace, or empty when tracing is off. |
| `outcome` | `saved`, `existing` (a repeat of a stored save), `challenged` (held, see `docs/decision-challenges.md`), `timed_out`, `unconfirmed`, `refused` (invalid or not allowed) or `error`. |
| `total_seconds` | From the start of the tool call to its reply. |
| `queue_seconds` | Waiting for a save worker. |
| `connection_seconds` | Waiting for the write connection that all registry writes in this process share. On Postgres and MySQL most session renewals use their own. |
| `db_lock_seconds` | Waiting for a named lock (Postgres, MySQL) or for the write lock of the file (SQLite). |
| `writes_seconds` | Everything else before the COMMIT. A wait for a row lock counts here: the database does not report it apart. |
| `commit_seconds`, `check_seconds`, `reply_seconds` | The steps after it. |

A step the save never reached is `null`. The line never holds a decision's text,
id, repository or author.

## `mcp_call`: one line per slow or refused call

An MCP call that takes over 3 seconds, or that is refused because the server is
busy, writes one JSON object in the same way, through the same thread. The switch
above stops both lines. A slow `put_decision` writes both.

```json
{"event":"mcp_call","trace_id":"77","tool":"get_context","outcome":"ok","reply_bytes":8307,"heavy_calls":4,"total_seconds":3.412,"slot_wait_seconds":null,"thread_wait_seconds":2.91,"connection_wait_seconds":0.0,"database_seconds":0.214,"reply_seconds":0.031}
```

| Field | Meaning |
|---|---|
| `tool` | The tool's name. |
| `outcome` | `ok`, `error` (the answer is an error), or `busy` (the call, or a search inside it, was turned away). |
| `reply_bytes` | The size of the answer. `null` when a heavy call was refused before it ran. |
| `heavy_calls` | Heavy calls that held a slot when this one started, itself included. |
| `slot_wait_seconds` | Waiting for a decision search or read slot. Heavy calls never wait for a slot: they are refused at once. |
| `thread_wait_seconds` | Waiting for a worker thread, added up over every step that needs one. |
| `connection_wait_seconds` | Waiting for the shared connection, and getting a read connection. |
| `database_seconds` | Running statements. |
| `reply_seconds` | Building the answer once its data is read, without the steps above. |

A step's time leaves out the steps inside it. What is left of `total_seconds` is
other work, such as computing in Python, a model call, or a BEGIN or COMMIT. A
step the call never reached is `null`. The line never holds an argument, a record
id, a ticket or a word of the answer.
