# Workstation credential recovery

A trusted gateway can recover a lost workstation secret using the original
workstation ID. Before each request, the gateway authenticates the current
owner, verifies organization membership, and verifies the machine's stable
cloud identity. Source checks the signed identity against the current
workstation owner, and accepts that owner as described under
[Who may recover](#who-may-recover).

Set these values at runtime on each Source instance that accepts recovery.

| Variable | Value |
| --- | --- |
| `REGISTRY_JWT_PUBLIC_KEY` | PEM public key for the gateway's RS256 signatures |
| `REGISTRY_WORKSTATION_RECOVERY_ISSUER` | Expected `iss` string |
| `REGISTRY_WORKSTATION_RECOVERY_ORG` | Expected `org` string |
| `REGISTRY_WORKSTATION_RECOVERY_INSTANCE` | Expected `instance` string for this Source instance |

Send an HTTPS POST with a fresh `Authorization: Bearer <JWT>` for each step.
Include exactly these claims.

| Claim | Type and value |
| --- | --- |
| `aud` | String `kory-source:workstation-recovery` |
| `iss`, `org`, `instance` | Strings matching the Source configuration |
| `sub`, `owner` | Stable gateway user subject and the person's Source sign-in identity, both strings |
| `workstation_id` | Original full workstation ID, a string |
| `machine` | Stable machine identifier string in the form `gce/project/zone/instanceId`, with a decimal numeric instance ID |
| `purpose` | String `challenge` or `complete` matching the route |
| `jti` | Unique string per assertion, across both steps |
| `iat`, `exp` | Integer Unix seconds with a positive lifetime of at most 60 seconds |
| `challenge` | Exact challenge string from Source, included on completion only |

1. POST `/mcp/workstation-recovery/challenge` with JSON containing
   `workstation_id`. Source returns a `challenge` string and an integer
   `expires_at` in Unix seconds.
2. POST `/mcp/workstation-recovery/complete` with JSON containing
   `workstation_id` and `challenge`. Use the same signed identity and
   machine. Source returns the registration fields `workstation_id`, `name`,
   `owner`, `checkin_interval_seconds`, `inactive_after_seconds`,
   `stream_path`, and the new `secret`.

## Who may recover

The signed `owner` must always be the workstation's owner. Source then accepts
either of these:

- The owner has a dashboard account on this instance.
- The owner is a shared machine's own account, with no dashboard account.
  Source must already hold an agent session, live or ended, that the gateway
  signed as a [verified shared workstation](agent-network.md#verified-shared-workstations)
  with `sub` equal to the assertion's `machine` and exactly the same `owner`.
  An ordinary session that names that machine or owner does not count.

No setting is needed. A machine's account is refused until one such session has
registered, so start one agent session on the machine before its first
recovery. Source keeps an ended session for 90 days. The first recovery saves
the machine and the workstation together, and later recoveries of that pair
need no session.

A name that matches a dashboard account in another letter case is never a
machine's own account. This matters when two accounts differ only by case: a
third spelling names neither of them, and Source refuses it.

Removing a dashboard account ends this for good. Source records the name when an
administrator deletes the account, and never accepts that name, in any letter
case, as a machine's own account. That covers recovery and ticket dispatch,
even if the gateway also signed sessions for the same machine and owner. If the
name is given a dashboard account again, the first rule applies to it.

Accounts removed before this version are not recorded. Source still refuses one
that had recovered the workstation while it had an account. It cannot recognize
one that never did, so the gateway must not sign for a removed member.

## Result

Successful completion binds the verified machine to this workstation if
unbound, rotates the secret and association signing key, and revokes the old
connection and its offers. The original workstation record and its persisted
session links are retained. Reconnect with the new secret and check in again.
The new connection can reconcile starts already claimed before recovery.

Source also uses the binding to list a machine once. Sessions that a gateway
signs for the same machine and owner appear under this workstation in the
Agents directory, and can
[run the tickets it holds](ticket-dispatch.md#a-shared-machines-sessions). This needs the messaging credential's `sub` to be the same
string as the recovery assertion's `machine`. See
[Verified shared workstations](agent-network.md#verified-shared-workstations).

### Review status

A machine's own account, accepted without a dashboard account, can also call
[`get_review_status`](review-pipeline.md#see-where-a-review-stands) for the
repositories in the corpus policy. Nobody has to sign in. Source requires all of
these on each call:

- An ordinary agent token whose signed `owner` is exactly the owner of the
  recovered workstation, and still no person's name, now or before.
- A signed `gateway_proof` claim for this exact call: `v` (`1`), `jti` (32
  lowercase hex digits), `tool`, and `args_sha256`, the SHA-256 of the arguments
  as JSON with sorted keys, no spaces and unescaped UTF-8. `session` is optional.
- No `repos` claim.

The gateway must sign `owner` only for the account it authenticated. The token
names the account, not the machine, so any sign-in the gateway accepts for that
account can read review status. This grants no corpus read, session history,
review request or other tool.

Keep assertions, challenges, and secrets out of logs and URLs. Source sends
responses with `Cache-Control: no-store`. If the completion response is lost,
start again from the challenge step using fresh assertions. The successful
operation consumes its challenge and invalidates any competing challenges for
the same workstation.
