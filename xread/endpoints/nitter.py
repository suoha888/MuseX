"""Nitter leg: direct X search via public Nitter instances.

Nitter renders X's guest search index as plain HTML, so this leg can
answer keyword and user queries with real posts, real authors and engagement
counts, with no login and no API key.  The other search legs are web-index
legs that rely on what a search engine has cached.

Known weaknesses (read before trusting a result):

* Public Nitter instances come and go, and many of them sit behind an
  Anubis or Cloudflare challenge.  The pool is therefore refreshed from
  status.d420.de and every host is admitted by a two-stage probe, so a
  dead host costs one probe instead of a full search timeout.
* X's guest index answers multi-word and operator queries with nothing.
  The leg therefore searches the distinctive terms separately and scores
  the merged result locally; only a post that contains every query term
  is marked `full_match`.
* The instance list is a rotating set of community infrastructure.  Any
  host in it may be hostile; the leg never sends cookies and never posts.

Read-only by construction: GET requests only, no authentication, no
cookie jar beyond what the server hands out for the challenge page.
"""
from __future__ import annotations

import os
import time
import urllib.parse
from typing import List, Optional, Tuple

from .. import diag, util
from ..model import Post
from ..parsers_search import (
    classify_nitter_page,
    decompose_terms,
    nitter_cursor,
    parse_nitter_search,
    parse_nitter_users,
    term_coverage,
)
from ..transport import TransportError
from .base import Ctx, EndpointError, record_parse

NAME = "nitter"
CAPABILITY = "search"
NEEDS_TOR = False

# Candidate hosts.  These flip month to month and every one of them may
# already be gone or bot-walled; the probe decides, not this list.
BUILTIN_HOSTS: Tuple[str, ...] = (
    "xcopy.uk",
    "nitter.mie.foundation",
    "nitter.tiekoetter.is",
    "nitter.netbub.com",
    "nitter.privacyredirect.com",
    "nitter.catsarch.com",
    "nitter.r4fo.com",
    "nitter.click",
    "nitter.ip6arpa.uk",
    "nitter.femboy.delivery",
    "nuku.trabun.org",
    "nitter.kareem.one",
    "nitter.pp.ua",
)

D420_URL = "https://status.d420.de/api/v1/instances"
POOL_TTL = 1800          # seconds a healthy probe result stays trusted
FAIL_TTL = 120           # seconds a failed probe stays cached (avoid 30-min self-poisoning)
PROBE_QUERY = "bitcoin"  # the probe query must return parseable posts
MAX_PAGES = 3            # pages per query, bounded
MAX_USABLE_HOSTS = 2     # instances kept from the probe round
MAX_PROBE_HOSTS = 8      # hosts probed before giving up on the pool
PROBE_DEADLINE_S = 6.0   # cap how long probing can stall a search


def _store(ctx: Ctx):
    return ctx.store or ctx.transport.store


def _pinned_hosts() -> List[str]:
    """Hosts pinned by the operator through XREAD_NITTER_HOSTS."""
    raw = os.environ.get("XREAD_NITTER_HOSTS", "")
    hosts = []
    for item in raw.split(","):
        host = item.strip().lower().strip(".")
        if host and " " not in host and "/" not in host:
            hosts.append(host)
    return hosts


