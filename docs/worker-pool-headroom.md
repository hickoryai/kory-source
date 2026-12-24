# Worker pool headroom

A workstation can tell Source how much of each coding account's plan is used.
Source shows the last report, with the owner's personal reserve, behind the gear
on the workstation's bar on the Agents page. Only the workstation's owner and
dashboard administrators can open it.

The report is optional. A workstation that sends none works as before, and its
popup says it has not reported its accounts.

## Sending a report

Add `headroom` to an ordinary `checkin` frame on the
[workstation stream](agent-network.md#workstation-stream):

```json
{
  "type": "checkin",
  "repositories": [{"key": "example/service"}],
  "capacity": {"free": 1, "total": 2},
  "headroom": {
    "version": 1,
    "read_at": 1800000000,
    "overall": {
      "session": {"percent": 33, "estimated": true},
      "week": {"percent": 61, "estimated": false}
    },
    "accounts": [
      {
        "provider": "claude",
        "id": "account-1",
        "label": "Main account",
        "plan": "Max",
        "signed_in": true,
        "models": ["example-model-1"],
        "reserve": {"session": 10, "weekly": 20},
        "windows": [
          {
            "id": "session",
            "label": "Session",
            "percent": 42,
            "window_minutes": 300,
            "resets_at": 1800003600,
            "scope": null,
            "reserve_kind": "session"
          }
        ]
      }
    ]
  }
}
```

Leave `headroom` out when there is nothing new. Source then keeps the last
report, and its age grows. A report that is present replaces the whole last one.

**Never send a token, a cookie, another secret or a raw provider response.**
Source reads only the fields below and drops every other one before it stores
the report.

All times are Unix seconds and may have a fraction. All percentages are numbers.
Text is trimmed.

### Report

| Field | Rule |
| --- | --- |
| `version` | Required. `1`. |
| `read_at` | Required. The workstation's clock when it read the numbers. |
| `overall` | Optional. `session` and `week`, each `{"percent", "estimated"?}` or `null` when the workstation has no number for it. Source shows them as sent and computes neither. `percent` is 0 to 1000. `estimated` defaults to false. |
| `accounts` | Required. At most 32. An empty list is allowed. |

### Account

| Field | Rule |
| --- | --- |
| `provider` | Required. 1 to 40 lowercase letters, digits, `_` or `-`, starting with a letter. |
| `id` | Required. 1 to 200 characters. Keep it the same between reports. `provider` and `id` together are unique in a report. |
| `label` | Optional, at most 200 characters. Defaults to `id`. |
| `plan` | Optional, at most 100 characters. |
| `signed_in` | Required. `true` or `false`. |
| `models` | Optional. The models this account serves: at most 64, each 1 to 200 characters. |
| `reserve` | Optional. The account's own reserve, `{"session"?, "weekly"?}`, each 0 to 100. A missing one is 0. |
| `windows` | Optional. At most 12. `id` and `scope` together are unique in an account. |

### Window

| Field | Rule |
| --- | --- |
| `id` | Required. 1 to 100 characters. |
| `label` | Optional, at most 200 characters. Defaults to `id`. |
| `percent` | Required. The share used, 0 to 1000. A bar is full at 100. |
| `window_minutes` | Optional. The window's length, or `null`. |
| `resets_at` | Optional. When it resets, or `null`. |
| `scope` | Optional, at most 200 characters. What the window is limited to, such as one model, or `null` for the whole account. |
| `reserve_kind` | Optional. `session` or `weekly`: which reserve applies to this window. `null` for a spend meter, which has none. |

The whole `headroom` object is at most 48 KB (49,152 bytes) as compact UTF-8
JSON, counting fields Source does not know. The largest allowed number of
accounts and windows with long text can pass that limit.

## The reply

The `checkin_result` frame has a `headroom` field only when the check-in did:

- `{"accepted": true}`: stored.
- `{"accepted": false, "error": "headroom.accounts[0].windows[0].percent must be a
  number from 0 to 1000"}`: refused. The error names the field and never repeats
  its value.

A refused report does not fail the check-in: Source still records that the
workstation is online, applies `repositories` and `capacity`, and keeps the last
good report. Fix the report before sending it again. An older Source ignores
`headroom` and sends no `headroom` in its reply.

## Personal reserve

The reserve is the share of a workstation's accounts its owner keeps for their
own work: a whole number from 0 to 100, 50 until someone sets it. The owner or an
administrator changes it in the popup, and each change is written to
`registry_workstation_audit` as `reserve_changed`.

A window's bar is hatched for the larger of the personal reserve and the
account's own reserve of that kind. The overall bars are hatched for the personal
reserve.

The reserve and the report decide which workstation gets shared work. See
[Worker pool](worker-pool.md).

### Dedicated pools

`KORY_SOURCE_DEDICATED_WORKSTATIONS` is a comma-separated list of workstation
registration IDs, empty by default. A workstation in it is a dedicated pool: it
has no personal reserve, and Source refuses to set one. Only each account's own
reserve is hatched.

## Routes

Both need a dashboard session of the owner or an administrator. Anyone else gets
`403`, and an unknown workstation gives `404`.

| Route | Purpose |
| --- | --- |
| `GET /api/registry/workstations/{id}/pool` | `{workstation_id, dedicated, reserve_percent, report, now}`. `reserve_percent` is `null` for a dedicated pool. `report` is `null` until one is accepted; otherwise it is the stored report with `received_at`, this server's clock when it arrived. |
| `PUT /api/registry/workstations/{id}/reserve` | `{"percent": 40}`. Returns the same object. `400` outside 0 to 100 or for a dedicated pool, `422` when it is not a whole number. |

`GET /api/registry/agents` adds `can_manage` and `dedicated` to each workstation.
It never contains accounts or a reserve.
