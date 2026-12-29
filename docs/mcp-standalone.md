# Using `/mcp` without a gateway

Kory Source serves its decision registry to coding agents over MCP at `/mcp`.
Every call carries a registry JWT `{kind, sub, model, exp}`. Usually a gateway
signs those tokens. This page covers a deployment that has no gateway. There
are two ways to get a token:

- **An agent API key** that the agent exchanges for a 15-minute token at
  `POST /api/registry/token`. Use this for agents that run unattended.
- **`mira registry mint-token`**, run by an operator who holds the signing key.
  Use this for local tools and one-off access.

Access to imported history (the corpus) still comes only from the corpus
policy. The server checks the token's `sub` against the policy's readers in the
`registry-jwt` namespace. A token's `kind` and `model` grant nothing by
themselves.

## Signing key

Set `REGISTRY_JWT_SECRET` to a long random value, for example
`openssl rand -base64 48`. Kory Source verifies HS256 tokens with it, and the
token endpoint signs with it. A deployment that sets only
`REGISTRY_JWT_PUBLIC_KEY` can still verify RS256 tokens from a gateway, but the
token endpoint answers `503` because it has nothing to sign with.

## Agent API keys

1. Generate a key and its SHA-256 digest:

   ```bash
   KEY="$(openssl rand -hex 32)"
   printf '%s' "$KEY" | sha256sum | cut -d' ' -f1
   ```

   Give the raw key to the agent's host. Kory Source stores only the digest.
   Use 32 random bytes or more for each key.

2. List the digests in a JSON file and set `REGISTRY_AGENT_API_KEYS_FILE` to
   its path:

   ```json
   [
     {
       "sha256": "<hex digest>",
       "sub": "example-build-agent",
       "kind": "agent",
       "repos": ["example/repository", "example/*"],
       "owner": "person@example.com",
       "client": "Example CLI"
     }
   ]
   ```

   - `kind` must be `agent`. Any other entry is skipped and logged. This file
     can never produce a human token.
   - `sub` becomes the token's `sub`. To let this agent read the corpus, list
     the same `sub` as a `registry-jwt` reader in the corpus policy.
   - `repos` becomes the token's `repos` claim. `/mcp` does not enforce it.
     `POST /api/registry/observe-merge` does: a CI job may report merges only
     for a repository in this list. See [merge reporting](merge-reporting.md).
   - `owner` and `client` are optional. `owner` names the person whose agent
     holds the key and `client` names where it runs. They become the token's
     `owner` and `client` claims. Every decision, work item and evidence record
     the agent writes stores them as its attribution, so the dashboard shows
     whose agent wrote it. Without `owner` the dashboard says "unknown owner".
   - Kory Source re-reads the file on every request, so you can add or revoke
     a key without a restart. Malformed entries are skipped and logged without
     the key.

3. The agent exchanges its key for a token:

   ```bash
   curl -fsS -X POST https://kory-source.example.com/api/registry/token \
     -H "Authorization: Bearer $KORY_SOURCE_AGENT_KEY" \
     -H "X-Kory-Agent-Model: example-model-1"
   ```

   ```json
   {"token": "<jwt>", "expiresAt": 1767225600000, "expires_in": 900}
   ```

   `expiresAt` is epoch milliseconds. The model can also go in a JSON body as
   `{"model": "..."}`; the header wins when both are present.

| Status | Meaning |
|--------|---------|
| `200` | A token `{kind: "agent", sub, model, repos, exp}` that lasts 15 minutes. |
| `400` | No model named, or the model is longer than 200 characters. |
| `401` | No API key, or a key that matches no entry. A dashboard session cannot mint a token. |
| `403` | The request came over plain HTTP to a host that is not loopback. |
| `404` | `REGISTRY_AGENT_API_KEYS_FILE` is not set. |
| `503` | `REGISTRY_JWT_SECRET` is not set. |

