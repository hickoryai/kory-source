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

1. Create a Google OAuth 2.0 **Web application** client in your organization's
   Google Cloud project. Configure the consent screen for the intended users.
   For a single Workspace organization, you can select an Internal audience.
2. Register the callback for each dashboard URL, such as
   `https://source.example.com/api/auth/google/callback`.
3. Set the deployment variables below. Start Google sign-in from one of the
   configured URLs.

| Variable | Value |
| --- | --- |
| `AUTH_PROVIDER` | `google` |
| `AUTH_GOOGLE_CLIENT_ID` | The Web application client ID |
| `AUTH_GOOGLE_CLIENT_SECRET` | The client secret, injected at runtime |
| `AUTH_GOOGLE_CLIENT_SECRET_SECRET_ID` | Alternative to a runtime value. Set the Secret Manager ID, such as `source-google-login`, or the resource name `projects/example-project/secrets/source-google-login`. Grant the runtime identity Secret Manager access to the secret. The app reads the latest version. A bare ID uses `GOOGLE_CLOUD_PROJECT` or the runtime metadata project. |
| `AUTH_PUBLIC_BASE_URLS` | Comma-separated origins such as `https://source.example.com,https://source-alt.example.com`. Each needs a registered callback. Use HTTPS, except for loopback development. |
| `AUTH_GOOGLE_ALLOWED_DOMAINS` | Comma-separated Google Workspace domain claims, such as `example.com`. |
| `AUTH_GOOGLE_ALLOWED_EMAILS` | Comma-separated verified addresses, such as `reviewer@example.net`. Use a domain, an address, or both. |
| `AUTH_ADMIN_EMAILS` | Optional comma-separated verified addresses that receive dashboard admin access, such as `admin@example.com`. This setting grants admin access only after the user passes the sign-in allowlist. With an empty list, all Google users sign in as members. |

An allowed domain must match Google's Workspace domain claim. An allowed
address matches the verified email case-insensitively. Google sign-in uses the
authorization-code flow with PKCE. Accounts are found by the Google subject,
with the normalized email used to create or link a local account on first
sign-in. Admin access is recalculated on each Google sign-in.

Password sign-in is disabled while Google is selected. Changing providers
requires dashboard users to sign in again. The existing password admin
account is available if the deployment switches back to password. If the
Google settings or secret are unavailable, a user cannot start sign-in.
The status endpoint exposes only the selected provider and whether sign-in
is configured.

## Identity-Aware Proxy

`AUTH_PROVIDER=iap` is reserved and fails closed. Kory Source does not
currently implement IAP dashboard login. Reserved settings are
`AUTH_IAP_AUDIENCE` for the IAP JWT audience and
`AUTH_IAP_ALLOWED_DOMAINS` for permitted Workspace domains.
