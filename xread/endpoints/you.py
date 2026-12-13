"""You.com leg: the hosted MCP search endpoint that needs no key.

You.com exposes a hosted MCP server at `/mcp/free`.  Calling the
`you-search` tool over JSON-RPC returns ranked web results; the query
carries an inline `site:x.com` filter so the tool searches X profile
pages.

The transport is a Server-Sent Events stream: every event is a `data:`
line holding a JSON-RPC response whose `result.content[].text` is itself
a JSON document with the actual hits.

Known weaknesses:

* The free tier rate-limits per egress IP and says so in the result
  text ("Rate limited by You.com API").  The leg switches Tor circuit
  and tries again, at most three times.
* Index leg: the results are as old as You.com's crawl.
* The shape of the answer is nested JSON inside JSON inside an event
  stream; a rename upstream empties the leg, which is why the parse
  accepts both the inner document and the whole MCP envelope.
"""
from __future__ import annotations

import json
import time
from typing import List, Optional, Tuple

from .. import diag, util
from ..model import Post
from ..parsers_search import mcp_text, parse_you
from ..transport import TransportError
from .base import Ctx, EndpointError, egress, record_parse

NAME = "you"
CAPABILITY = "search"
NEEDS_TOR = True

API_URL = "https://api.you.com/mcp/free"
MAX_ATTEMPTS = 3
RATE_MARKER = "rate limit"


def _post(ctx: Ctx, payload: dict, circuit: Optional[str], proxy: Optional[str]):
    """One JSON-RPC call on a fixed circuit."""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    body = json.dumps(payload).encode("utf-8")
    return ctx.transport.request("POST", API_URL, endpoint=NAME, headers=headers,
                                 body=body, timeout=ctx.slice(30), retries=0,
                                 proxy=proxy, circuit_id=circuit, cache_ttl=0,
                                 same_host_only=True)


def _run(ctx: Ctx, query: str, count: int) -> Tuple[List[Post], str]:
    """One You.com search: (posts, state)."""
    payload = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {
            "name": "you-search",
            "arguments": {
                "query": f"site:x.com {query}",
                "count": min(max(count * 3, 10), 30),
            },
        },
    }
    proxy = egress(ctx, NAME)
    tries = MAX_ATTEMPTS if proxy == "tor" else 1
    state = "network"
    for attempt in range(tries):
        if ctx.expired():
            break
        circuit = util.stable_key("you", time.time_ns(), attempt)[:8] if proxy == "tor" else None
        try:
            resp = _post(ctx, payload, circuit, proxy)
        except TransportError as exc:
            state = exc.kind or diag.NETWORK
            continue
        if not resp.ok:
            state = f"http-{resp.status}"
            continue
        body = resp.text()
        text = mcp_text(body)
        if not text:
            state = "empty"
            continue
        if RATE_MARKER in text.lower() or RATE_MARKER in body.lower():
            state = "rate-limited"
            continue        # new circuit next attempt
        try:
            payload_inner = json.loads(text)
        except ValueError:
            payload_inner = None
        posts = parse_you(payload_inner, NAME) if payload_inner is not None else []
        return posts, ("ok" if posts else "empty")
    return [], state


def search(ctx: Ctx, query: str, count: int) -> List[Post]:
    """Search X through You.com's free MCP endpoint.

    Returns at most `count` posts.  Raises EndpointError when the free
    tier refused every circuit.
    """
    if not ctx.enabled(NAME):
        raise EndpointError(diag.BUDGET, "leg disabled for this run", None, NAME)
    posts, state = _run(ctx, query, count)
    posts = _dedupe(posts)[:max(count, 0)]
    record_parse(ctx, NAME, bool(posts))
    if not posts and state not in ("ok", "empty"):
        kind = diag.RATE_LIMITED if state == "rate-limited" else diag.NETWORK
        raise EndpointError(kind, f"You.com search failed ({state})", None, NAME)
    return posts


def _dedupe(posts: List[Post]) -> List[Post]:
    seen = set()
    out = []
    for post in posts:
        if post.id in seen:
            continue
        seen.add(post.id)
        out.append(post)
    return out


def probe(ctx: Ctx) -> dict:
    """Lightweight liveness check: one keyless MCP call."""
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "you-search", "arguments": {"query": "site:x.com openai", "count": 1}},
    }
    proxy = egress(ctx, NAME)
    circuit = util.stable_key("you", "probe", time.time_ns())[:8] if proxy == "tor" else None
    try:
        resp = _post(ctx, payload, circuit, proxy)
    except TransportError as exc:
        return {"ok": False, "detail": f"you: {exc.kind}"}
    if resp.status != 200:
        return {"ok": False, "detail": f"you: HTTP {resp.status}"}
    text = mcp_text(resp.text())
    if not text:
        return {"ok": False, "detail": "you: empty MCP response"}
    if RATE_MARKER in text.lower():
        return {"ok": False, "detail": "you: free tier rate limited"}
    return {"ok": True, "detail": "you free MCP reachable"}
