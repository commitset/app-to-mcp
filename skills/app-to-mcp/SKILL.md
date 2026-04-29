---
name: app-to-mcp
description: Build a Python MCP server for any webapp by recording its network traffic in a logged-in browser. Trigger this skill whenever the user asks to "create an MCP for [some app]", "wrap [some app] as an MCP", "turn this app into an MCP server", "record a workflow into an MCP", or describes wanting to automate a webapp without an official API by reverse-engineering its requests. Also trigger if they say they want Claude to take an action in a webapp from chat and no MCP exists for it. The skill opens Chrome, lets the user sign in and demonstrate workflows, captures the underlying API calls, and emits a runnable MCP server with one tool per workflow.
---

# Build an MCP server from browser traffic

Webapps are mostly thin shells over HTTP. When the user clicks "Send invite" in the browser, the page fires a `POST /api/invites` with auth cookies and a JSON body. Capture that request once, and you can replay it from a server forever — no browser needed at runtime. This skill turns that idea into a repeatable workflow: the user demonstrates each workflow in a logged-in browser, you capture the relevant request, and you emit a Python MCP server where each captured workflow is one tool.

## When to use

- "Create an MCP for `<app>`" / "Wrap `<app>` as an MCP server"
- "Record this workflow into an MCP"
- The user wants Claude to take actions in a webapp from chat, but no MCP exists
- The app has no public API or its API is missing endpoints the user needs

If an official MCP for the app already exists in the registry, mention that first — building from scratch only makes sense when nothing official covers the workflow.

## Mental model

Three artifacts per app live in `<workspace>/mcp-servers/<app-slug>/`:

- `session.json` — the running record of captured workflows. Source of truth. Survives across runs of this skill, so the user can come back later and add more workflows.
- `workflows.json` — what the running MCP server reads at startup. Derived from `session.json`.
- `server.py` — fixed boilerplate. It loads `workflows.json` and registers each entry as a tool.

The skill is iterative: each invocation is a "session" where the user signs in, captures one or more workflows, and you regenerate `workflows.json` and `server.py` from `session.json`. New workflows append, existing ones can be replaced or removed.

## Workspace layout

```
<workspace>/mcp-servers/<app-slug>/
├── server.py            # fixed boilerplate; reads workflows.json
├── workflows.json       # generated tool definitions
├── session.json         # raw captures + workflow metadata (source of truth)
├── requirements.txt
├── README.md            # how to install + which env vars to set
├── .env.example
└── .captures/           # raw network logs per workflow (kept for debugging)
```

## End-to-end flow

Run through these steps in order. Don't skip steps even if the user is in a hurry — each one prevents a class of silent failure later.

### 1. Confirm app + base URL

Ask the user for:
- A short slug for the app (e.g. `linear`, `notion`, `mercury`). Used as folder name.
- The base URL of the app's web UI (e.g. `https://linear.app`).

If a folder for this slug already exists at `<workspace>/mcp-servers/<slug>/`, read the existing `session.json` and tell the user which workflows are already captured. They can add to it or replace.

### 2. Open the browser and have the user sign in

Use Claude in Chrome:

- `mcp__Claude_in_Chrome__list_connected_browsers` to confirm a browser is connected.
- `mcp__Claude_in_Chrome__navigate` to the base URL.

Then say something like: *"I've opened `<base_url>` — please sign in. Tell me when you're done."*

Don't poll. Wait for the user to confirm. They may have 2FA, SSO, an unusual flow — let them handle it.

### 3. Per-workflow capture loop

For each workflow the user wants to add, run this loop. Don't try to capture multiple workflows in one shot — the network log gets messy and the call boundaries blur.

**3a. Get workflow metadata.** Ask the user for:
- A snake_case name (e.g. `create_issue`, `list_projects`). This becomes the MCP tool name.
- A one-sentence description of what the tool does. Becomes the tool's description.
- Any input parameters they expect callers to provide. They don't have to be exhaustive — you'll infer most from the captured body.

**3b. Mark a baseline.** Call `mcp__Claude_in_Chrome__read_network_requests` once and note the timestamp of the most recent entry (or the count). Anything from this point forward belongs to the workflow.

**3c. Have the user perform the workflow.** Tell them: *"Go ahead and perform `<workflow_name>` now. When you're done, tell me."*

The user may want guidance on where to click. If so, use `mcp__Claude_in_Chrome__read_page` and `mcp__Claude_in_Chrome__find` to help them navigate. But the user is driving — don't click for them unless they ask.

