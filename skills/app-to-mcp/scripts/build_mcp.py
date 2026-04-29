#!/usr/bin/env python3
"""
Build a runnable MCP server from a captured-session JSON file.

Reads:  <session.json>           (written by the app-to-mcp skill)
Writes: <output_dir>/server.py        (copied from assets/server_template.py)
        <output_dir>/workflows.json   (the runtime config)
        <output_dir>/requirements.txt
        <output_dir>/README.md
        <output_dir>/.env.example

This script is deterministic — the same session.json always produces the same
output. Re-run it whenever session.json changes.

Session JSON schema (illustrative):

    {
      "app_name": "Linear",
      "app_slug": "linear",
      "base_url": "https://linear.app",
      "workflows": [
        {
          "name": "create_issue",
          "description": "Create a new issue in a project",
          "captured": {
            "method": "POST",
            "url": "https://api.linear.app/graphql",
            "headers": {"Cookie": "...", "Content-Type": "application/json"},
            "body": {"variables": {"input": {"title": "Fix login bug"}}},
            "query_params": {}
          },
          "parameters": ["title"]   // optional. If omitted, all leaves
                                    // become parameters.
        }
      ]
    }
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# Auth header detection
# ---------------------------------------------------------------------------

# Header names that always carry session/auth material. Compared
# case-insensitively. Anything matching gets parameterized as an env var
# instead of being baked into workflows.json.
AUTH_HEADER_NAMES = {
    "cookie",
    "authorization",
    "x-csrf-token",
    "x-xsrf-token",
    "x-auth-token",
    "x-api-key",
    "x-session-token",
    "x-workspace-token",
    "x-access-token",
    "x-refresh-token",
    "x-csrftoken",
    "x-requested-with",  # not auth, but app-specific; usually safe to keep
}

# Headers we always strip — they are set by the browser/runtime and either
# don't apply server-side or actively cause problems if replayed.
HEADERS_TO_STRIP = {
    "host",
    "connection",
    "content-length",
    "accept-encoding",
    "sec-fetch-site",
    "sec-fetch-mode",
    "sec-fetch-dest",
    "sec-ch-ua",
    "sec-ch-ua-mobile",
    "sec-ch-ua-platform",
    "upgrade-insecure-requests",
    "pragma",
    "cache-control",
    ":authority",
    ":method",
    ":path",
    ":scheme",
}


def env_var_for_header(app_slug: str, header_name: str) -> str:
    """Turn an app slug + header name into an env var name.

    >>> env_var_for_header("linear", "Cookie")
    'LINEAR_COOKIE'
    >>> env_var_for_header("linear", "X-CSRF-Token")
    'LINEAR_X_CSRF_TOKEN'
    """
    slug = re.sub(r"[^A-Za-z0-9]+", "_", app_slug).upper().strip("_")
    name = re.sub(r"[^A-Za-z0-9]+", "_", header_name).upper().strip("_")
    return f"{slug}_{name}"


def transform_headers(
    headers: dict[str, str], app_slug: str
) -> tuple[dict[str, Any], dict[str, str]]:
    """Split headers into auth (env-var-backed) and literal.

    Returns (transformed_headers, env_var_map) where transformed_headers is
    safe to write to workflows.json and env_var_map is {VAR_NAME: example_value}
    for the .env.example file.
    """
    transformed: dict[str, Any] = {}
    env_vars: dict[str, str] = {}

    for key, value in headers.items():
        lower = key.lower()
        if lower in HEADERS_TO_STRIP:
            continue
        if lower in AUTH_HEADER_NAMES or _looks_like_auth(key, value):
            var_name = env_var_for_header(app_slug, key)
            transformed[key] = {"env": var_name}
            env_vars[var_name] = str(value)
        else:
            transformed[key] = value
    return transformed, env_vars


def _looks_like_auth(name: str, value: str) -> bool:
    """Catch auth-ish headers we didn't enumerate by name."""
    if not isinstance(value, str):
        return False
    lname = name.lower()
    if "token" in lname or "auth" in lname or "session" in lname or "key" in lname:
        return True
    # JWT-shaped values
    if value.count(".") == 2 and len(value) > 40 and re.fullmatch(r"[A-Za-z0-9_\-.]+", value):
        return True
    return False


# ---------------------------------------------------------------------------
# Parameter extraction
# ---------------------------------------------------------------------------


