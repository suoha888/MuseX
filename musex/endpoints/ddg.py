"""DuckDuckGo html leg: direct search over the html endpoint.

DuckDuckGo's html endpoint answers without a key and without a login.
The leg asks it for `site:x.com`, so what comes back are status and
article pages of the public X profile pages.

Known weaknesses:

* Direct connections from a datacentre IP are challenged, so the leg
  always goes through Tor.  A challenge (HTTP 202 or the "bots use
  DuckDuckGo" page) is answered by switching to a fresh Tor circuit,
  at most four attempts.
* It is an index leg: the results are as old as DuckDuckGo's crawl, not
  realtime.  A fresh post will not be here yet.
* DuckDuckGo's html endpoint is fragile by design — a markup change
  costs the whole leg.  The parse is multi-strategy for that reason.
"""
from __future__ import annotations

import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional, Tuple

from .. import diag, util
from ..model import Post
from ..parsers_search import detect_lang, parse_ddg_html
from ..transport import TransportError
from .base import Ctx, EndpointError, egress, record_parse

NAME = "ddg"
CAPABILITY = "search"
NEEDS_TOR = True

BASE_URL = "https://html.duckduckgo.com/html/"
MAX_ATTEMPTS = 4      # circuits tried before the leg gives up
CHALLENGE_MARKER = "bots use DuckDuckGo"


def _url(query: str, region: Optional[str] = None) -> str:
    params = {"q": f"site:x.com {query}"}
    if region:
        params["kl"] = region
    return BASE_URL + "?" + urllib.parse.urlencode(params)


def _fetch(ctx: Ctx, url: str, attempts: int = MAX_ATTEMPTS) -> Tuple[List[Post], str]:
    """Fetch one DDG result page, rotating the Tor circuit when Tor is active.

    Without Tor, rotating circuits has no effect, so we fail fast after 1
    attempt instead of repeating requests against the same blocked exit.
    """
    proxy = egress(ctx, NAME)
    tries = attempts if proxy == "tor" else 1
    state = "network"
    for attempt in range(tries):
        if ctx.expired():
            break
        try:
            resp = ctx.transport.get(url, endpoint=NAME, timeout=ctx.slice(20),
                                     retries=0, proxy=proxy, isolation=proxy == "tor",
                                     cache_ttl=120, same_host_only=True)
        except TransportError as exc:
            state = exc.kind or diag.NETWORK
            continue
        text = resp.text()
        if resp.status == 200:
            if CHALLENGE_MARKER in text or "anomaly" in text.lower():
                state = "blocked"
                continue          # fresh circuit for the next attempt
            posts = parse_ddg_html(text, NAME)
            return posts, ("ok" if posts else "empty")
        if resp.status == 202 or CHALLENGE_MARKER in text:
            state = "blocked"
            continue              # bot challenge: new circuit next attempt
        if resp.status == 429:
            state = "blocked"
            continue              # throttled exit: new circuit next attempt
        state = f"http-{resp.status}"
        break
    return [], state


def search(ctx: Ctx, query: str, count: int) -> List[Post]:
    """Search X through DuckDuckGo's html endpoint.

    Returns at most `count` posts.  Without Tor, direct requests are almost
    always answered with a 202 bot challenge, so this leg skips immediately
    unless MUSEX_TRY_DIRECT_CHALLENGED=1 is set.
    """
    if not ctx.enabled(NAME):
        raise EndpointError(diag.BUDGET, "leg disabled for this run", None, NAME)
    if egress(ctx, NAME) != "tor" and not util.env_flag("MUSEX_TRY_DIRECT_CHALLENGED", False):
        raise EndpointError(
            diag.BLOCKED,
            "skipped without Tor (direct egress is challenged)",
            None,
            NAME,
        )
    zh = detect_lang(query) == "zh"
    plans = [(_url(query), MAX_ATTEMPTS)]
    if zh:
        plans.append((_url(query, "cn-zh"), 2))

    results: List[Tuple[List[Post], str]] = []
    if len(plans) == 1:
        results.append(_fetch(ctx, plans[0][0], plans[0][1]))
    else:
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(_fetch, ctx, url, attempts) for url, attempts in plans]
                results = [f.result() for f in futures]
        except Exception:
            results = []

    posts: List[Post] = []
    state = "network"
    for found, found_state in results:
        if found_state in ("ok", "empty"):
            state = found_state
            posts.extend(found)
        elif state not in ("ok", "empty"):
            state = found_state

    posts = _dedupe(posts)[:max(count, 0)]
    record_parse(ctx, NAME, bool(posts))
    if not posts and state not in ("ok", "empty"):
        raise EndpointError(diag.BLOCKED if state == "blocked" else diag.NETWORK,
                            f"DuckDuckGo search failed ({state})", None, NAME)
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
    """Lightweight liveness check: one Tor GET against the html endpoint."""
    try:
        proxy = egress(ctx, NAME)
        resp = ctx.transport.get(_url("openai"), endpoint=NAME,
                                 timeout=ctx.slice(12), retries=0, proxy=proxy,
                                 isolation=proxy == "tor", same_host_only=True)
    except TransportError as exc:
        return {"ok": False, "detail": f"ddg: {exc.kind}"}
    if resp.status == 200:
        text = resp.text()
        if CHALLENGE_MARKER in text or "anomaly" in text.lower():
            return {"ok": False, "detail": "ddg: bot challenge (needs a Tor exit)"}
        return {"ok": True, "detail": "ddg reachable"}
    if resp.status == 202:
        return {"ok": False, "detail": "ddg: bot challenge (needs a Tor exit)"}
    return {"ok": False, "detail": f"ddg: HTTP {resp.status}"}
