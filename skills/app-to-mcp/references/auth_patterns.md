# Auth patterns — recognizing and parameterizing auth headers

The single thing most likely to break a generated MCP — or worse, leak the user's session into a committable file — is mishandling auth headers. This document is the source of truth for what counts as auth and how to handle it.

`scripts/build_mcp.py` implements these rules automatically. Read this if you're verifying its output, or if you encounter an unusual app.

## Headers to always parameterize as env vars

These are auth-bearing in essentially every webapp:

| Header                | Typical value                              |
|-----------------------|--------------------------------------------|
| `Cookie`              | session cookies, often the whole jar       |
| `Authorization`       | `Bearer <jwt>` or `Basic <base64>`         |
| `X-CSRF-Token`        | per-session anti-CSRF nonce                |
| `X-XSRF-Token`        | same as above, different convention        |
| `X-Auth-Token`        | app-specific session token                 |
| `X-Api-Key`           | app-specific API key                       |
| `X-Session-Token`     | app-specific session token                 |
| `X-Workspace-Token`   | tenant-scoped token (Linear, Notion, etc.) |
| `X-Access-Token`      | OAuth access token                         |
| `X-Refresh-Token`     | OAuth refresh token                        |

For each, the build script generates an env var named `<APP_SLUG_UPPER>_<HEADER_NAME_NORMALIZED>` (e.g. `LINEAR_COOKIE`, `LINEAR_X_CSRF_TOKEN`) and writes the captured value into `.env.example`. The user copies `.env.example` to `.env`, and the running server pulls them from the environment.

## Heuristic catches

Some apps use headers we can't enumerate by name. Treat as auth if any of:

- The header name contains `token`, `auth`, `session`, or `key` (case-insensitive).
- The value matches a JWT shape: three base64url segments separated by `.`, total length > 40 chars.
- The value is > 100 chars and high-entropy. (Build script doesn't currently check entropy; flag manually if you see this.)

## Headers to always strip

These are set by the browser/runtime and either don't apply server-side or actively cause problems if replayed:

- HTTP/2 pseudo-headers: `:authority`, `:method`, `:path`, `:scheme`.
- Connection management: `Host`, `Connection`, `Content-Length`, `Accept-Encoding`.
- Browser fingerprint: `Sec-Fetch-*`, `Sec-Ch-Ua-*`, `Upgrade-Insecure-Requests`.
- Cache hints: `Pragma`, `Cache-Control`. (These are usually safe to keep but rarely necessary.)

## Headers to keep literal

These are app-specific but typically don't carry user identity. Keep them as captured:

- `Content-Type`, `Accept`, `Accept-Language`.
- `Origin`, `Referer`. **Some APIs reject requests with a missing or unexpected `Origin` — keep these by default, and only strip if you see they're causing problems.**
- `User-Agent`. Some APIs check for browser-shaped UAs; the captured value is a safe choice.
- App-specific feature/version headers like `X-Client-Version`, `X-App-Version`.

## CSRF rotation

Some apps (Atlassian, GitHub web, several internal tools) rotate the CSRF token on every request — meaning the captured `X-CSRF-Token` is single-use. Symptoms:

- The first call from the MCP succeeds, the second returns 403/419 with a CSRF error.
- The captured response sets a new CSRF token in a `Set-Cookie` or `X-CSRF-Token` response header.

Workarounds (all require manual edits to the generated MCP):

1. **Pre-flight refresh.** Add a small helper that hits a known "give me a fresh CSRF token" endpoint before each call, parses it from the response, and uses it. Most apps expose one — find it by inspecting the network tab on a logged-in page reload.
2. **Cookie-only auth.** If the app sets the CSRF token via a cookie (e.g. `XSRF-TOKEN`) and reads it from a header, you can read the cookie at runtime, copy it to the header, and skip the dance. The captured cookie is enough.
3. **Skip and retry.** On 403, fetch a new token and replay once. Cheap to add; avoids the pre-flight on the happy path.

If you see CSRF rotation, call it out in the README so the user knows what they're getting into.

## What a leaked-auth bug looks like

If the build script gets it wrong, you'll see one of:

- Auth header value present as a literal string in `workflows.json` (instead of `{"env": "VAR_NAME"}`).
- Workflows.json being checked into source control. (Ask the user if they're putting it in git — if yes, double-check no secrets leaked.)
- The MCP server works for the original user but mysteriously 401s for anyone else.

When you finish a build, **always** scan `workflows.json` for likely-secret patterns: long base64-ish strings, JWT-shaped values, anything that looks like a cookie. If you find one, fix it manually before showing the user.
