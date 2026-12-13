"""The public status page.

Used for exactly three things, never for the post body itself:

  1. discovering candidate ids for a thread down-walk
  2. completing a truncated note_tweet
  3. rebuilding an X Article body

The page is a JavaScript shell for a human browser, but it embeds the state
the crawlers need.  The post text is taken from syndication instead, so a
change to the page's markup costs article/note completion but never the body.

Weakness: an X redesign breaks all three uses at once.  Every caller must
treat a page failure as a degraded result, not an error.
"""
from __future__ import annotations

from typing import Optional

from .. import diag, util
from ..transport import TransportError
from .base import Ctx, EndpointError, record_parse

NAME = "page"
CAPABILITY = "read"
NEEDS_TOR = False

# A desktop browser UA is required; the shell is served differently otherwise.
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml",
           "Accept-Language": "en-US,en;q=0.9"}


def build_url(post_id: str, handle: Optional[str] = None) -> str:
    return f"https://x.com/{handle or 'i/web'}/status/{post_id}"


def fetch_html(ctx: Ctx, post_id: str, handle: Optional[str] = None) -> str:
    try:
        resp = ctx.transport.get(build_url(post_id, handle), endpoint=NAME,
                                 timeout=ctx.slice(20), retries=1, headers=HEADERS,
                                 cache_ttl=300, same_host_only=True)
    except TransportError as exc:
        raise EndpointError(exc.kind, exc.detail or exc.kind, exc.status, NAME) from exc
    if not resp.ok:
        raise EndpointError(diag.classify_http(resp.status), f"HTTP {resp.status}",
                            resp.status, NAME)
    text = resp.text()
    if not text or len(text) < 500:
        record_parse(ctx, NAME, False)
        raise EndpointError(diag.UPSTREAM_CHANGED, "page was empty or a shell", None, NAME)
    record_parse(ctx, NAME, True)
    return text


def fetch_candidates(ctx: Ctx, post_id: str, handle: Optional[str] = None,
                     min_id: Optional[str] = None, limit: int = 60):
    """Return candidate ids newer than `min_id`, or [] when the page is unusable."""
    from .. import parsers

    try:
        html = fetch_html(ctx, post_id, handle)
    except EndpointError:
        return []
    return parsers.candidate_ids(html, min_id=min_id, limit=limit)


def probe(ctx: Ctx) -> dict:
    try:
        html = fetch_html(ctx, "20", "jack")
    except EndpointError as exc:
        return {"ok": False, "detail": exc.detail or exc.kind}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
    from .. import parsers

    ids = parsers.candidate_ids(html, limit=5)
    return {"ok": bool(ids), "detail": f"{len(ids)} candidate ids parsed"}