The token is always `kind: agent`; a `kind` in the request is ignored. An
agent API key opens only this route. Every other `/api/*` route refuses it.
The minted token opens `/mcp` and `POST /api/registry/observe-merge`.

## Minting a token by hand

```bash
export REGISTRY_JWT_SECRET=...   # the deployment's secret
mira registry mint-token --kind agent --sub example-local-agent \
  --model example-model-1 --ttl 8h
```

- Only the token goes to stdout.
- `--secret-env NAME` reads the HS256 secret from another environment
  variable. The secret is never taken from the command line.
- `--private-key-file key.pem` signs RS256 instead, for a deployment that
  verifies with `REGISTRY_JWT_PUBLIC_KEY`. It cannot be combined with
  `--secret-env`.
- `--ttl` takes `s`, `m`, `h` or `d` (default `24h`).
- `--owner <person>` and `--client <name>` add the optional `owner` and
  `client` claims: whose agent this is and where it runs. A gateway that signs
  its own tokens can set the same claims, plus `session` for the agent's
  session id.
- `--kind human --sub <id>` mints a person's token. Only people may answer a
  conflict (`resolve_conflict`), so keep human tokens short-lived and treat them
  like a password.

## Client setup

Each example reads the raw agent key from `KORY_SOURCE_AGENT_KEY` and fetches a
fresh token when it connects. Replace `kory-source.example.com` and the model.

### Claude Code

`.mcp.json`. `headersHelper` runs in a shell on each connection and must print
a JSON object of headers. Claude Code runs it again after a `401`.

```json
{
  "mcpServers": {
    "kory-source": {
      "type": "http",
      "url": "https://kory-source.example.com/mcp",
      "headersHelper": "curl -fsS -X POST https://kory-source.example.com/api/registry/token -H \"Authorization: Bearer $KORY_SOURCE_AGENT_KEY\" -H 'X-Kory-Agent-Model: example-model-1' | jq -c '{Authorization: (\"Bearer \" + .token)}'"
    }
  }
}
```

With a token from `mint-token` instead, use a static header:

```json
{
  "mcpServers": {
    "kory-source": {
      "type": "http",
      "url": "https://kory-source.example.com/mcp",
      "headers": {"Authorization": "Bearer ${KORY_SOURCE_TOKEN}"}
    }
  }
}
```

### Codex

`~/.codex/config.toml`. `http_headers_helper` must print a JSON object of
headers.

```toml
[mcp_servers.kory-source]
url = "https://kory-source.example.com/mcp"
http_headers_helper = "curl -fsS -X POST https://kory-source.example.com/api/registry/token -H \"Authorization: Bearer $KORY_SOURCE_AGENT_KEY\" -H 'X-Kory-Agent-Model: example-model-1' | jq -c '{Authorization: (\"Bearer \" + .token)}'"
```

With a token from `mint-token`, set `bearer_token_env_var = "KORY_SOURCE_TOKEN"`
instead.

### The kory CLI router

`router.yaml`. The router runs the helper when it has no sign-in for the
server. The helper's JSON is `{token, expiresAt}`, which is what the endpoint
returns, so curl's output can go straight through. A failed request makes curl
exit non-zero, which the router treats as a decline.

```yaml
mcp_credential_command:
  command: /bin/sh
  args:
    - -c
    - >-
      curl -fsS -X POST https://kory-source.example.com/api/registry/token
      -H "Authorization: Bearer $KORY_SOURCE_AGENT_KEY"
      -H "X-Kory-Agent-Model: example-model-1"
  servers: [kory-source]
```

The project's `.mcp.json` names the server `kory-source` with
`"type": "http"` and the `/mcp` URL, and no headers.

## Working from the tools alone

A client needs no repository file or hook. The `initialize` answer carries the
workflow, and each tool's description opens with when to use it. Both come from
the versioned package the automatic reviewer uses
(`src/mira/registry/decision_review/`).