def _d420_hosts(ctx: Ctx) -> List[str]:
    """Live instance candidates from the community status board.

    Only hosts that report points or recent pings are admitted; the rest
    of the list is known-dead instances.  Any failure here is silent: the
    built-in pool still works without it.
    """
    try:
        resp = ctx.transport.get(D420_URL, endpoint=NAME, timeout=ctx.slice(8),
                                 retries=1, cache_ttl=POOL_TTL, same_host_only=True)
        if not resp.ok:
            return []
        data = resp.json()
    except (TransportError, ValueError, AttributeError):
        return []
    rows = data.get("hosts") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    out: List[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        host = str(row.get("domain") or "").strip().lower().strip(".")
        if not host or "/" in host or " " in host:
            continue
        points = row.get("points")
        pings = row.get("recent_pings")
        points_ok = isinstance(points, (int, float)) and points > 0
        pings_ok = bool(pings) if not isinstance(pings, (int, float)) else pings > 0
        if points_ok or pings_ok:
            out.append(host)
    return out


def _candidate_hosts(ctx: Ctx) -> List[str]:
    """Candidate instances: fresh community list first, built-in list last."""
    pinned = _pinned_hosts()
    if pinned:
        return pinned
    store = _store(ctx)
    key = util.stable_key("nitter", "candidates")
    cached = store.cache_get(key)
    if isinstance(cached, list) and cached:
        return [str(h) for h in cached]
    hosts = _d420_hosts(ctx)
    for host in BUILTIN_HOSTS:
        if host not in hosts:
            hosts.append(host)
    store.cache_put(key, hosts, POOL_TTL)
    return hosts


def _ep(host: str) -> str:
    """Circuit-breaker identity for one instance.

    The breaker counts failures per endpoint name.  A Nitter pool is many
    independent hosts behind one leg: without a per-host identity, three or
    four dead instances in a row open the breaker and park the working
    instances further down the list too.
    """
    return f"{NAME}@{host}"


def _probe_uncached(ctx: Ctx, host: str) -> str:
    """Single-step admission probe: a real search parses without a bot wall.

    Sending the search directly saves a full TLS+HTTP round trip compared to
    probing ``/`` first; a bot-walled or empty instance is still rejected
    before it can be admitted.
    """
    url = f"https://{host}/search?" + urllib.parse.urlencode({"f": "tweets", "q": PROBE_QUERY})
    try:
        resp = ctx.transport.get(url, endpoint=_ep(host), timeout=ctx.slice(5),
                                 retries=0, same_host_only=True)
    except TransportError:
        return "transport"
    if not resp.ok:
        return "bot-wall" if resp.status in (401, 403, 429) else f"http-{resp.status}"
    html = resp.text()
    state = classify_nitter_page(resp.status, html)
    if state == "bot-wall":
        return "bot-wall"
    if parse_nitter_search(html, NAME):
        return "ok"
    return "parse-miss"


def _probe_host(ctx: Ctx, host: str) -> str:
    """Cached admission probe (30 min for healthy hosts, 2 min for failures)."""
    store = _store(ctx)
    key = util.stable_key("nitter", "probe", host)
    cached = store.cache_get(key)
    if isinstance(cached, str) and cached:
        return cached
    state = _probe_uncached(ctx, host)
    store.cache_put(key, state, POOL_TTL if state == "ok" else FAIL_TTL)
    return state


def _probe_host_timed(ctx: Ctx, host: str) -> Tuple[str, str, float]:
    """Probe one host and report how long it took.

    Latency breaks ties when several instances answer: a fast instance is
    less likely to be one that is about to time out mid-page.
    """
    started = time.time()
    try:
        state = _probe_host(ctx, host)
    except Exception:  # noqa: BLE001 - a probe must never raise into the pool
        state = "transport"
    return host, state, (time.time() - started) * 1000.0


def _search_page(ctx: Ctx, host: str, query: str,
                  cursor: Optional[str] = None) -> Tuple[List[Post], str, Optional[str]]:
    """One search page: (posts, state, next cursor)."""
    params = {"f": "tweets", "q": query}
    if cursor:
        params["cursor"] = cursor
    url = f"https://{host}/search?" + urllib.parse.urlencode(params)
    try:
        resp = ctx.transport.get(url, endpoint=_ep(host), timeout=ctx.slice(15), retries=1,
                                 same_host_only=True)
    except TransportError as exc:
        return [], exc.kind or diag.NETWORK, None
    html = resp.text()
    state = classify_nitter_page(resp.status, html)
    if state != "ok":
        return [], state, None
    posts = parse_nitter_search(html, NAME)
    if not posts:
        return [], state, None
    return posts, "ok", nitter_cursor(html)


def _search_host(ctx: Ctx, host: str, query: str, count: int) -> Tuple[List[Post], str]:
    """Search one instance for the whole query, paging while there is time."""
    posts: List[Post] = []
    cursor: Optional[str] = None
    state = "empty"
    for _ in range(MAX_PAGES):
        if ctx.expired():
            break
        page, state, cursor = _search_page(ctx, host, query, cursor)
        posts.extend(page)
        if state != "ok" or not cursor or len(posts) >= count:
            break
    return posts, state


def _search_decomposed(ctx: Ctx, host: str, terms: List[str],
                       count: int) -> Tuple[List[Post], str]:
    """Search the distinctive terms one by one and rank the merged result.

    X's guest index returns nothing for a multi-word query, but a single
    word works.  The merged set is scored by term coverage, so the post
    that contains every query word ends up first.
    """
    collected: dict = {}
    state = "empty"
    for term in terms[:2]:
        cursor: Optional[str] = None
        for _ in range(2):
            if ctx.expired():
                break
            page, state, cursor = _search_page(ctx, host, term, cursor)
            for post in page:
                collected.setdefault(post.id, post)
            if state != "ok" or not cursor:
                break
    if not collected:
        return [], state
    ranked = sorted(collected.values(),
                    key=lambda p: -term_coverage(p.text or "", terms))
    return ranked[:count], "ok"


def _mark_matches(posts: List[Post], terms: List[str]) -> List[Post]:
    """Sort by term coverage and flag the posts that contain every term."""
    ranked = sorted(posts, key=lambda p: -term_coverage(p.text or "", terms))
    for post in ranked:
        if terms and term_coverage(post.text or "", terms) >= 1.0:
            post.sources["full_match"] = "1"
    return ranked


def _probe_batch(ctx: Ctx, pool: List[str], deadline: float) -> Tuple[List[str], str]:
    """Probe `pool` on daemon threads and return as soon as a healthy host answers."""
    import queue

    if not pool:
        return [], "no candidate probed"

    probed_ok: List[Tuple[str, float]] = []
    last_state = "no candidate probed"
    q = util.start_daemon_tasks([lambda h=host: _probe_host_timed(ctx, h) for host in pool])
    remaining = len(pool)
    while remaining > 0:
        timeout = deadline - time.time()
        if timeout <= 0:
            if last_state == "no candidate probed":
                last_state = "timeout"
            break
        try:
            _idx, val, exc = q.get(timeout=timeout)
        except queue.Empty:
            if last_state == "no candidate probed":
                last_state = "timeout"
            break
        remaining -= 1
        if exc is not None or val is None:
            continue
        host, state, ms = val
        if state == "ok":
            probed_ok.append((host, ms))
            if len(probed_ok) >= 1:
                break
        elif last_state == "no candidate probed":
            last_state = state

    usable = [h for h, _ in sorted(probed_ok, key=lambda r: r[1])][:MAX_USABLE_HOSTS]
    return usable, last_state


def _select_usable_hosts(ctx: Ctx) -> Tuple[List[str], str]:
    """Return fast healthy Nitter hosts without stalling on dead candidates."""
    pinned = _pinned_hosts()
    store = _store(ctx)
    initial = pinned or list(BUILTIN_HOSTS)

    # Fast path: reuse already-verified healthy hosts with 0ms probe latency.
    cached_ok = []
    for host in initial:
        state = store.cache_get(util.stable_key("nitter", "probe", host))
        if state == "ok":
            cached_ok.append(host)
            if len(cached_ok) >= MAX_USABLE_HOSTS:
                return cached_ok, "ok"
    if cached_ok:
        return cached_ok, "ok"

    deadline = time.time() + min(PROBE_DEADLINE_S, ctx.slice(PROBE_DEADLINE_S))
    usable, last_state = _probe_batch(ctx, initial[:MAX_PROBE_HOSTS], deadline)
    if usable:
        return usable, "ok"

    # Only pay the network cost of fetching status.d420.de when builtins had no live host.
    if not pinned and not ctx.expired():
        extra = [h for h in _candidate_hosts(ctx) if h not in initial[:MAX_PROBE_HOSTS]]
        if extra:
            deadline2 = time.time() + min(PROBE_DEADLINE_S, ctx.slice(PROBE_DEADLINE_S))
            usable, last_state2 = _probe_batch(ctx, extra[:MAX_PROBE_HOSTS], deadline2)
            if usable:
                return usable, "ok"
            if last_state2 != "no candidate probed":
                last_state = last_state2

    if ctx.expired():
        raise EndpointError(diag.BUDGET, "time budget spent probing Nitter instances",
                            None, NAME)
    raise EndpointError(diag.BLOCKED, f"no usable Nitter instance ({last_state})",
                        None, NAME)


def search(ctx: Ctx, query: str, count: int) -> List[Post]:
    """Search X through a public Nitter instance.

    Returns at most `count` posts.  Raises EndpointError when no instance
    could be used at all; an instance that answers "nothing found" for
    the query is a legitimate empty result and returns an empty list.
    """
    if not ctx.enabled(NAME):
        raise EndpointError(diag.BUDGET, "leg disabled for this run", None, NAME)
    terms = decompose_terms(query)
    usable, last_state = _select_usable_hosts(ctx)

    posts: List[Post] = []
    state = last_state
    for host in usable:
        if ctx.expired():
            break
        found, state = _search_host(ctx, host, query, count)
        if found:
            posts = found
            break
        if state == "bot-wall":
            continue
        if len(terms) >= 2:
            found, state = _search_decomposed(ctx, host, terms, count)
            if found:
                posts = found
                break

    posts = _mark_matches(posts, terms)[:max(count, 0)]
    record_parse(ctx, NAME, bool(posts))
    if not posts and state not in ("empty", "ok"):
        raise EndpointError(diag.BLOCKED if state == "bot-wall" else diag.NETWORK,
                            f"Nitter search failed ({state})", None, NAME)
    return posts


def _search_users_page(ctx: Ctx, host: str, query: str,
                       cursor: Optional[str] = None) -> Tuple[List[dict], str, Optional[str]]:
    """One Nitter user search page (`f=users`): (users, state, next_cursor)."""
    params = {"f": "users", "q": query}
    if cursor:
        params["cursor"] = cursor
    url = f"https://{host}/search?" + urllib.parse.urlencode(params)
    try:
        resp = ctx.transport.get(url, endpoint=_ep(host), timeout=ctx.slice(15), retries=1,
                                 same_host_only=True)
    except TransportError as exc:
        partial = getattr(exc, "partial", b"") or b""
        if partial:
            salvaged = parse_nitter_users(partial.decode("utf-8", "replace"))
            if salvaged:
                return salvaged, "ok", None
        return [], exc.kind or diag.NETWORK, None
    html = resp.text()
    state = classify_nitter_page(resp.status, html)
    if state != "ok":
        return [], state, None
    users = parse_nitter_users(html)
    if not users:
        return [], state, None
    return users, "ok", nitter_cursor(html)


def search_users(ctx: Ctx, query: str, count: int = 20) -> Tuple[List[dict], Optional[str]]:
    """Search X accounts through a public Nitter instance (`f=users`).

    Returns (users, next_cursor).  Raises EndpointError when no instance
    answers; an explicit "no items found" response returns ([], None).
    """
    if not ctx.enabled(NAME):
        raise EndpointError(diag.BUDGET, "leg disabled for this run", None, NAME)
    usable, last_state = _select_usable_hosts(ctx)

    users: List[dict] = []
    seen = set()
    next_cursor: Optional[str] = None
    state = last_state
    for host in usable:
        if ctx.expired():
            break
        cursor: Optional[str] = None
        for _ in range(MAX_PAGES):
            if ctx.expired() or len(users) >= count:
                break
            page, state, cursor = _search_users_page(ctx, host, query, cursor)
            for u in page:
                key = (u.get("screen_name") or "").lower()
                if key and key not in seen:
                    seen.add(key)
                    users.append(u)
            next_cursor = cursor
            if state != "ok" or not cursor:
                break
        if users or state == "empty":
            break
        if state == "bot-wall":
            continue

    record_parse(ctx, NAME, bool(users))
    if not users and state not in ("empty", "ok"):
        raise EndpointError(diag.BLOCKED if state == "bot-wall" else diag.NETWORK,
                            f"Nitter user search failed ({state})", None, NAME)
    return users[:max(count, 0)], next_cursor


def _timeline_page(ctx: Ctx, host: str, handle: str, include_replies: bool = False,
                   cursor: Optional[str] = None) -> Tuple[List[Post], str, Optional[str]]:
    """Fetch one Nitter user timeline page: (posts, state, next_cursor)."""
    suffix = "/with_replies" if include_replies else ""
    url = f"https://{host}/{urllib.parse.quote(handle, safe='')}{suffix}"
    if cursor:
        url += "?" + urllib.parse.urlencode({"cursor": cursor})
    try:
        resp = ctx.transport.get(url, endpoint=_ep(host), timeout=ctx.slice(12), retries=0,
                                 cache_ttl=300, same_host_only=True)
    except TransportError as exc:
        partial = getattr(exc, "partial", b"") or b""
        if partial:
            salvaged = parse_nitter_search(partial.decode("utf-8", "replace"), NAME)
            if salvaged:
                return salvaged, "ok", None
        return [], exc.kind or diag.NETWORK, None
    html = resp.text()
    low = html.lower()
    if resp.status == 404 or 'user "' in low and "not found" in low:
        return [], "not-found", None
    state = classify_nitter_page(resp.status, html)
    if state != "ok":
        return [], state, None
    posts = parse_nitter_search(html, NAME)
    if not posts:
        # Legitimate 0-post profile page (e.g. migrated/empty account)
        return [], "empty", None
    return posts, "ok", nitter_cursor(html)


def timeline(ctx: Ctx, handle: str, count: int = 20, include_replies: bool = False,
             cursor: Optional[str] = None, pages: int = 1) -> dict:
    """Fetch a user's public timeline through a healthy Nitter instance.

    Returns the same shape as ``profile.timeline()`` so callers can fall back
    seamlessly when FxEmbed drops connections or returns transient 404/500s.
    """
    from .. import model

    if not ctx.enabled(NAME):
        raise EndpointError(diag.BUDGET, "leg disabled for this run", None, NAME)
    usable, last_state = _select_usable_hosts(ctx)

    collected: List[Post] = []
    notes: List[str] = []
    next_cursor = cursor
    state = last_state
    max_pages = max(1, min(int(pages), MAX_PAGES))

    for host in usable:
        if ctx.expired():
            break
        cur = cursor
        host_posts: List[Post] = []
        for _ in range(max_pages):
            if ctx.expired() or len(host_posts) >= count:
                break
            batch, state, cur = _timeline_page(ctx, host, handle, include_replies, cur)
            host_posts.extend(batch)
            next_cursor = cur
            if state != "ok" or not cur:
                break
        if host_posts or state in ("empty", "not-found"):
            collected = host_posts
            break
        if state == "bot-wall":
            continue

    posts = model.merge_posts(collected)
    if len(posts) > count:
        notes.append(f"{len(posts) - count} extra rows past the requested count were dropped")
        posts = posts[:count]

    record_parse(ctx, NAME, bool(posts) or state == "empty")
    if state == "not-found" and not posts:
        raise EndpointError(diag.NOT_FOUND, f"@{handle} not found on Nitter", 404, NAME)
    if not posts and state not in ("empty", "ok"):
        raise EndpointError(diag.BLOCKED if state == "bot-wall" else diag.NETWORK,
                            f"Nitter timeline failed ({state})", None, NAME)

    if not posts and state == "empty":
        coverage, partial = "complete", False
        notes.append(f"@{handle} has no public posts on Nitter")
    elif len(posts) >= count:
        coverage, partial = "complete", False
    elif not next_cursor:
        coverage, partial = "complete", False
        notes.append(f"the timeline ended after {len(posts)} posts")
    else:
        coverage, partial = "partial", True
        notes.append(f"stopped after {max_pages} allowed page(s); more rows may exist")

    return {
        "handle": handle,
        "posts": posts,
        "cursor": next_cursor,
        "partial": partial,
        "coverage": coverage,
        "notes": notes,
        "include_replies": bool(include_replies),
        "source": NAME,
    }


def probe(ctx: Ctx) -> dict:
    """Lightweight liveness check: find one reachable Nitter host quickly."""
    hosts = (_pinned_hosts() or list(BUILTIN_HOSTS))[:4]
    deadline = time.time() + min(5.0, ctx.slice(5.0))
    usable, last_state = _probe_batch(ctx, hosts, deadline)
    if usable:
        return {"ok": True, "detail": f"{usable[0]} reachable"}
    return {"ok": False, "detail": f"no Nitter instance reachable ({last_state})"}
