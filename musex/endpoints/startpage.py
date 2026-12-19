"""Startpage leg: web search index over public X pages.

Startpage frequently serves an anti-bot proof-of-work interstitial
(``anubis_challenge``) to automated clients.  musex does **not** solve
CAPTCHAs or proof-of-work challenges: when Startpage presents one, this leg
stops and reports ``blocked`` honestly so the other legs handle the search.

Known weaknesses:

* Direct connections and many shared exits receive a challenge page.
* Some Tor exits answer a 307 to a localhost trap page; when Tor is active,
  the leg rotates the circuit and retries at most three times.
* Index leg: the results are as old as Startpage's crawl.
"""
from __future__ import annotations

import time
import urllib.parse
from typing import List, Optional, Tuple

from .. import diag, util
from ..model import Post
from ..parsers_search import parse_startpage_html, startpage_next_fields
from ..transport import TransportError
from .base import (
    Ctx,
    EndpointError,
    cookie_header,
    egress,
    merge_cookies,
    record_parse,
)

NAME = "startpage"
CAPABILITY = "search"
NEEDS_TOR = True

BASE = "https://www.startpage.com"
SEARCH_PATH = "/sp/search"
MAX_ATTEMPTS = 3        # Tor circuits tried before the leg gives up
CHALLENGE_MARKER = "anubis_challenge"


def _get(ctx: Ctx, url: str, circuit: Optional[str], jar: dict, *,
         proxy: Optional[str], headers: Optional[dict] = None,
         timeout: float = 15.0):
    """One GET on a fixed circuit, carrying and collecting cookies."""
    hdrs = dict(headers or {})
    if jar:
        hdrs["Cookie"] = cookie_header(jar)
    resp = ctx.transport.get(url, endpoint=NAME, headers=hdrs, timeout=ctx.slice(timeout),
                             retries=0, proxy=proxy, circuit_id=circuit, cache_ttl=0,
                             same_host_only=True)
    merge_cookies(jar, resp)
    return resp


def _post_form(ctx: Ctx, url: str, fields: List[Tuple[str, str]],
               circuit: Optional[str], jar: dict, *, proxy: Optional[str],
               timeout: float = 15.0):
    """One form POST on a fixed circuit, carrying and collecting cookies."""
    hdrs = {"Content-Type": "application/x-www-form-urlencoded"}
    if jar:
        hdrs["Cookie"] = cookie_header(jar)
    body = urllib.parse.urlencode(fields).encode("utf-8")
    resp = ctx.transport.request("POST", url, endpoint=NAME, headers=hdrs, body=body,
                                 timeout=ctx.slice(timeout), retries=0, proxy=proxy,
                                 circuit_id=circuit, cache_ttl=0, same_host_only=True)
    merge_cookies(jar, resp)
    return resp


def search(ctx: Ctx, query: str, count: int) -> List[Post]:
    """Search X through Startpage.

    Returns at most `count` posts.  Without Tor, direct requests receive an
    anti-bot challenge, so this leg skips immediately unless
    MUSEX_TRY_DIRECT_CHALLENGED=1 is set.  musex never solves or bypasses
    such gates.
    """
    if not ctx.enabled(NAME):
        raise EndpointError(diag.BUDGET, "leg disabled for this run", None, NAME)
    proxy = egress(ctx, NAME)
    if proxy != "tor" and not util.env_flag("MUSEX_TRY_DIRECT_CHALLENGED", False):
        raise EndpointError(
            diag.BLOCKED,
            "skipped without Tor (direct egress is challenged)",
            None,
            NAME,
        )
    # Startpage honours the `site:` operator; the plain word form does
    # not restrict the domain and returns mostly noise.
    q = "site:x.com " + query
    search_url = BASE + SEARCH_PATH + "?" + urllib.parse.urlencode({"query": q})
    max_attempts = MAX_ATTEMPTS if proxy == "tor" else 1

    state = "unreachable"
    for attempt in range(max_attempts):
        if ctx.expired():
            break
        circuit = util.stable_key("startpage", time.time_ns(), attempt)[:8] if proxy == "tor" else None
        jar: dict = {}
        try:
            resp = _get(ctx, search_url, circuit, jar, proxy=proxy)
        except TransportError as exc:
            # A 307 to a localhost trap is delivered as a rejected
            # redirect; a fresh Tor circuit lands on a normal exit.
            state = exc.kind or diag.NETWORK
            if proxy == "tor" and state == diag.BLOCKED and "redirect" in (exc.detail or ""):
                continue
            if proxy == "tor" and state == diag.NETWORK:
                continue
            break
        if not resp.ok:
            state = f"http-{resp.status}"
            continue

        html = resp.text()
        if CHALLENGE_MARKER in html or "captcha" in html.lower():
            state = "challenge"
            continue

        posts = parse_startpage_html(html, NAME)
        if posts and len(posts) < count:
            fields = startpage_next_fields(html)
            if fields:
                try:
                    page2 = _post_form(ctx, BASE + SEARCH_PATH, fields, circuit, jar, proxy=proxy)
                except TransportError:
                    page2 = None
                if page2 is not None and page2.ok:
                    extra = parse_startpage_html(page2.text(), NAME)
                    known = {p.id for p in posts}
                    posts.extend(p for p in extra if p.id not in known)

        posts = _dedupe(posts)[:max(count, 0)]
        if posts:
            record_parse(ctx, NAME, True)
            return posts
        state = "empty"
        break

    record_parse(ctx, NAME, False)
    if state == "empty":
        return []
    raise EndpointError(
        diag.BLOCKED if state in ("challenge",) or state.startswith("http-4") else diag.NETWORK,
        f"Startpage search failed ({state})",
        None,
        NAME,
    )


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
    """Lightweight liveness check: one GET against the search page."""
    url = BASE + SEARCH_PATH + "?" + urllib.parse.urlencode({"query": "site:x.com openai"})
    proxy = egress(ctx, NAME)
    circuit = util.stable_key("startpage", "probe", time.time_ns())[:8] if proxy == "tor" else None
    try:
        resp = _get(ctx, url, circuit, {}, proxy=proxy)
    except TransportError as exc:
        return {"ok": False, "detail": f"startpage: {exc.kind}"}
    if not resp.ok:
        return {"ok": False, "detail": f"startpage: HTTP {resp.status}"}
    text = resp.text()
    if CHALLENGE_MARKER in text or "captcha" in text.lower():
        return {"ok": False, "detail": "startpage: anti-bot challenge (not bypassed)"}
    if not parse_startpage_html(text, NAME):
        return {"ok": False, "detail": "startpage: answered 200 but 0 x.com results parsed"}
    return {"ok": True, "detail": "startpage reachable"}
