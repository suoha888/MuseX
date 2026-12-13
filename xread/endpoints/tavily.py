"""Tavily leg: a search API that answers without a key.

Tavily's search endpoint accepts requests that carry
`X-Tavily-Access-Mode: keyless`.  That is a shared trial channel: no
account, no key, but a per-egress quota that the API enforces silently.

Known weaknesses:

* The keyless channel is throttled per egress IP, not per key.  A 403,
  a 429 or a 200 with an empty body all mean "this circuit is spent";
  the leg switches circuit and tries again, at most three times.
* The WAF rejects browser user agents arriving over Tor.  The request
  therefore identifies as the client it is (`xread/1.0`) and never
  pretends to be a browser.
* A one-word query tends to match account profile pages instead of
  posts.  When that happens the leg retries once with a "latest" shaped
  query, which measurably returns status URLs instead.
* Index leg: the results are a snapshot, not realtime.
"""
from __future__ import annotations

import json
import time
from typing import List, Optional, Tuple

from .. import diag, util
from ..model import Post
from ..parsers_search import parse_tavily
from ..transport import TransportError
from .base import Ctx, EndpointError, egress, record_parse

NAME = "tavily"
CAPABILITY = "search"
NEEDS_TOR = True

API_URL = "https://api.tavily.com/search"
MAX_ATTEMPTS = 3
CLIENT_UA = "xread/1.0"


def _post(ctx: Ctx, payload: dict, circuit: Optional[str], proxy: Optional[str]):
    """One Tavily POST on a fixed circuit, with the keyless header."""
    headers = {
        "Content-Type": "application/json",
        "X-Tavily-Access-Mode": "keyless",
        # A browser UA over Tor is judged as bot traffic and refused.
        "User-Agent": CLIENT_UA,
    }
    body = json.dumps(payload).encode("utf-8")
    return ctx.transport.request("POST", API_URL, endpoint=NAME, headers=headers,
                                 body=body, timeout=ctx.slice(30), retries=0,
                                 proxy=proxy, circuit_id=circuit, cache_ttl=0,
                                 same_host_only=True)


def _run(ctx: Ctx, query: str, count: int) -> Tuple[List[Post], str, int]:
    """Run one Tavily query.

    Returns (posts, state, number_of_results).  `state` is "ok",
    "empty", "http-403", "http-429", "empty-body", "bad-json" or
    "network".
    """
    payload = {
        "query": query,
        "include_domains": ["x.com"],
        "max_results": min(max(count * 2, 10), 20),
    }
    proxy = egress(ctx, NAME)
    tries = MAX_ATTEMPTS if proxy == "tor" else 1
    state = "network"
    for attempt in range(tries):
        if ctx.expired():
            break
        circuit = util.stable_key("tavily", time.time_ns(), attempt)[:8] if proxy == "tor" else None
        try:
            resp = _post(ctx, payload, circuit, proxy)
        except TransportError as exc:
            state = exc.kind or diag.NETWORK
            continue
        if resp.status in (403, 429):
            state = f"http-{resp.status}"
            continue            # new circuit next attempt
        if not resp.ok:
            state = f"http-{resp.status}"
            break
        text = resp.text()
        if not text.strip():
            state = "empty-body"
            continue            # keyless throttle shape
        try:
            data = json.loads(text)
        except ValueError:
            state = "bad-json"
            continue
        rows = data.get("results") if isinstance(data, dict) else None
        total = len(rows) if isinstance(rows, list) else 0
        posts = parse_tavily(data, NAME)
        return posts, ("ok" if posts else "empty"), total
    return [], state, 0


def search(ctx: Ctx, query: str, count: int) -> List[Post]:
    """Search X through Tavily's keyless channel.

    Returns at most `count` posts.  Raises EndpointError when every
    circuit was refused; an answer with no post URL is an empty result.
    """
    if not ctx.enabled(NAME):
        raise EndpointError(diag.BUDGET, "leg disabled for this run", None, NAME)
    posts, state, total = _run(ctx, query, count)
    if not posts and state == "empty" and total > 0 and "latest" not in query.lower():
        # The endpoint answered with profile pages only; a "latest"
        # shaped query returns status URLs instead.
        shaped, shaped_state, _total = _run(ctx, f"{query} latest", count)
        if shaped:
            posts = shaped
            state = "ok"

    posts = _dedupe(posts)[:max(count, 0)]
    record_parse(ctx, NAME, bool(posts))
    if not posts and state not in ("ok", "empty"):
        raise EndpointError(_kind_for(state), f"Tavily search failed ({state})", None, NAME)
    return posts


def _kind_for(state: str) -> str:
    if state == "http-429" or state == "empty-body":
        return diag.RATE_LIMITED
    if state == "http-403":
        return diag.BLOCKED
    if state == "bad-json":
        return diag.UPSTREAM_CHANGED
    return diag.NETWORK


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
    """Lightweight liveness check: one keyless POST with a tiny page size."""
    payload = {"query": "openai", "include_domains": ["x.com"], "max_results": 1}
    proxy = egress(ctx, NAME)
    circuit = util.stable_key("tavily", "probe", time.time_ns())[:8] if proxy == "tor" else None
    try:
        resp = _post(ctx, payload, circuit, proxy)
    except TransportError as exc:
        return {"ok": False, "detail": f"tavily: {exc.kind}"}
    if resp.status == 200:
        return {"ok": True, "detail": "tavily keyless channel reachable"}
    if resp.status == 429:
        return {"ok": False, "detail": "tavily: keyless quota spent"}
    return {"ok": False, "detail": f"tavily: HTTP {resp.status}"}
