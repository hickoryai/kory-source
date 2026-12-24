# Datadog tracing

Kory Source can send traces to Datadog APM and link each PostgreSQL statement
to Datadog Database Monitoring (DBM). It is off by default. The image carries
the tracer but no Datadog settings: every value below is supplied at run time.

## Turning it on

Set one variable in the environment of the server, the review worker and any
job you want traced:

```sh
MIRA_DATADOG_TRACING=1
```

`1`, `true`, `yes` and `on` turn it on. Anything else, or leaving it unset,
keeps it off: the tracer is never imported and nothing about the process
changes.

The tracer reads Datadog's own variables. Set the ones your deployment needs:

| Variable | Use |
| --- | --- |
| `DD_SERVICE`, `DD_ENV`, `DD_VERSION` | Name the service, environment and release on every span and in the SQL comment. |
| `DD_AGENT_HOST`, `DD_TRACE_AGENT_URL` | Where the Datadog Agent listens. |
| `DD_TRACE_SAMPLING_RULES`, `DD_TRACE_SAMPLE_RATE` | How much to keep. |
| `DD_DBM_PROPAGATION_MODE` | `full` unless you set another mode. See below. |

If the tracer cannot start, the process logs one warning and runs untraced. If
the Agent is unreachable, requests, reviews and jobs run as usual and the
traces are dropped.

## What is traced

| Where | Spans |
| --- | --- |
| HTTP requests | One `fastapi.request` span per request, named by method and route template (`GET /api/registry/work/{work_id}`). A caller's trace context (Datadog or W3C headers) is continued. |
| PostgreSQL | One `postgres.query` span per statement or batch, from psycopg 3. |
| Outbound HTTP | One span per `httpx` or `requests` call, with the method, status and host. Trace headers are not sent to other services. |
| Waiting, not querying | `mira.db.lock_wait` (the registry connection is held by another thread), `mira.db.connection_wait` (a shared connection is busy), `mira.db.reader_checkout` (tagged `mira.reused`), `mira.db.advisory_lock`, `mira.db.connect` and `mira.db.reconnect`. |
| MCP | `mira.mcp.tool` names the tool. A session renewal is tagged `mira.kind`: `renew_alone`, or `renew_locked` when it needed the shared lock. For bounded reads, `mira.mcp.admission_wait` measures time waiting for a slot. `mira.mcp.executor_wait` measures time from submission to worker start, including context reads. `mira.mcp.attribution` covers agent name lookup during presentation. `mira.mcp.serialize` measures encoding the reply for the size check. |
| Jev | `mira.jev.call` is one request to Jev, tagged `mira.kind` (`search` or `conflict`) and `mira.outcome` (`ok`, `timeout`, `busy`, `error` or `skipped`). |
| Reviews | `mira.review.run` and `mira.review_api.job`, each with a `queue_wait` span from the time the row was created and `mira.queue_wait_ms`. `mira.seat.work` for each call a seat worker takes. |
| Background work | `mira.registry.jobs` with one `mira.registry.job_stage` per stage (`mira.stage`), `mira.import.stage` inside an import, `mira.cli.command` around `index-repos`, `backfill-contributors` and each `python -m mira.registry.<module>` command, and `mira.background` for work a request starts and does not wait for. |

Work that outlives its request runs in its own trace with a span link back to
the request. The link is kept in memory, so a job claimed after a restart, or
by another process, has no link.

## Matching logs and browser timings to a trace

While tracing is on:

- the `route_timing` line gains `dd.trace_id` and `dd.span_id` after its six
  contract fields, which keep their names, order and meaning;
- every response that is timed carries its trace id in `X-Trace-Id`, so a slow
  call seen in the browser's network panel leads to its trace;
- log lines written inside a trace end with
  `[dd.trace_id=... dd.span_id=...]`.

With tracing off none of these appear.

## Database Monitoring

In `full` mode the tracer puts a comment in front of each statement with the
service, environment, version, database and the statement's trace context.
DBM uses it to link a query sample to its trace and back:

```sql
/*dddb='app',dddbs='postgres',dde='prod',ddh='db.internal',ddps='example-service',ddpv='1.2.3',traceparent='00-...-...-01'*/ SELECT ...
```

The comment contains no statement parameters. Everything else DBM needs (the
monitoring user, its grants and the Agent's database check) is configured on
the database and the Agent, not here.

**Prepared statements.** psycopg prepares a statement on the server after it
has run the same text five times. In `full` mode every statement's comment
carries a different trace id, so the text never repeats and statements are not
prepared while tracing is on. Each statement is then parsed and planned on
every run. `DD_DBM_PROPAGATION_MODE=service` keeps the comment constant, so
statements are prepared again, but a query sample no longer links to its
trace.

## Review metrics

While tracing is on, the server also sends each finished review's model use to
the Agent, over UDP (DogStatsD). The address is `DD_DOGSTATSD_URL` when set,
else the host in `DD_AGENT_HOST` or `DD_TRACE_AGENT_URL` with
`DD_DOGSTATSD_PORT` (8125). The Agent must accept metrics from other hosts
(`dogstatsd_non_local_traffic`) when it runs on another one. A lost metric never
delays a review.

| Metric | Type |
| --- | --- |
| `kory_source.review.count` | Counter of finished reviews |
| `kory_source.review.high_input` | Counter of reviews over 300,000 input tokens |
| `kory_source.review.input_tokens`, `.cached_tokens`, `.output_tokens` | Distribution |
| `kory_source.review.model_calls`, `.sent_bytes`, `.resends` | Distribution |
| `kory_source.review.lookup_bytes` | Distribution, with a `tool` tag |

The tags are `role`, `outcome`, `decisions`, `tokens` and the three `DD_` names.
[Review queue metrics](review-queue-metrics.md) explains the values.
[Datadog alerts](datadog-alerts.md) are built on them.

## What leaves the process

One filter runs over every span before export and drops anything outside a
fixed allow-list:

- request spans keep the route template, method and status. The path, query
  string, headers, client address and user agent are dropped;
- SQL spans keep the statement text with comments, including nested block
  comments, removed and string and numeric literals replaced by `?`. If the
  scanner encounters ambiguous quoting or an unsupported token, the span keeps
  only its generic query resource. Parameters are never attached, and the
  database user is dropped;
- outbound spans keep `scheme://host` only;
- an error keeps its exception type. The message and stack trace are dropped;
- spans written by Kory Source use fixed names and a fixed set of tags whose
  values must be short identifiers. Free text is dropped.

Request and response bodies, credentials, prompts and comment text are not
read by the tracer. A trace the filter cannot process is dropped, not sent.

Other Datadog products (`DD_APPSEC_ENABLED`, `DD_PROFILING_ENABLED` and so
on) are separate switches with their own data. This filter covers traces only.

## The LLM trace export

`MIRA_TRACING_MODULE=mira.tracing.otlp` is unrelated and unchanged. It exports
model calls over OTLP with its own provider. Datadog tracing keeps the
tracer's OpenTelemetry bridge off (`DD_TRACE_OTEL_ENABLED` is forced to
`false`), so the two run side by side and prompts stay in the LLM export only.
