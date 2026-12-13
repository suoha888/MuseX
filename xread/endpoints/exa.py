"""Exa leg: the hosted MCP semantic index, used as the last resort.

Exa runs a public MCP server at `https://mcp.exa.ai/mcp`.  It needs no
key: the session is anonymous.  The call sequence is the usual MCP
handshake — `initialize`, `notifications/initialized`, then a
`tools/call` for `web_search_exa`.

Known weaknesses, and they are the reason this leg sits last:

* **Exa's index has no x.com pages of its own.**  What it does have are
  Nitter mirror pages, which carry the same `/<handle>/status/<id>` path.
  The request therefore asks for status pages explicitly, and every
  mirror link is mapped back to the canonical x.com URL.
* **Chinese recall is weak.**  The mirror index is mostly English, so a
  Chinese query returns far fewer hits here than in the other legs.  This
  is a property of the index, not of the parser.
* The anonymous endpoint throttles per IP; a 429 or a "rate limit" body
  skips the leg silently instead of failing the command.
* Index leg, and a semantic one: it matches topics, not keywords.
"""
from __future__ import annotations

import json
from typing import List, Optional, Tuple

from .. import diag, util
from ..model import Post
from ..parsers_search import mcp_text, parse_exa_text
from ..transport import TransportError
from .base import Ctx, EndpointError, record_parse, tor_ready

NAME = "exa"
CAPABILITY = "search"
NEEDS_TOR = False

API_URL = "https://mcp.exa.ai/mcp"
MAX_RESULTS = 20

OBJECTIVE = (
    "Return only X (Twitter) posts. Rank pages whose URL contains /status/ "
    "first (x.com, twitter.com, or Nitter mirror domains). Exclude blogs, "
    "news articles, product pages and tool landing pages."
)


def _rpc(ctx: Ctx, payload: dict, session: Optional[str], proxy: Optional[str]):
    """One MCP JSON-RPC POST, carrying the session header when known."""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session:
        headers["Mcp-Session-Id"] = session
    body = json.dumps(payload).encode("utf-8")
    return ctx.transport.request("POST", API_URL, endpoint=NAME, headers=headers,
                                 body=body, timeout=ctx.slice(40), retries=0,
                                 proxy=proxy, cache_ttl=0, same_host_only=True)


def _is_rate_limited(text: str) -> bool:
    return "rate limit" in (text or "").lower()


def _search(ctx: Ctx, query: str, count: int, proxy: Optional[str]) -> Tuple[List[Post], str]:
    """Run the MCP handshake and the tool call.

    Returns (posts, state) where state is "ok", "empty", "rate-limited",
    "http-<code>" or "network".
    """
    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "xread", "version": "1.0"},
        },
    }
    try:
        resp = _rpc(ctx, initialize, None, proxy)
    except TransportError as exc:
        return [], exc.kind or diag.NETWORK
    if resp.status == 429 or _is_rate_limited(resp.text()):
        return [], "rate-limited"
    if not resp.ok:
        return [], f"http-{resp.status}"
    session = resp.header("Mcp-Session-Id")

    try:
        _rpc(ctx, {"jsonrpc": "2.0", "method": "notifications/initialized"},
             session, proxy)
    except TransportError:
        pass    # the notification is best effort

    call = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {
            "name": "web_search_exa",
            "arguments": {
                "query": query,
                "numResults": min(max(count * 2, 10), MAX_RESULTS),
                "objective": OBJECTIVE,
            },
        },
    }
    try:
        resp = _rpc(ctx, call, session, proxy)
    except TransportError as exc:
        return [], exc.kind or diag.NETWORK
    body = resp.text()
    if resp.status == 429 or _is_rate_limited(body):
        return [], "rate-limited"
    if not resp.ok:
        return [], f"http-{resp.status}"
    text = mcp_text(body)
    if not text:
        return [], "empty"
    posts = parse_exa_text(text, NAME)
    return posts, ("ok" if posts else "empty")


def search(ctx: Ctx, query: str, count: int) -> List[Post]:
    """Search X through Exa's anonymous MCP semantic index.

    Returns at most `count` posts.  A throttled endpoint skips the leg
    quietly (RATE_LIMITED); other failures are reported as errors.
    """
    if not ctx.enabled(NAME):
        raise EndpointError(diag.BUDGET, "leg disabled for this run", None, NAME)
    if not util.env_flag("XREAD_EXA", True):
        raise EndpointError(diag.BUDGET, "exa leg disabled by XREAD_EXA=0", None, NAME)

    posts, state = _search(ctx, query, count, None)
    if not posts and state == "network" and tor_ready(ctx):
        # The direct path is blocked in this environment; Tor usually is not.
        posts, state = _search(ctx, query, count, "tor")

    posts = _dedupe(posts)[:max(count, 0)]
    record_parse(ctx, NAME, bool(posts))
    if not posts and state == "rate-limited":
        raise EndpointError(diag.RATE_LIMITED, "exa rate limited; leg skipped", None, NAME)
    if not posts and state not in ("ok", "empty"):
        kind = diag.NETWORK if state == "network" else diag.UPSTREAM_CHANGED
        raise EndpointError(kind, f"exa search failed ({state})", None, NAME)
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
    """Lightweight liveness check: one MCP initialize."""
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "xread", "version": "1.0"},
        },
    }
    try:
        resp = _rpc(ctx, payload, None, None)
    except TransportError as exc:
        return {"ok": False, "detail": f"exa: {exc.kind}"}
    if resp.status == 429:
        return {"ok": False, "detail": "exa: rate limited"}
    if not resp.ok:
        return {"ok": False, "detail": f"exa: HTTP {resp.status}"}
    return {"ok": True, "detail": "exa anonymous MCP reachable"}
