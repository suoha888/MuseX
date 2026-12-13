"""SearXNG leg: local self-hosted metasearch.

SearXNG is a metasearch engine the operator can run themselves.  The leg
asks it for `site:x.com` so the engine's own index supplies the results.
No key, no login, no quota — but also no realtime data: what comes back
is whatever the engine's upstream crawlers cached.

Known weaknesses:

* The engine only exists if the operator runs one.  The leg probes the
  conventional local port and honours XREAD_SEARXNG_URL; without an
  instance it is a no-op and says so.
* Index legs only know old pages.  A post from ten minutes ago is not in
  the index yet, so this leg under-reports on fast-moving topics.
* Chinese recall needs extra query shapes: a plain CJK query misses
  status pages, a quoted phrase and a bigram-spaced form do not.  Those
  variants are issued in parallel.
* A zero-result answer is usually engine flakiness (captcha cooldowns,
  an engine that crashed), so the leg retries exactly once.
"""
from __future__ import annotations

import os
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional, Tuple

from .. import diag, util
from ..model import Post
from ..parsers_search import detect_lang, parse_searxng, zh_query_variants
from ..transport import TransportError
from .base import Ctx, EndpointError, record_parse

NAME = "searxng"
CAPABILITY = "search"
NEEDS_TOR = False

DEFAULT_BASE = "http://127.0.0.1:8888"
ENGINES = "duckduckgo,mojeek,bing,yahoo"
LANG_MAP = {"zh": "zh-CN", "ja": "ja", "ko": "ko", "es": "es", "en": "en"}
BASE_TTL = 600      # seconds a resolved instance stays trusted
RETRY_DELAY = 5.0   # seconds to wait before the single zero-result retry


def _store(ctx: Ctx):
    return ctx.store or ctx.transport.store


def _resolve_base(ctx: Ctx) -> Optional[str]:
    """Locate a SearXNG instance: pinned by env, else the local default."""
    raw = os.environ.get("XREAD_SEARXNG_URL", "").strip().rstrip("/")
    if raw:
        return raw
    store = _store(ctx)
    key = util.stable_key("searxng", "base")
    cached = store.cache_get(key)
    if isinstance(cached, str):
        return cached or None
    base = None
    try:
        resp = ctx.transport.get(DEFAULT_BASE + "/healthz", endpoint=NAME,
                                 timeout=ctx.slice(3), retries=0, same_host_only=True)
        if resp.ok:
            base = DEFAULT_BASE
    except TransportError:
        base = None
    store.cache_put(key, base or "", BASE_TTL)
    return base


def _search_url(base: str, query: str, lang: str) -> str:
    params = {
        "q": f"site:x.com {query}",
        "format": "json",
        "language": lang,
        "engines": ENGINES,
    }
    return f"{base}/search?" + urllib.parse.urlencode(params)


def _query(ctx: Ctx, base: str, query: str, lang: str) -> Tuple[List[Post], str]:
    """One SearXNG query: (posts, state)."""
    url = _search_url(base, query, lang)
    try:
        resp = ctx.transport.get(url, endpoint=NAME, timeout=ctx.slice(20), retries=1,
                                 same_host_only=True)
    except TransportError as exc:
        return [], exc.kind or diag.NETWORK
    if not resp.ok:
        return [], f"http-{resp.status}"
    try:
        payload = resp.json()
    except ValueError:
        return [], "bad-json"
    return parse_searxng(payload, NAME), "ok"


def search(ctx: Ctx, query: str, count: int) -> List[Post]:
    """Search X through a local SearXNG instance.

    Returns at most `count` posts.  Raises EndpointError when there is
    no instance to talk to or when the engine itself fails; an engine
    that answers "nothing indexed" is an empty result, not a failure.
    """
    if not ctx.enabled(NAME):
        raise EndpointError(diag.BUDGET, "leg disabled for this run", None, NAME)
    base = _resolve_base(ctx)
    if not base:
        raise EndpointError(diag.NOT_FOUND,
                            "no SearXNG instance (set XREAD_SEARXNG_URL)", None, NAME)

    lang = LANG_MAP.get(detect_lang(query), "en")
    posts, state = _query(ctx, base, query, lang)
    if not posts and state == "ok":
        # A zero-result answer is usually engine flakiness, not "no posts
        # exist"; one retry after a short pause is the documented fix.
        time.sleep(RETRY_DELAY)
        posts, state = _query(ctx, base, query, lang)

    if lang == "zh-CN":
        posts = posts + _variant_posts(ctx, base, query, lang, posts)

    posts = _dedupe(posts)[:max(count, 0)]
    record_parse(ctx, NAME, bool(posts))
    if not posts and state not in ("ok", "empty"):
        raise EndpointError(diag.NETWORK if state == "network" else diag.UPSTREAM_CHANGED,
                            f"SearXNG query failed ({state})", None, NAME)
    return posts


def _variant_posts(ctx: Ctx, base: str, query: str, lang: str,
                   known: List[Post]) -> List[Post]:
    """Run the Chinese query variants in parallel and merge the new ids."""
    variants = zh_query_variants(query)
    if not variants:
        return []
    seen = {p.id for p in known}

    def _run(variant: str) -> List[Post]:
        try:
            found, _state = _query(ctx, base, variant, lang)
            return found
        except Exception:
            return []

    out: List[Post] = []
    try:
        with ThreadPoolExecutor(max_workers=min(2, len(variants))) as pool:
            for found in pool.map(_run, variants):
                for post in found:
                    if post.id in seen:
                        continue
                    seen.add(post.id)
                    out.append(post)
    except Exception:
        return out
    return out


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
    """Lightweight liveness check: one GET against /healthz."""
    raw = os.environ.get("XREAD_SEARXNG_URL", "").strip().rstrip("/")
    base = raw or DEFAULT_BASE
    try:
        resp = ctx.transport.get(base + "/healthz", endpoint=NAME,
                                 timeout=ctx.slice(4), retries=0, same_host_only=True)
    except TransportError as exc:
        return {"ok": False, "detail": f"{base}: {exc.kind}"}
    if not resp.ok:
        return {"ok": False, "detail": f"{base}: HTTP {resp.status}"}
    return {"ok": True, "detail": f"{base} healthy"}
