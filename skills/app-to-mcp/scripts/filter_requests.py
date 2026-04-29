#!/usr/bin/env python3
"""
Filter raw network capture into ranked candidate API calls.

Reads a JSON file (or stdin) containing an array of network entries — the
shape that mcp__Claude_in_Chrome__read_network_requests produces — and prints
a ranked list of candidates, with noise (analytics, fonts, images, polling,
hot reload, etc.) dropped.

Usage:
    python filter_requests.py <path-to-capture.json>
    python filter_requests.py --baseline <baseline.json> <capture.json>
    cat capture.json | python filter_requests.py -

Output: JSON array on stdout, one entry per candidate, sorted by score
(highest first). Each entry includes the original request plus a `score` and
`reasons` field explaining the rank.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from typing import Any
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# Filtering rules
# ---------------------------------------------------------------------------

# Hosts that are almost always pure telemetry. Drop on sight.
NOISE_HOSTS = {
    "google-analytics.com",
    "googletagmanager.com",
    "doubleclick.net",
    "segment.io",
    "segment.com",
    "cdn.segment.com",
    "api.segment.io",
    "mixpanel.com",
    "api.mixpanel.com",
    "amplitude.com",
    "api.amplitude.com",
    "api2.amplitude.com",
    "sentry.io",
    "ingest.sentry.io",
    "datadoghq.com",
    "browser-intake-datadoghq.com",
    "logrocket.com",
    "fullstory.com",
    "rs.fullstory.com",
    "heap.io",
    "heapanalytics.com",
    "hotjar.com",
    "intercom.io",
    "api-iam.intercom.io",
    "pendo.io",
    "data.pendo.io",
    "stats.g.doubleclick.net",
    "bam.nr-data.net",
    "newrelic.com",
    "js-agent.newrelic.com",
    "launchdarkly.com",
    "events.launchdarkly.com",
    "growthbook.io",
    "cloudflareinsights.com",
}

# URL substrings that mark a request as static-asset noise.
NOISE_PATH_FRAGMENTS = (
    "/_next/static/",
    "/_next/image",
    "/static/",
    "/assets/",
    "/dist/",
    "/build/",
    "/fonts/",
    "/images/",
    "/img/",
    "/icons/",
    "/favicon",
    "/sw.js",
    "/service-worker",
    "/manifest.json",
    "/robots.txt",
    "/__webpack_hmr",
    "/sockjs-node",
    "/hot-update",
)

# Resource types that are never API calls.
NOISE_RESOURCE_TYPES = {
    "document",
    "stylesheet",
    "image",
    "media",
    "font",
    "script",
    "texttrack",
    "manifest",
    "websocket",
    "preflight",
}

# File extensions that betray static assets.
NOISE_EXTENSIONS = (
    ".js",
    ".css",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".webp",
    ".ico",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".eot",
    ".map",
    ".mp4",
    ".mp3",
    ".webm",
    ".wasm",
)


def is_noise(req: dict[str, Any]) -> tuple[bool, str]:
    """Return (True, reason) if the request should be dropped, else (False, '')."""
    url = req.get("url") or ""
    if not url:
        return True, "missing url"

    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()

    # Strip leading "www." for matching.
    bare_host = host[4:] if host.startswith("www.") else host

    if bare_host in NOISE_HOSTS:
        return True, f"telemetry host: {bare_host}"
    # Match suffix (e.g. foo.segment.com)
    for noise in NOISE_HOSTS:
        if bare_host.endswith("." + noise):
            return True, f"telemetry host suffix: {noise}"

    path = parsed.path.lower()
    for frag in NOISE_PATH_FRAGMENTS:
        if frag in path:
            return True, f"static path: {frag}"

    if any(path.endswith(ext) for ext in NOISE_EXTENSIONS):
        return True, "static-asset extension"

    rtype = (
        req.get("resource_type")
        or req.get("resourceType")
        or req.get("type")
        or ""
    ).lower()
    if rtype in NOISE_RESOURCE_TYPES:
        return True, f"resource type: {rtype}"

    return False, ""


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------


def score_request(req: dict[str, Any], total_count_by_url: Counter[str]) -> tuple[int, list[str]]:
    """Higher score = more likely the workflow's real call."""
    score = 0
    reasons: list[str] = []
    method = (req.get("method") or "GET").upper()
    url = req.get("url") or ""

    if method != "GET":
        score += 30
        reasons.append(f"method {method} (+30)")
    if (req.get("body") or req.get("post_data") or req.get("requestBody")):
        score += 20
        reasons.append("has request body (+20)")

    status = req.get("status") or req.get("status_code") or 0
    try:
        status = int(status)
    except (TypeError, ValueError):
        status = 0
    if 200 <= status < 300:
        score += 15
        reasons.append(f"status {status} (+15)")
    elif 400 <= status:
        score -= 5
        reasons.append(f"status {status} (-5)")

    # Penalize repeated URLs (likely polling).
    repeats = total_count_by_url.get(url, 1)
    if repeats > 2:
        score -= 10 * (repeats - 2)
        reasons.append(f"repeated {repeats}x (-{10 * (repeats - 2)})")

    # API-shaped paths get a bump.
    path = urlparse(url).path.lower()
    if any(seg in path for seg in ("/api/", "/graphql", "/rpc/", "/v1/", "/v2/")):
        score += 10
        reasons.append("api-shaped path (+10)")

    return score, reasons


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def normalize(entries: Any) -> list[dict[str, Any]]:
    """Accept a few shapes the network capture tool might produce."""
    if isinstance(entries, dict):
        # E.g. {"requests": [...]} or {"entries": [...]}.
        for key in ("requests", "entries", "data", "items"):
            if isinstance(entries.get(key), list):
                return entries[key]
        # Single request as a dict.
        return [entries]
    if isinstance(entries, list):
        return entries
    return []


def diff_against_baseline(
    capture: list[dict[str, Any]], baseline: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Return entries from `capture` that aren't in `baseline`.

    Identity is by (method, url, timestamp) when timestamps are available;
    otherwise we fall back to a hash of (method, url, body).
    """
    def key(req: dict[str, Any]) -> tuple:
        return (
            (req.get("method") or "GET").upper(),
            req.get("url") or "",
            req.get("timestamp") or req.get("ts") or req.get("requestId") or "",
        )

    seen = {key(r) for r in baseline}
    return [r for r in capture if key(r) not in seen]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("capture", help="Capture JSON file, or '-' for stdin")
    parser.add_argument(
        "--baseline",
        help="Optional baseline JSON to subtract (entries already present before the workflow began)",
    )
    parser.add_argument(
        "--limit", type=int, default=20, help="Max candidates to print"
    )
    args = parser.parse_args()

    if args.capture == "-":
        capture_raw = json.load(sys.stdin)
    else:
        with open(args.capture) as f:
            capture_raw = json.load(f)
    capture = normalize(capture_raw)

    if args.baseline:
        with open(args.baseline) as f:
            baseline = normalize(json.load(f))
        capture = diff_against_baseline(capture, baseline)

    # Drop noise.
    cleaned = []
    for req in capture:
        noisy, _reason = is_noise(req)
        if not noisy:
            cleaned.append(req)

    # Score.
    counts = Counter(r.get("url") or "" for r in cleaned)
    scored = []
    for req in cleaned:
        score, reasons = score_request(req, counts)
        scored.append({**req, "_score": score, "_reasons": reasons})
    scored.sort(key=lambda r: r["_score"], reverse=True)

    print(json.dumps(scored[: args.limit], indent=2, default=str))


if __name__ == "__main__":
    main()
