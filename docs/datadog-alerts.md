# Datadog alerts

`alerts/*.yml` defines the alerts for Kory Source. After a change to them
reaches `main`, the **Datadog alerts** workflow asks Datadog to validate every
alert, and only then creates or updates them. It never deletes one, and it only
touches alerts that carry its own tags (`managed-by:kory-source`,
`env:<environment>` and `alert:<key>`).

The files hold no address, person or project name. Those are settings.

## Turning them on

1. In Datadog, create an API key, and an application key that may read and
   write monitors. Give the application key no other scope.
2. In the GitHub repository, open **Settings → Secrets and variables →
   Actions** and add the secrets below.
3. Open **Actions → Datadog alerts → Run workflow** on `main`. The last line of
   the log counts the alerts that are in Datadog.

| Secret | Value | Needed |
| --- | --- | --- |
| `DD_API_KEY` | The API key | Yes |
| `DD_APP_KEY` | The application key | Yes |
| `ALERTS_ENV` | The value of `DD_ENV` on the server, such as `prod` | Yes |
| `ALERTS_NOTIFY` | Who is told, as Datadog handles separated by spaces | Yes |
| `ALERTS_NOTIFY_LOW` | Who is told about priority 3. Without it, `ALERTS_NOTIFY` | No |
| `ALERTS_NOTIFY_OWNER` | One more handle on every alert but `server_errors` | No |
| `ALERTS_PROJECT_ID` | The Google Cloud project that runs the server | For log and Cloud Run alerts |
| `ALERTS_GATEWAY_METRICS` | What the gateway's metric names start with, before `.call_ms` | For the `call_*` alerts |
| `ALERTS_TAGS` | More tags, separated by commas | No |
| `DD_SITE` | Your Datadog site. Without it, `datadoghq.com` | No |

Without the two keys the workflow does nothing. An alert whose own setting is
missing is left out, and the run shows a warning that names the setting.

## What the alerts read

| File | Numbers |
| --- | --- |
| `usage.yml` | The `kory_source.review.*` metrics that the server sends. See [Datadog tracing](datadog-tracing.md#review-metrics). `review_tokens_missing` also reads the count of posted reviews from the logs. |
| `reviews.yml` | Log-based counters of the [review queue lines](review-queue-metrics.md) |
| `dashboard.yml` | Log-based counters of the `route_timing` lines |
| `calls.yml` | Metrics that an MCP gateway in front of Kory Source sends |
| `service.yml` | Cloud Run's own request count |

Kory Source does not create the log-based counters or the gateway's metrics.
An alert on a number that nobody sends stays quiet.

## Changing one

Edit its entry and merge. `python scripts/sync_datadog_monitors.py --check`
reads the files without sending anything. The key names the alert in Datadog,
so a renamed key makes a new alert. The run then lists the old one, and a
person deletes it in Datadog.