A `get_context` answer for a repository, or for a ticket whose work names one,
also has `guidance`:

| Field | Meaning |
|-------|---------|
| `package` | The package version, such as `v1`. |
| `repo` | The repository the guidance is for. |
| `operations` | The tools for this workflow that the caller can use here, each with when to use it. |
| `ticket_integration` | `linear` once a Linear import has run, `none` when no team is set up, or `unknown`. |
| `review_coverage` | `active` when the GitHub App is installed on the repository and reviews are not paused, `inactive` when it is being uninstalled or reviews are paused, or `unknown`. |

`unknown` also covers a caller who may not read that setup. Coverage reads the
stored installation; it does not prove that a review worker is running. Neither
field limits what a caller may do: work needs no GitHub App and no Linear. An
answer that would pass the size limit drops `guidance` first. If `guidance`
cannot be built, the answer comes back without it.

`put_work` with a `ticket` creates work, and the ticket key becomes its id.
Repeating it returns the stored work with `existing: true` and changes nothing.
Update work by `id`. If a write's outcome is unclear, read the record back.

To store a ticket just filed in Linear, call `put_work` with only `linear_issue`: the
issue object that Linear returned from the create, with the fields the tool lists. Send
`description` also when it is null.

- The work is the same as an imported one, with the same key, text and links. The next
  Linear import confirms or corrects it, and reads the decisions in its text. If the
  copy has a wrong Linear id, the import of that key replaces it all the same.
- It never changes work recorded by hand under the ticket. The
  answer is that work, with `existing: true`.
- On a ticket that is already stored, a newer version of the same issue sets only the
  priority and due date, and only those that the issue holds. `linear_values`, a list of
  `priority` and `dueDate`, narrows that further. A `dueDate` of null clears the date. The
  next import of the issue replaces both with what Linear holds. An issue that is not newer
  changes nothing.
- An issue, or new values of a stored ticket, is refused when the `updatedAt` that the caller
  gives is before the cutoff: the start of the last finished import walk, less the five
  minutes that walks overlap. A time equal to the cutoff is accepted. The import filters on
  Linear's own time. So if the caller gives a later time than Linear has, the next pass can
  skip the issue, and the copy stays until the issue changes in Linear.
- The caller must be a reader in the corpus access policy, and the ticket's team must
  be one of the policy's `linear_teams`.
- Kory Source does not call Linear for this and needs no Linear key.

A ticket key names one work item in the whole registry. If the caller may not
see that item, the call answers as if it does not exist and writes nothing.

## Transport

Agent keys and tokens travel over HTTPS. Plain HTTP is accepted only to
`localhost` or a loopback address, as for review-API tokens. Behind a proxy that
terminates TLS, the proxy's `X-Forwarded-Proto: https` is accepted.

## Limits

- Tokens from the endpoint last 15 minutes. There is no setting for this.
- The endpoint has no rate limit. Put one in front of it if you need one.
- Serialized MCP tool replies have a size limit of 1,000,000 bytes by default.
  An oversized reply becomes an error that tells the caller to narrow the query
  or page. Ungrouped decision search pages can shrink to fit, with `next_cursor`
  resuming at the first record left out. Broad work searches may require narrower
  filters. Set `MIRA_MCP_MAX_RESPONSE_BYTES` to change the limit. Ticket and
  plan checks page pending comparisons and contradictions within the limit.
- At most 4 heavy read calls run at once in each server process (searches,
  `get_context`, source questions, decision chains, session conflicts, pair
  comparisons). A heavy call that finds them all busy is refused at once with
  a "Kory Source is busy" error, and the caller retries. Writes and server
  reviews are never refused. Set `MIRA_MCP_MAX_HEAVY_CALLS` to change it.
- Each tool call logs its duration, answer size and memory. A call that raises
  the process's peak memory by 16 MiB or more logs a warning that names the
  tools running beside it.
