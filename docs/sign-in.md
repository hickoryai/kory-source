# Kory Source dashboard sign-in

Set the dashboard sign-in provider in the deployment environment. Serve the
dashboard and its API on the same origin. Health checks, MCP and webhook
authentication use their existing settings.

## Password

Set `AUTH_PROVIDER=password` or omit it. Set `ADMIN_PASSWORD` for the
initial `admin` account. If it is unset, Kory Source generates a password
and writes it to `initial_admin_password` in the index directory with
owner-only permissions. Sign in, change the password and remove that file.

## Google

Use a Google Web application client. You can use an existing login page on an
origin that the client already authorizes. If you set a login page, Kory Source
sends it two query parameters:

- `return_to`: the dashboard URL to return to.
- `nonce`: a one-time value issued by Kory Source for this sign-in.

The login page must request the Google ID token with that exact `nonce`, so the
token's `nonce` claim equals it. With Google Identity Services, pass it to
`google.accounts.id.initialize({ nonce })`; with the OAuth endpoint, pass it as
the `nonce` parameter. Then redirect to `return_to` with the ID token in a
`credential` fragment. The page must preserve the return URL query and limit
return destinations to your trusted origins. If you omit the login page, Google
Identity Services runs on the dashboard origin, which must be authorized on the
client.

| Variable | Value |
| --- | --- |
| `AUTH_PROVIDER` | `google` |
| `AUTH_GOOGLE_CLIENT_ID` | The Web application client ID |
| `AUTH_GOOGLE_LOGIN_URL` | Optional shared HTTPS sign-in page, such as `https://login.example.com/login-proxy` |
| `AUTH_GOOGLE_ALLOWED_DOMAINS` | Comma-separated Workspace domains, such as `example.com` |
| `AUTH_GOOGLE_ALLOWED_EMAILS` | Comma-separated verified addresses, such as `reviewer@example.net` |
| `AUTH_ADMIN_EMAILS` | Optional comma-separated addresses that receive dashboard admin access after passing the sign-in allowlist |

Set at least one domain or address. Domain admission requires both the Workspace
claim and the verified email domain to be allowed. An explicitly allowed email
can sign in even without a Workspace claim. Email comparisons ignore case.

Kory Source verifies the ID token and issues its own dashboard session. Each
sign-in uses a nonce that the browser tab requests from
`POST /api/auth/google/nonce`. The nonce is signed with a random key that Kory
Source creates once and keeps in its database, so issuing one stores nothing.
It expires after ten minutes and is spent by the first sign-in that presents it
with a valid Google ID token; only then is it recorded, until it expires. A
token cannot be replayed, and a token minted for another app on the same client
is refused.

The first Google sign-in binds the Google account (`sub`) to the dashboard user
whose username is the verified email, creating that user if needed. Later
sign-ins find the user by `sub`. A different Google account that presents the
same email, such as a reassigned address, is refused and does not take over the
existing user, including a password account already bound to another `sub`.

Kory Source fetches Google's signing keys in the background and refreshes them
when Google's `Cache-Control` expiry passes. A token signed by a key outside the
current set is refused without a network fetch. Admin access is recalculated each
time a Google user signs in. With an empty admin list, Google users sign in as
members.

Changing sign-in providers requires dashboard users to sign in again. If you
switch back to password, the existing password admin account is available.

## Behind a path prefix

Set `BASE_PATH=/source` to serve Kory Source under that prefix, for example
behind a reverse proxy that forwards `/source/` to it without rewriting the
path. Leave it unset to serve at the root. The session cookie is then limited
to the prefix, and the Google `return_to` URL includes it. Add the prefixed
origin to the sign-in page's trusted return destinations, and keep the
dashboard and API on the same origin. `/health` stays at the root.

## Identity-Aware Proxy

`AUTH_PROVIDER=iap` is reserved and fails closed. Kory Source does not
currently implement IAP dashboard login. Reserved settings are
`AUTH_IAP_AUDIENCE` for the IAP JWT audience and
`AUTH_IAP_ALLOWED_DOMAINS` for permitted Workspace domains.
