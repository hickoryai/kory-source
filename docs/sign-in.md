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

Put the dashboard behind Google Cloud Identity-Aware Proxy (IAP) and let IAP
sign people in with their Google accounts. Kory Source shows no sign-in page
of its own.

| Variable | Value |
| --- | --- |
| `AUTH_PROVIDER` | `iap` |
| `AUTH_IAP_AUDIENCE` | The IAP JWT audience, such as `/projects/123456789/global/backendServices/987654321` |
| `AUTH_ADMIN_EMAILS` | Optional comma-separated addresses that receive dashboard admin access |
| `AUTH_IAP_EXTRA_AUDIENCES` | Optional comma-separated further audiences to accept (see below) |
| `AUTH_IAP_EXTRA_AUDIENCE_DOMAINS` | Comma-separated Workspace domains whose people a further audience admits. Required with `AUTH_IAP_EXTRA_AUDIENCES` |

IAP's access policy decides who reaches the dashboard. Grant access there, to
Google accounts or groups. With
[extra audiences](#accepting-assertions-from-another-iap-resource), each listed
resource's policy also admits people, limited to the people of
`AUTH_IAP_EXTRA_AUDIENCE_DOMAINS`. `AUTH_IAP_ALLOWED_DOMAINS` is not supported: if it
is set, sign-in is unavailable, so that nobody relies on a second gate that
restricts nothing.

The audience comes from the IAP-protected resource. For a backend service it
is `/projects/PROJECT_NUMBER/global/backendServices/SERVICE_ID`; for App
Engine it is `/projects/PROJECT_NUMBER/apps/PROJECT_ID`. Use the value Google
Cloud shows for your resource. A missing or malformed audience makes sign-in
unavailable.

### Accepting assertions from another IAP resource

A proxy that sits behind its own IAP resource can forward the assertion it
received, so that people do not sign in twice. That assertion carries the
proxy's audience. List each such audience in `AUTH_IAP_EXTRA_AUDIENCES`,
separated by commas:

```
AUTH_IAP_EXTRA_AUDIENCES=/projects/123456789/global/backendServices/111,/projects/123456789/global/backendServices/222
```

`AUTH_IAP_AUDIENCE` is still required and still accepted. Unset or empty, only
it is accepted. One malformed entry makes sign-in unavailable. Restart Kory
Source after changing the list.

A deployment that lists audiences must also set
`AUTH_IAP_EXTRA_AUDIENCE_DOMAINS` to the Google Workspace domains of its people:

```
AUTH_IAP_EXTRA_AUDIENCE_DOMAINS=example.com,example.org
```

An assertion for a listed audience is accepted only when its `hd` (hosted domain)
claim and the domain of its email are both in this list. Domains match whole and
without case, so a subdomain needs its own entry. A service account, whose email
ends in `.gserviceaccount.com`, is always refused. With the list unset or empty,
every assertion for a listed audience is refused. One malformed entry makes
sign-in unavailable. These checks do not apply to `AUTH_IAP_AUDIENCE`.

Listing an audience has a cost. Weigh it before you add one:

- The proxy, or anyone who controls the machine it runs on, can replay a
  person's assertion to Kory Source until it expires. IAP assertions last about
  10 minutes, and Kory Source allows 30 seconds of clock difference. A replay
  can do anything that person can, including admin actions.
- For a listed audience, the access policy of that resource decides who reaches
  the dashboard, within the listed domains, not the access policy of Kory
  Source's own resource. To remove
  a person's access, remove it from every listed resource as well as from Kory
  Source's own.

The proxy must send the assertion it received, unchanged, in the
`X-Kory-Source-IAP-Assertion` header. Google Cloud load balancers and Cloud Run
can remove an `x-goog-iap-jwt-assertion` header that a client sends, so do not
rely on that header for forwarding.

Kory Source verifies the forwarded assertion in the same way, with two
differences:

- It is accepted only for an audience in `AUTH_IAP_EXTRA_AUDIENCES`, and always
  needs a person from `AUTH_IAP_EXTRA_AUDIENCE_DOMAINS`. An assertion for
  `AUTH_IAP_AUDIENCE` is refused there.
- It is read only when the request has no `x-goog-iap-jwt-assertion` value. If
  both are present, IAP's own header decides alone, even when it is invalid.

The proxy must verify the assertion itself before it forwards it, and must drop
any `X-Kory-Source-IAP-Assertion` header that its client sent.

On every dashboard API request Kory Source verifies the
`x-goog-iap-jwt-assertion` header: an ES256 signature from Google's IAP keys,
the issuer `https://cloud.google.com/iap`, an exact configured audience, the
issue and expiry times (allowing 30 seconds of clock difference), a Google
account subject and an email. Kory Source
fetches the IAP keys in the background and refreshes them when Google's
`Cache-Control` expiry passes, as it does for Google sign-in. A request without
a valid assertion is refused. Kory Source never falls back to a session cookie
or to IAP's unsigned `x-goog-authenticated-user-*` headers. A request that
reaches Kory Source directly is therefore refused unless it carries a valid,
unexpired assertion for an accepted audience, such as one a proxy forwards.

IAP also signs requests that another site makes the browser send. A request
that changes something is therefore refused with `403` unless it carries
`X-Requested-With: XMLHttpRequest`, which the dashboard always sends and
another site cannot. Scripts that write through IAP must send it too.

Only Google accounts are accepted. An IAP subject is
`accounts.google.com:` followed by the Google account ID, the same ID Google
sign-in reports. A user who signed in with Google before keeps the same
dashboard user. Otherwise accounts are bound as for Google sign-in: the first
request binds the Google account to the dashboard user whose username is the
email, creating it if needed, and a different Google account that presents the
same email is refused, even if that account already has a dashboard user of its
own. If a Google account's address changes, its dashboard user keeps both the
old and the new address, and neither passes to another Google account until an
admin deletes that dashboard user. Identities from other sources, such as Identity
Platform, are refused.

Admin access follows `AUTH_ADMIN_EMAILS` on every request. Kory Source records
an IAP user's last sign-in time at most once every ten minutes. To remove a
person's access, remove it in IAP, on Kory Source's resource and on every
resource listed in `AUTH_IAP_EXTRA_AUDIENCES`; deleting the dashboard user does
not stop a person any of them still admits from signing in again.

The dashboard asks IAP to answer an expired IAP session with `401` rather than
a redirect: it sends `X-Requested-With: XMLHttpRequest` on its requests. On
that `401` it reloads the current page once, which takes the browser through
IAP's sign-in and back. The failed request is not sent again. If requests still
fail within a minute, the dashboard stops reloading and says the sign-in could
not be confirmed. "Try again" there ends this site's IAP session, so the person
can choose another Google account. While the server cannot be reached, is still
starting or cannot say how to sign in, the page waits and asks again.

Sign out sends the browser to `/?gcp-iap-mode=CLEAR_LOGIN_COOKIE` under the
configured base path. That ends only this site's IAP session; the Google
account and other sites stay signed in, and Google shows its account picker
on the next visit. It does the same when the sign-out request
fails, for example because the IAP session has already expired or the server
does not answer.

Health checks, MCP, webhooks, review API tokens, the auto-review worker and the
workstations that poll for review work with their own association token keep
their own authentication. If IAP fronts those paths too, configure IAP so
they still reach Kory Source.

To roll back, set `AUTH_PROVIDER` to `google` or `password`. Users sign in
again, and Google users keep their dashboard users.
