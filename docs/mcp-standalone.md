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

## Transport

Agent keys and tokens travel over HTTPS. Plain HTTP is accepted only to
`localhost` or a loopback address, as for review-API tokens. Behind a proxy that
terminates TLS, the proxy's `X-Forwarded-Proto: https` is accepted.

## Pagination and diagnostics

- Decision searches default to 20 records per page and compact work searches
  default to 200. A work search uses the same cursor contract as a decision
  search. Grouped decision searches group the records on each page.
- Explicit-ID `get_live_decisions` reads, `get_pair_comparisons`,
  `get_decision_chain`, `get_context`, `find_agent_sessions`,
  `session_conflicts`, and `conflict_prompt_counts` also return `has_more` and
  `next_cursor`. Context keeps its named collections, and conflict reads retain
  their overall unresolved flag or totals on every page.
- Send `next_cursor` as `cursor` with the same arguments and collect each page
  until `next_cursor` is null. Ungrouped search and collection pages can end
  early when the serialized reply approaches the 1 MB page target. The
  cursor resumes at the first record left out. Larger individual records are
  returned whole on their own page. If the result set changes during a walk,
  restart the walk without a cursor.
- Each tool call logs its duration, answer size and memory. A call that raises
  the process's peak memory by 16 MiB or more logs a warning that names the
  tools running beside it.

Tokens from the endpoint last 15 minutes.
