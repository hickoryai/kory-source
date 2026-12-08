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
origin that the client already authorizes. If you set a login page, it must take a
`return_to` URL and return the Google ID token in a `credential` fragment. It
must preserve the return URL query and limit return destinations to your trusted
origins. If you omit the login page, Google Identity Services runs on the
dashboard origin, which must be authorized on the client.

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

Kory Source verifies the ID token and issues its own dashboard session. The
verified email identifies the dashboard user. Admin access is recalculated each
time a Google user signs in. With an empty admin list, Google users sign in as
members.

Changing sign-in providers requires dashboard users to sign in again. If you
switch back to password, the existing password admin account is available.

## Identity-Aware Proxy

`AUTH_PROVIDER=iap` is reserved and fails closed. Kory Source does not
currently implement IAP dashboard login. Reserved settings are
`AUTH_IAP_AUDIENCE` for the IAP JWT audience and
`AUTH_IAP_ALLOWED_DOMAINS` for permitted Workspace domains.
