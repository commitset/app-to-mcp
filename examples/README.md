# Examples

Generated MCP servers built with the `app-to-mcp` skill — real session
captures with auth values, org IDs, and any personal data redacted to
placeholders. Use them as starting points or as references when building
your own.

## What an example folder contains

```
examples/<app-slug>/
├── README.md             # what it does, how to run, what to redact
├── server.py             # generated boilerplate (don't hand-edit)
├── workflows.json        # runtime config — fine to hand-tune
├── session.json          # source-of-truth capture record
├── requirements.txt
└── .env.example          # documents required env vars
```

## Contributing

PRs adding examples for apps you actually use are welcome. Before opening
a PR:

- No real auth tokens, cookies, JWTs, or API keys anywhere in the diff.
- Org IDs / workspace IDs replaced with `<YOUR_ORG_ID>`-style placeholders.
- `README.md` explains what each tool does and how the installer should
  obtain their own auth values.
- `python server.py --selftest` passes.
