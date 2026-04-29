# Network filtering — what's noise, what's signal

When you call `mcp__Claude_in_Chrome__read_network_requests` after a workflow, the response has dozens or hundreds of entries. The user's actual workflow is buried in 1–5 of them. The job here is to pick those out.

`scripts/filter_requests.py` implements all the rules below; this doc is for cases where you need to understand why something was filtered (or unfilter it manually).

## Hard noise (always drop)

These never carry meaningful workflow state:

- **Static assets.** `.js`, `.css`, `.png`, `.jpg`, `.svg`, `.woff`, `.woff2`, `.ico`, `.map`, `.wasm`. Also paths under `/static/`, `/assets/`, `/_next/static/`, `/dist/`, `/build/`, `/fonts/`, `/images/`.
- **Documents and frames.** `resource_type == "document"` or `"stylesheet"` or `"image"` or `"media"` or `"font"` or `"script"`.
- **Telemetry.** Hosts like `segment.io`, `mixpanel.com`, `amplitude.com`, `sentry.io`, `datadoghq.com`, `logrocket.com`, `fullstory.com`, `heap.io`, `intercom.io`, `pendo.io`, `launchdarkly.com`, `cloudflareinsights.com`, `newrelic.com`, plus anything ending in `.segment.com` etc.
- **Hot reload / dev tools.** `/__webpack_hmr`, `/sockjs-node`, `/hot-update`, websocket upgrades to localhost.
- **PWA infrastructure.** `/sw.js`, `/service-worker`, `/manifest.json`, `/robots.txt`, `/favicon.ico`.

## Soft noise (rank low, don't drop)

The user might still want these:

- **Repeated GETs.** A URL fired more than twice in the capture window is probably polling (presence pings, state sync, autosave). Penalize them, but keep them — sometimes the workflow IS a poll.
- **Preflight OPTIONS.** Drop these implicitly when the corresponding request is captured.
- **Generic `/api/feature-flags`, `/api/me`, `/api/config`.** Almost always background; rank low but include.

## Strong signal (rank high)

- **Non-GET methods.** `POST`/`PUT`/`PATCH`/`DELETE` are almost always the workflow's real call. The button-click that mutates state.
- **Has a request body.** Doubly true for `POST` to a `/graphql`, `/rpc`, or `/api/...` path.
- **2xx response.** A failed request can still be the workflow (the user might be debugging an error), but successful ones rank higher.
- **API-shaped path.** Contains `/api/`, `/graphql`, `/rpc/`, `/v1/`, `/v2/`.
- **Closest in time to the workflow's "done" signal.** The thing the user clicked last is most likely the thing they wanted to capture.

## When the obvious answer is wrong

Some patterns where the highest-scored request is NOT the workflow:

- **Optimistic UI.** The button-click fires a `POST` immediately, but the actual mutation happens in a follow-up `POST` after a debounce. Look for two related calls within ~1 second.
- **GraphQL persisted queries.** Some apps use GET with a SHA hash query param. They look like polling but each is a different query. Check the query param.
- **File uploads.** A workflow that uploads a file is usually `POST` to a presigned URL (e.g. S3) followed by a `POST /api/...` registering the upload. Both matter.
- **WebSockets.** Some apps push state changes over WS rather than HTTP. If you see no plausible HTTP request, ask the user — WS-based apps are out of scope for this skill.

## When in doubt, ask the user

The candidate-confirmation step exists for a reason. If the top-scored request looks ambiguous, paste the top 3–5 to the user and ask which one is the workflow. Don't guess — a wrong guess produces a broken MCP that's hard to debug later.