def collect_leaf_paths(
    obj: Any, prefix: tuple[str | int, ...] = ()
) -> list[tuple[tuple[str | int, ...], Any]]:
    """Walk a JSON value, returning (path, value) for every leaf.

    Leaves are anything that's not a dict or list.
    """
    if isinstance(obj, dict):
        out = []
        for k, v in obj.items():
            out.extend(collect_leaf_paths(v, prefix + (k,)))
        return out
    if isinstance(obj, list):
        out = []
        for i, v in enumerate(obj):
            out.extend(collect_leaf_paths(v, prefix + (i,)))
        return out
    return [(prefix, obj)]


def python_type_to_jsonschema(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if value is None:
        return "string"
    return "string"


def derive_param_names(
    leaves: list[tuple[tuple[str | int, ...], Any]],
    only: list[str] | None,
) -> dict[tuple[str | int, ...], str]:
    """Pick a parameter name for each leaf path.

    Default: use the last string segment of the path. If two leaves end with
    the same segment, fall back to the dotted full path.
    If `only` is provided, only include leaves whose default name is in it.
    """
    # First pass: tentative names.
    tentative: dict[tuple[str | int, ...], str] = {}
    used: dict[str, int] = {}
    for path, _ in leaves:
        leaf_name = next(
            (str(seg) for seg in reversed(path) if isinstance(seg, str)), None
        )
        if not leaf_name:
            leaf_name = "_".join(str(s) for s in path) or "value"
        tentative[path] = leaf_name
        used[leaf_name] = used.get(leaf_name, 0) + 1

    # Second pass: disambiguate.
    final: dict[tuple[str | int, ...], str] = {}
    for path, _ in leaves:
        name = tentative[path]
        if used[name] > 1:
            name = "_".join(str(s) for s in path)
            name = re.sub(r"[^A-Za-z0-9_]+", "_", name).strip("_")
        final[path] = name

    if only is not None:
        wanted = set(only)
        final = {p: n for p, n in final.items() if n in wanted}
    return final


def replace_leaves_with_placeholders(
    obj: Any,
    selected: dict[tuple[str | int, ...], str],
    prefix: tuple[str | int, ...] = (),
) -> Any:
    """Return a copy of obj where leaves at `selected` paths become {{name}}."""
    if isinstance(obj, dict):
        return {
            k: replace_leaves_with_placeholders(v, selected, prefix + (k,))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [
            replace_leaves_with_placeholders(v, selected, prefix + (i,))
            for i, v in enumerate(obj)
        ]
    name = selected.get(prefix)
    if name is not None:
        return f"{{{{{name}}}}}"
    return obj


def build_input_schema(
    body_leaves: list[tuple[tuple[str | int, ...], Any]],
    body_selected: dict[tuple[str | int, ...], str],
    query_params: dict[str, Any] | None,
    query_param_only: list[str] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Construct an input JSON schema and a transformed query_params dict.

    All selected leaves (from body + query_params) become object properties.
    """
    properties: dict[str, dict[str, Any]] = {}

    # Body params
    for path, value in body_leaves:
        if path not in body_selected:
            continue
        name = body_selected[path]
        properties[name] = {
            "type": python_type_to_jsonschema(value),
            "description": "Captured: " + json.dumps(value)[:120],
        }
        if value is not None:
            properties[name]["default"] = value

    # Query params — always selected by default, unless `query_param_only` is set
    transformed_query: dict[str, Any] = {}
    if query_params:
        for k, v in query_params.items():
            include = (
                query_param_only is None or k in query_param_only
            )
            if include and k not in properties:
                properties[k] = {
                    "type": python_type_to_jsonschema(v),
                    "description": f"Query param. Captured: {json.dumps(v)[:120]}",
                    "default": v,
                }
                transformed_query[k] = f"{{{{{k}}}}}"
            else:
                transformed_query[k] = v

    schema = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    return schema, transformed_query


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------


def build_workflow_entry(
    workflow: dict[str, Any], app_slug: str
) -> tuple[dict[str, Any], dict[str, str]]:
    captured = workflow["captured"]
    method = captured.get("method", "GET").upper()
    url = captured.get("url")
    raw_headers = captured.get("headers", {}) or {}
    body = captured.get("body")
    query_params = captured.get("query_params") or {}

    headers, env_vars = transform_headers(raw_headers, app_slug)

    # Parameter selection
    only = workflow.get("parameters")  # None means: all leaves
    body_leaves: list[tuple[tuple[str | int, ...], Any]] = []
    body_template: Any = body
    if isinstance(body, (dict, list)):
        body_leaves = collect_leaf_paths(body)
        body_selected = derive_param_names(body_leaves, only)
        body_template = replace_leaves_with_placeholders(body, body_selected)
    else:
        # Non-JSON body (string, bytes) — keep literal, no params extracted.
        body_selected = {}

    schema, transformed_query = build_input_schema(
        body_leaves, body_selected, query_params, only
    )

    call: dict[str, Any] = {
        "method": method,
        "url": url,
        "headers": headers,
    }
    if transformed_query:
        call["query_params"] = transformed_query
    if body_template is not None:
        call["body"] = body_template

    entry = {
        "name": workflow["name"],
        "description": workflow.get("description", ""),
        "input_schema": schema,
        "call": call,
    }
    return entry, env_vars


def build(session_path: Path, output_dir: Path, skill_dir: Path) -> None:
    session = json.loads(session_path.read_text())

    app_slug = session.get("app_slug") or _slugify(session.get("app_name", "app"))
    app_name = session.get("app_name", app_slug)
    base_url = session.get("base_url", "")

    workflows_out = []
    all_env_vars: dict[str, str] = {}
    for wf in session.get("workflows", []):
        entry, env_vars = build_workflow_entry(wf, app_slug)
        workflows_out.append(entry)
        all_env_vars.update(env_vars)

    output_dir.mkdir(parents=True, exist_ok=True)

    workflows_json = {
        "app_name": app_slug,
        "app_display_name": app_name,
        "base_url": base_url,
        "workflows": workflows_out,
    }
    (output_dir / "workflows.json").write_text(
        json.dumps(workflows_json, indent=2) + "\n"
    )

    # Copy server.py from template.
    shutil.copyfile(
        skill_dir / "assets" / "server_template.py", output_dir / "server.py"
    )

    # requirements.txt
    (output_dir / "requirements.txt").write_text(
        "mcp>=1.0.0\nhttpx>=0.27.0\npython-dotenv>=1.0.0\n"
    )

    # .env.example
    env_lines = [
        f"# {app_name} — fill in the values captured from your browser session.",
        f"# Re-run the app-to-mcp skill to refresh expired tokens.",
        "",
    ]
    for var_name, example in sorted(all_env_vars.items()):
        # Truncate long captured values for readability — full value goes in the
        # .env file, not committed. We only show a hint here.
        hint = example[:60].replace("\n", " ")
        if len(example) > 60:
            hint += "..."
        env_lines.append(f'{var_name}="{example}"')
        env_lines.insert(-1, f"# Sample (truncated): {hint}")
    (output_dir / ".env.example").write_text("\n".join(env_lines) + "\n")

    # README.md
    readme_template = (skill_dir / "assets" / "readme_template.md").read_text()
    tool_list = "\n".join(
        f"- `{wf['name']}` — {wf.get('description', '')}" for wf in workflows_out
    )
    env_var_list = "\n".join(f"   - `{v}`" for v in sorted(all_env_vars))
    if not env_var_list:
        env_var_list = "   _(no auth env vars detected — verify by hand)_"
    readme = readme_template.format(
        app_name=app_name,
        app_slug=app_slug,
        base_url=base_url,
        workflow_count=len(workflows_out),
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        tool_list=tool_list or "_(none)_",
        env_var_list=env_var_list,
        abs_server_path=str((output_dir / "server.py").resolve()),
    )
    (output_dir / "README.md").write_text(readme)

    # Make sure .captures/ exists (the skill writes raw network logs there).
    (output_dir / ".captures").mkdir(exist_ok=True)

    print(f"Wrote {len(workflows_out)} workflow(s) to {output_dir}")
    print(f"Required env vars: {sorted(all_env_vars) or '(none)'}")


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "app"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--session", required=True, help="Path to session.json"
    )
    parser.add_argument(
        "--output", required=True, help="Output directory for the MCP server"
    )
    parser.add_argument(
        "--skill-dir",
        default=str(Path(__file__).parent.parent),
        help="Path to the app-to-mcp skill directory (defaults to parent of this script).",
    )
    args = parser.parse_args()

    session_path = Path(args.session).resolve()
    output_dir = Path(args.output).resolve()
    skill_dir = Path(args.skill_dir).resolve()

    if not session_path.exists():
        print(f"session.json not found: {session_path}", file=sys.stderr)
        sys.exit(2)
    if not (skill_dir / "assets" / "server_template.py").exists():
        print(
            f"skill assets not found at {skill_dir} — pass --skill-dir if running outside the skill folder",
            file=sys.stderr,
        )
        sys.exit(2)

    build(session_path, output_dir, skill_dir)


if __name__ == "__main__":
    main()