**3d. Capture and filter.** Once the user confirms the workflow is done:
- Call `mcp__Claude_in_Chrome__read_network_requests` again.
- Diff against the baseline to get only requests fired during the workflow.
- Save the raw diff to `.captures/<workflow_name>__<timestamp>.json` for debugging.
- Run `scripts/filter_requests.py` (see below) to drop noise (analytics, fonts, images, hot reload). The output is a ranked list of candidate API calls.

**3e. Confirm the real call(s).** Show the user the top candidates with method, URL, status, and a snippet of the body. Ask them which call IS the workflow. Most workflows are one call. Some (e.g. multi-step uploads, optimistic UI with a follow-up GET) are several. If unclear, default to the call closest in time to the user's "done" signal that has a 2xx response and a non-empty request body for non-GETs.

**3f. Append to session.json.** For each confirmed call, record:
- `name`, `description` (from 3a)
- `method`, `url`, `headers`, `body`, `query_params`
- `parameters` — top-level body fields you'll expose as tool inputs (default: every leaf in the body, every query param)

If `session.json` already has a workflow with this name, ask before overwriting.

### 4. Generate the MCP server

When the user says they're done capturing, run the build script:

```bash
python <skill-dir>/scripts/build_mcp.py \
    --session <workspace>/mcp-servers/<slug>/session.json \
    --output <workspace>/mcp-servers/<slug>/
```

This produces `server.py`, `workflows.json`, `requirements.txt`, `README.md`, and `.env.example` in the app folder. The script is deterministic — running it twice on the same `session.json` produces identical output.

### 5. Verify

- Cat the generated `workflows.json` — sanity-check that auth headers are env-var references (e.g. `{"env": "LINEAR_COOKIE"}`) and not literal cookie strings. If raw cookies leaked through, the user's session will get baked into the file. See `references/auth_patterns.md`.
- Run `python server.py --selftest` (the template includes this mode). It validates that `workflows.json` parses, all expected env vars are documented, and each tool has a non-empty input schema.

### 6. Hand it to the user

Show them:
- The path to the generated folder via `computer://` link.
- The `claude mcp add` command from the README.
- The list of env vars they need to set in `.env`.

## Filtering network requests

When you read network requests, most of what comes back is noise. Filter aggressively before showing candidates to the user. See `references/network_filtering.md` for the full ruleset; the script `scripts/filter_requests.py` implements it.

Key rules in brief:
- Drop everything that's not XHR/fetch (no documents, scripts, stylesheets, images, fonts, media).
- Drop common analytics/telemetry hosts (segment, mixpanel, amplitude, sentry, datadog, etc.).
- Drop static asset paths (`/static/`, `/_next/`, `/assets/`).
- Drop GET requests that look like polling (same URL fired repeatedly during the window).
- Rank what's left by: closest in time to the workflow end, non-GET methods first, status 2xx, presence of request body.

## Auth handling

Identifying auth headers correctly is the difference between an MCP that works and one that leaks the user's session. See `references/auth_patterns.md`. In short, any of these are auth-bearing and must be parameterized as env vars: `Cookie`, `Authorization`, `X-CSRF-Token`, `X-Auth-Token`, `X-Api-Key`, `X-Session-Token`, `X-Workspace-Token`. The build script does this automatically; verify after generation.

## Adding workflows later

Re-run the skill. If the app's folder already exists, read the existing `session.json` and skip directly to the per-workflow capture loop. New entries append; existing entries are left alone unless the user explicitly replaces one.

## Limitations to flag to the user upfront

- **Short-lived tokens.** If the app uses tokens that expire after minutes (some banking apps, some SSO setups), the captured cookie won't last. Tell the user; they may need a re-auth scheduled task or a different approach.
- **Path parameters.** The skill captures URLs literally. If the URL has IDs in the path (`/issues/abc-123/comments`), the user will need to edit `workflows.json` to mark those segments as parameters. The README explains how.
- **Multi-step workflows.** Workflows with optimistic UI sometimes look like one click but are actually 3 chained requests. The candidate-confirmation step in 3e is where you catch this.
- **CSRF rotation.** Some apps rotate CSRF tokens on every request. If the captured token is single-use, the MCP will fail on the second call. The README has a section on detecting this and how to grab a fresh token at runtime.

## Bundled resources

- `scripts/build_mcp.py` — generates `server.py`, `workflows.json`, etc. from `session.json`.
- `scripts/filter_requests.py` — filters raw network capture to candidate API calls.
- `assets/server_template.py` — the fixed Python MCP server boilerplate.
- `assets/readme_template.md` — README template for generated MCPs.
- `references/network_filtering.md` — what's noise, what's signal.
- `references/auth_patterns.md` — how to recognize and parameterize auth headers.
